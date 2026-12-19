from collections import defaultdict
import json
import time as time_module
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db.models import Count
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Physician
from apps.domains.models import Domain, DomainMembership, Region, RoleTemplate
from apps.domains.permissions import CLINICAL_DEFAULTS, SCHEDULER_DEFAULTS
from apps.facilities.models import Facility

from . import api
from .models import (
    Contract,
    ContractUserAssignment,
    OptimizerControl,
    OptimizerRun,
    ScheduleBlock,
    ScheduleImportBatch,
    ScheduleRequest,
    ScheduleRequestBulkOperation,
    ScheduleRequestGroup,
    ScheduleShiftAssignment,
    ScheduleShiftInstance,
    ScheduleVersion,
    ShiftTemplate,
)
from .optimizer import (
    _attach_published_weekend_context,
    _distribution_score,
    _adaptive_repair_order,
    _adaptive_repair_slice_seconds,
    _pipeline_epoch_transition,
    _reset_adaptive_repair_epoch_state,
    _initial_fill_workload_guard,
    _initial_fill_workload_scarcity,
    _night_volume_delta_from_totals,
    _night_volume_pressure_from_totals,
    _should_preserve_timeout_result,
    _night_violation_report,
    _score_schedule,
    _selected_physician_score_delta,
    _shift_period_report,
    _shift_hours,
    _version_contract_target,
    _validated_night_report_for_current_assignments,
    _validate_schedule,
    _weekend_volume_report,
    _workload_schedule_score,
    _workload_rule_delta_from_totals,
    _record_adaptive_repair_productivity,
    _repair_proportional_distribution_swaps,
    optimize_schedule_version,
)
from .run_state import assignments_for_viewed_run
from .serializers import OptimizerRunSerializer, ScheduleBlockSerializer, ShiftTemplateSerializer


class SchedulingTests(TestCase):
    def test_pipeline_epochs_require_two_deep_restarts_before_stop(self):
        count, action = _pipeline_epoch_transition(
            0, productive=False, epoch_kind='initial',
        )
        self.assertEqual((count, action), (1, 'soft_restart'))

        count, action = _pipeline_epoch_transition(
            count, productive=False, epoch_kind='soft',
        )
        self.assertEqual((count, action), (2, 'deep_restart'))

        count, action = _pipeline_epoch_transition(
            count, productive=False, epoch_kind='deep',
        )
        self.assertEqual((count, action), (3, 'deep_restart'))

        count, action = _pipeline_epoch_transition(
            count, productive=False, epoch_kind='deep',
        )
        self.assertEqual((count, action), (4, 'stop'))

        count, action = _pipeline_epoch_transition(
            2, productive=True, epoch_kind='deep',
        )
        self.assertEqual((count, action), (0, 'soft_restart'))

    def test_deep_epoch_reset_preserves_lifetime_diagnostics(self):
        stats = {
            'general_swaps': {
                'calls': 14,
                'epoch_calls': 8,
                'runtime_seconds': 22.0,
                'score_improvement': 5000.0,
                'recent_runtime_seconds': 9.0,
                'recent_score_improvement': 0.5,
                'consecutive_empty_calls': 3,
                'consecutive_no_gain_calls': 7,
                'cooldown_until_cycle': 99,
            },
        }

        _reset_adaptive_repair_epoch_state(stats, cycle=42)

        row = stats['general_swaps']
        self.assertEqual(row['calls'], 14)
        self.assertEqual(row['runtime_seconds'], 22.0)
        self.assertEqual(row['score_improvement'], 5000.0)
        self.assertEqual(row['epoch_calls'], 0)
        self.assertEqual(row['recent_score_improvement'], 0.0)
        self.assertEqual(row['consecutive_empty_calls'], 3)
        self.assertEqual(row['consecutive_no_gain_calls'], 7)
        self.assertEqual(row['cooldown_until_cycle'], 42)
        self.assertEqual(row['deep_epoch_resets'], 1)
        self.assertEqual(_adaptive_repair_slice_seconds(row), 1.0)

    def test_adaptive_repair_controller_preserves_exploration_with_smaller_slices(self):
        productive = {
            'calls': 4,
            'recent_score_improvement': 800,
            'recent_runtime_seconds': 4,
            'consecutive_no_gain_calls': 0,
        }
        exhausted = {
            'calls': 8,
            'recent_score_improvement': 0,
            'recent_runtime_seconds': 16,
            'consecutive_no_gain_calls': 5,
            'cooldown_until_cycle': 9,
        }
        untried = {}
        repairs = [
            ('exhausted', object(), {}),
            ('untried', object(), {}),
            ('productive', object(), {}),
        ]
        stats = {
            'productive': productive,
            'exhausted': exhausted,
            'untried': untried,
        }

        cooling_order = _adaptive_repair_order(repairs, stats, cycle=8)
        retry_order = _adaptive_repair_order(repairs, stats, cycle=9)

        self.assertEqual([row[0] for row in cooling_order], ['productive', 'untried'])
        self.assertEqual(
            [row[0] for row in retry_order],
            ['productive', 'untried', 'exhausted'],
        )
        self.assertEqual(_adaptive_repair_slice_seconds(productive), 4.0)
        self.assertEqual(_adaptive_repair_slice_seconds(untried), 4.0)
        self.assertEqual(_adaptive_repair_slice_seconds(exhausted), 1.0)

    def test_adaptive_repair_zero_gain_backoff_uses_retained_global_score(self):
        stats = {
            'calls': 1,
            'runtime_seconds': 4,
            'score_improvement': 0,
        }

        _record_adaptive_repair_productivity(
            stats, score_gain=0, runtime_seconds=4, cycle=1, attempts=100,
        )
        _record_adaptive_repair_productivity(
            stats, score_gain=0, runtime_seconds=4, cycle=2, attempts=100,
        )

        self.assertEqual(stats['consecutive_no_gain_calls'], 2)
        self.assertGreater(stats['cooldown_until_cycle'], 2)
        self.assertEqual(_adaptive_repair_slice_seconds(stats), 1.5)

        _record_adaptive_repair_productivity(
            stats, score_gain=500, runtime_seconds=1, cycle=6, attempts=1,
        )
        self.assertEqual(stats['consecutive_no_gain_calls'], 0)
        self.assertEqual(stats['cooldown_until_cycle'], 6)
        self.assertEqual(_adaptive_repair_slice_seconds(stats), 4.0)

    def test_manual_only_assignments_skip_person_rules_but_still_flag_overstaffing(self):
        physician_one = SimpleNamespace(id=1, active=True)
        physician_two = SimpleNamespace(id=2, active=True)
        shift = SimpleNamespace(
            id=10,
            facility_id=99,
            required_staffing=1,
            start_datetime=datetime(2026, 9, 9, 19, 0),
            end_datetime=datetime(2026, 9, 10, 7, 0),
        )

        validation = _validate_schedule(
            [shift],
            [physician_one, physician_two],
            defaultdict(list, {shift.id: [physician_one.id, physician_two.id]}),
            {physician_one.id: set(), physician_two.id: set()},
            {},
            {physician_one.id, physician_two.id},
        )

        self.assertEqual(validation['final_overstaffed_violations'], 1)
        self.assertEqual(validation['final_facility_ineligible_violations'], 0)
        self.assertEqual(validation['final_overlap_violations'], 0)
        self.assertEqual(validation['final_rest_violations'], 0)

    def test_anytime_timeout_result_requires_complete_valid_improvement(self):
        valid_scoring = {'validation': {
            'final_rest_violations': 0,
            'final_overlap_violations': 0,
            'final_duplicate_violations': 0,
            'final_overstaffed_violations': 0,
            'final_facility_ineligible_violations': 0,
            'final_inactive_physician_violations': 0,
        }}
        self.assertTrue(_should_preserve_timeout_result(
            timed_out=True,
            initial_score=Decimal('100'),
            final_score=Decimal('80'),
            final_scoring=valid_scoring,
            unfilled_shift_count=0,
        ))
        self.assertFalse(_should_preserve_timeout_result(
            timed_out=True,
            initial_score=Decimal('100'),
            final_score=Decimal('100'),
            final_scoring=valid_scoring,
            unfilled_shift_count=0,
        ))
        self.assertFalse(_should_preserve_timeout_result(
            timed_out=True,
            initial_score=Decimal('100'),
            final_score=Decimal('80'),
            final_scoring=valid_scoring,
            unfilled_shift_count=1,
        ))

    def test_incremental_night_volume_delta_prefers_remaining_capacity(self):
        window_start = date(2026, 12, 1)
        window_end = date(2027, 1, 31)
        row = {
            'window_start': window_start,
            'window_end': window_end,
            'min_shifts': Decimal('1'),
            'max_shifts': Decimal('2'),
            'min_penalty_weight': Decimal('10000'),
            'max_penalty_weight': Decimal('10000'),
        }
        key = (window_start, window_end)

        self.assertEqual(
            _night_volume_delta_from_totals(
                [row], {key: Decimal('0')}, date(2027, 1, 5),
            ),
            Decimal('-10000'),
        )
        self.assertEqual(
            _night_volume_delta_from_totals(
                [row], {key: Decimal('1')}, date(2027, 1, 5),
            ),
            Decimal('0'),
        )
        self.assertEqual(
            _night_volume_delta_from_totals(
                [row], {key: Decimal('2')}, date(2027, 1, 5),
            ),
            Decimal('10000'),
        )

        self.assertEqual(
            _night_volume_pressure_from_totals(
                [row], {key: Decimal('1')}, date(2027, 1, 5),
            ),
            Decimal('0.5'),
        )

    def test_incremental_initial_fill_workload_delta_matches_range_penalty(self):
        window_start = date(2026, 12, 1)
        window_end = date(2027, 1, 31)
        row = {
            'window_start': window_start,
            'window_end': window_end,
            'units': 'HOURS',
            'min_value': Decimal('100'),
            'max_value': Decimal('120'),
            'min_penalty_weight': Decimal('10000'),
            'max_penalty_weight': Decimal('10000'),
        }
        key = (window_start, window_end, 'HOURS')

        self.assertEqual(
            _workload_rule_delta_from_totals(
                [row], {key: Decimal('90')}, date(2027, 1, 5), Decimal('8'),
            ),
            Decimal('-80000'),
        )
        self.assertEqual(
            _workload_rule_delta_from_totals(
                [row], {key: Decimal('118')}, date(2027, 1, 5), Decimal('8'),
            ),
            Decimal('60000'),
        )

    def test_workload_hours_score_is_per_hour_outside_configured_range(self):
        target = {
            'rules': [{
                'units': 'HOURS',
                'min_value': Decimal('45'),
                'max_value': Decimal('55'),
                'min_penalty_weight': Decimal('10000'),
                'max_penalty_weight': Decimal('10000'),
            }],
        }
        expected_scores = {
            '55': '0',
            '56': '10000',
            '57': '20000',
            '58': '30000',
            '44': '10000',
            '43': '20000',
        }

        for assigned_hours, expected_score in expected_scores.items():
            with self.subTest(assigned_hours=assigned_hours):
                self.assertEqual(
                    _workload_schedule_score(
                        target,
                        assigned_hours=Decimal(assigned_hours),
                        assigned_shifts=0,
                    ),
                    Decimal(expected_score),
                )

    def test_workload_shifts_score_is_per_shift_outside_configured_range(self):
        target = {
            'rules': [{
                'units': 'SHIFTS',
                'min_value': Decimal('5'),
                'max_value': Decimal('7'),
                'min_penalty_weight': Decimal('10000'),
                'max_penalty_weight': Decimal('10000'),
            }],
        }
        expected_scores = {
            7: '0',
            8: '10000',
            9: '20000',
            4: '10000',
            3: '20000',
        }

        for assigned_shifts, expected_score in expected_scores.items():
            with self.subTest(assigned_shifts=assigned_shifts):
                self.assertEqual(
                    _workload_schedule_score(
                        target,
                        assigned_hours=Decimal('0'),
                        assigned_shifts=assigned_shifts,
                    ),
                    Decimal(expected_score),
                )

    def test_initial_fill_workload_guard_ranks_above_max_below_inside_range(self):
        window_start = date(2026, 7, 1)
        window_end = date(2026, 7, 31)
        range_row = {
            'period_type': 'SCHEDULE_BLOCK',
            'units': 'SHIFTS',
            'min_value': Decimal('2'),
            'max_value': Decimal('4'),
            'window_start': window_start,
            'window_end': window_end,
        }
        reduced_rank, reduced_debug = _initial_fill_workload_guard(
            [range_row],
            {'date': window_start, 'values': {(window_start, window_end, 'SHIFTS'): Decimal('4')}},
            Decimal('8'),
        )
        full_rank, _full_debug = _initial_fill_workload_guard(
            [{**range_row, 'max_value': Decimal('8')}],
            {'date': window_start, 'values': {(window_start, window_end, 'SHIFTS'): Decimal('4')}},
            Decimal('8'),
        )

        self.assertGreater(reduced_rank, full_rank)
        self.assertEqual(reduced_debug['after'], 5.0)

    def test_initial_fill_workload_guard_does_not_block_only_valid_candidate(self):
        window_start = date(2026, 7, 1)
        window_end = date(2026, 7, 31)
        rank, debug = _initial_fill_workload_guard(
            [{
                'period_type': 'SCHEDULE_BLOCK',
                'units': 'HOURS',
                'min_value': Decimal('0'),
                'max_value': Decimal('8'),
                'window_start': window_start,
                'window_end': window_end,
            }],
            {'date': window_start, 'values': {(window_start, window_end, 'HOURS'): Decimal('8')}},
            Decimal('8'),
        )

        valid_candidates = [(rank, 'reduced-contract-physician')]
        self.assertEqual(min(valid_candidates)[1], 'reduced-contract-physician')
        self.assertEqual(debug['ranking_penalty'], 2)

    def test_initial_fill_scarcity_uses_remaining_capacity_in_each_period(self):
        month_start = date(2027, 1, 1)
        month_end = date(2027, 1, 31)
        block_end = date(2027, 3, 31)
        rows = [
            {
                'window_start': month_start, 'window_end': month_end,
                'units': 'HOURS', 'min_value': Decimal('80'),
            },
            {
                'window_start': month_start, 'window_end': block_end,
                'units': 'SHIFTS', 'min_value': Decimal('20'),
            },
        ]
        totals = {
            (month_start, month_end, 'HOURS'): Decimal('40'),
            (month_start, block_end, 'SHIFTS'): Decimal('5'),
        }
        self.assertEqual(
            _initial_fill_workload_scarcity(
                rows, totals, {0: Decimal('50'), 1: Decimal('30')}, month_start,
            ),
            Decimal('0.8'),
        )
        self.assertEqual(
            _initial_fill_workload_scarcity(
                rows, totals, {0: Decimal('200'), 1: Decimal('30')}, month_start,
            ),
            Decimal('0.5'),
        )
        self.assertEqual(
            _initial_fill_workload_scarcity(
                rows, totals, {0: Decimal('1'), 1: Decimal('30')}, month_start,
            ),
            Decimal('1'),
        )
        self.assertEqual(
            _initial_fill_workload_scarcity(
                rows, totals, {0: Decimal('50'), 1: Decimal('30')}, date(2027, 2, 1),
            ),
            Decimal('0.5'),
        )

    def test_shift_template_generated_name_uses_facility_short_name(self):
        facility = Facility.objects.create(name='Berkeley Hospital', short_name='Berkeley')
        template = ShiftTemplate.objects.create(
            facility=facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )

        self.assertEqual(template.name, 'Berkeley 7a-4p')

    def test_shift_template_occurrence_respects_inclusive_availability_window(self):
        facility = Facility.objects.create(name='Window Hospital', short_name='Window')
        template = ShiftTemplate.objects.create(
            facility=facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Monday'],
            availability_start_date=date(2027, 2, 8),
            availability_end_date=date(2027, 2, 15),
        )

        self.assertFalse(template.occurs_on(date(2027, 2, 1)))
        self.assertTrue(template.occurs_on(date(2027, 2, 8)))
        self.assertTrue(template.occurs_on(date(2027, 2, 15)))
        self.assertFalse(template.occurs_on(date(2027, 2, 22)))

    def test_shift_template_rejects_reversed_availability_window(self):
        domain = Domain.objects.create(name='Availability Window Domain')
        facility = Facility.objects.create(
            region=domain.region,
            name='Availability Window Hospital',
            short_name='Window',
        )
        serializer = ShiftTemplateSerializer(data={
            'domain': domain.id,
            'facility': facility.id,
            'start_time': '07:00',
            'end_time': '16:00',
            'availability_type': 'RECURRING',
            'active_days_of_week': ['Monday'],
            'specific_dates': [],
            'availability_start_date': '2027-03-01',
            'availability_end_date': '2027-02-28',
            'weekend_days': [],
            'date_specific_weekend': False,
            'night_shift': False,
            'default_staffing_count': 1,
            'active': True,
        })

        self.assertFalse(serializer.is_valid())
        self.assertIn('availability_end_date', serializer.errors)


class ScheduleBlockSerializerTests(TestCase):
    def setUp(self):
        self.domain = Domain.objects.create(name='Serializer Domain', active=True)

    def test_schedule_block_length_cannot_exceed_twelve_months(self):
        serializer = ScheduleBlockSerializer(
            data={
                'domain': self.domain.id,
                'start_date': '2026-01-01',
                'end_date': '2027-02-01',
                'request_open_datetime': '2025-11-01T00:00:00Z',
                'request_close_datetime': '2025-12-01T00:00:00Z',
            }
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn('end_date', serializer.errors)

    def test_request_close_must_be_after_open(self):
        serializer = ScheduleBlockSerializer(
            data={
                'domain': self.domain.id,
                'start_date': '2026-01-01',
                'end_date': '2026-01-31',
                'request_open_datetime': '2025-11-01T00:00:00Z',
                'request_close_datetime': '2025-11-01T00:00:00Z',
            }
        )

        self.assertFalse(serializer.is_valid())
        self.assertIn('request_close_datetime', serializer.errors)


class ScheduleBlockApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(username='scheduler', password='password123')
        scheduler_group, _ = Group.objects.get_or_create(name='Scheduler')
        self.user.groups.add(scheduler_group)
        self.client.force_authenticate(user=self.user)
        self.domain = Domain.objects.create(name='Schedule Block Domain', active=True)
        self.scheduler_role = RoleTemplate.objects.create(
            region=self.domain.region,
            name='Schedule Block Test Scheduler',
            permissions=sorted(SCHEDULER_DEFAULTS),
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=self.user,
            role=DomainMembership.Role.SCHEDULER,
            role_template=self.scheduler_role,
            clinically_active=False,
        )

    def _create_block(self, **overrides):
        defaults = {
            'start_date': date(2026, 7, 1),
            'end_date': date(2026, 7, 31),
            'request_open_datetime': timezone.make_aware(datetime(2026, 5, 1, 12, 0, 0)),
            'request_close_datetime': timezone.make_aware(datetime(2026, 5, 15, 12, 0, 0)),
            'build_status': ScheduleBlock.BuildStatus.PRE_BUILD,
            'domain': self.domain,
        }
        defaults.update(overrides)
        return ScheduleBlock.objects.create(**defaults)

    def test_list_can_be_filtered_to_one_domain_and_returns_region_context(self):
        included = self._create_block()
        other_domain = Domain.objects.create(name='Other Schedule Domain', active=True)
        self._create_block(
            domain=other_domain,
            start_date=date(2026, 8, 1),
            end_date=date(2026, 8, 31),
        )

        response = self.client.get(f'/api/schedule-blocks/?domain={self.domain.id}')

        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['id'] for item in response.json()], [included.id])
        self.assertEqual(response.json()[0]['domain'], self.domain.id)
        self.assertEqual(response.json()[0]['domain_name'], self.domain.name)
        self.assertEqual(response.json()[0]['region'], self.domain.region_id)
        self.assertEqual(response.json()[0]['region_name'], self.domain.region.name)

    def test_schedule_block_domain_cannot_be_changed(self):
        block = self._create_block()
        other_domain = Domain.objects.create(name='Immutable Domain', active=True)

        response = self.client.patch(
            f'/api/schedule-blocks/{block.id}/',
            data={'domain': other_domain.id},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        block.refresh_from_db()
        self.assertEqual(block.domain, self.domain)

    def test_published_overlap_is_scoped_to_domain(self):
        self._create_block(
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )
        other_domain = Domain.objects.create(name='Independent Region Schedule', active=True)
        DomainMembership.objects.create(
            domain=other_domain,
            user=self.user,
            role=DomainMembership.Role.SCHEDULER,
            role_template=self.scheduler_role,
            clinically_active=False,
        )

        response = self.client.post(
            '/api/schedule-blocks/',
            data={
                'domain': other_domain.id,
                'start_date': '2026-07-01',
                'end_date': '2026-07-31',
                'request_open_datetime': '2026-05-01T12:00:00Z',
                'request_close_datetime': '2026-05-15T12:00:00Z',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['domain'], other_domain.id)

    def test_delete_allowed_for_unpublished_build_block(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.BUILD)

        response = self.client.delete(f'/api/schedule-blocks/{block.id}/')

        self.assertEqual(response.status_code, 204)
        self.assertFalse(ScheduleBlock.objects.filter(id=block.id).exists())

    def test_delete_unpublished_block_removes_applied_import_audit(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.BUILD)
        schedule_import = ScheduleImportBatch.objects.create(
            organization=self.domain.organization,
            domain=self.domain,
            schedule_block=block,
            import_start_date=block.start_date,
            import_end_date=block.end_date,
            actor=self.user,
            status=ScheduleImportBatch.Status.APPLIED,
            source_filename='schedule.xlsx',
            source_format='xlsx',
            source_sha256='0' * 64,
            source_file=b'example',
        )

        response = self.client.delete(f'/api/schedule-blocks/{block.id}/')

        self.assertEqual(response.status_code, 204)
        self.assertFalse(ScheduleBlock.objects.filter(id=block.id).exists())
        self.assertFalse(ScheduleImportBatch.objects.filter(id=schedule_import.id).exists())

    def test_delete_unpublished_block_handles_split_shift_instances(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.BUILD)
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Split Shift Version',
        )
        facility = Facility.objects.create(
            name='Split Shift Facility',
            short_name='Split',
            region=self.domain.region,
        )
        template = ShiftTemplate.objects.create(
            domain=self.domain,
            facility=facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            active=True,
        )
        parent = ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=block,
            date=block.start_date,
            shift_template=template,
            facility=facility,
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
        )
        ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=block,
            date=block.start_date,
            shift_template=template,
            facility=facility,
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 13, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
            split_parent=parent,
            segment_start_time=time(13, 0),
            segment_end_time=time(19, 0),
        )

        response = self.client.delete(f'/api/schedule-blocks/{block.id}/')

        self.assertEqual(response.status_code, 204)
        self.assertFalse(ScheduleBlock.objects.filter(id=block.id).exists())

    def test_active_optimizer_run_statistics_count_designated_weekend_and_night_shifts(self):
        block = self._create_block(
            build_status=ScheduleBlock.BuildStatus.BUILD,
            end_date=date(2026, 8, 31),
        )
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Statistics Version',
        )
        run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='OPTIMIZER_V2',
            is_active=True,
            final_score=Decimal('1234'),
        )
        physician_user = get_user_model().objects.create_user(
            username='stats-user',
            first_name='Alice',
            last_name='Zimmer',
        )
        physician = Physician.objects.create(user=physician_user)
        facility = Facility.objects.create(
            name='Statistics Facility',
            short_name='Stats',
            region=self.domain.region,
            sort_order=1,
        )
        day_template = ShiftTemplate.objects.create(
            domain=self.domain,
            facility=facility,
            start_time=time(7, 0),
            end_time=time(15, 0),
            active_days_of_week=['Friday'],
            weekend_days=['Friday'],
            night_shift=False,
        )
        night_template = ShiftTemplate.objects.create(
            domain=self.domain,
            facility=facility,
            start_time=time(21, 0),
            end_time=time(7, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=True,
        )
        contract = Contract.objects.create(
            domain=self.domain,
            name='Statistics Contract',
            workload_settings={'period_rules': [
                {
                    'period_type': 'MONTH', 'units': 'HOURS',
                    'min_value': '9', 'max_value': '9',
                },
                {
                    'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                    'min_value': '20', 'max_value': '20',
                },
                {
                    'period_type': 'SCHEDULE_BLOCK', 'units': 'SHIFTS',
                    'min_value': '1', 'max_value': '1',
                },
            ]},
            night_settings={'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK',
                'min_shifts': '2', 'max_shifts': '2',
            }]},
            weekend_settings={'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK',
                'min_volume': '0', 'max_volume': '0',
            }]},
            shift_settings={'rules': [
                {
                    'shift_template_ids': [day_template.id],
                    'period_rules': [{
                        'period_type': 'SCHEDULE_BLOCK', 'units': 'SHIFTS',
                        'min_value': '0', 'max_value': '0',
                    }],
                },
                {
                    'shift_template_ids': [night_template.id],
                    'period_rules': [{
                        'period_type': 'SCHEDULE_BLOCK', 'units': 'SHIFTS',
                        'min_value': '2', 'max_value': '2',
                    }],
                },
                {
                    'shift_template_ids': [day_template.id, night_template.id],
                    'period_rules': [{
                        'period_type': 'SCHEDULE_BLOCK', 'units': 'SHIFTS',
                        'min_value': '99', 'max_value': '99',
                    }],
                },
            ]},
            facility_settings={'rules': [{
                'facility_id': facility.id,
                'period_rules': [{
                    'period_type': 'SCHEDULE_BLOCK', 'units': 'SHIFTS',
                    'min_value': '3', 'max_value': '3',
                }],
            }]},
        )
        contract.facilities.add(facility)
        ContractUserAssignment.objects.create(
            contract=contract,
            physician=physician,
        )
        day_instance = ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=block,
            date=date(2026, 7, 3),
            shift_template=day_template,
            facility=facility,
            start_datetime=timezone.make_aware(datetime(2026, 7, 3, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 3, 15, 0)),
        )
        night_instance = ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=block,
            date=date(2026, 8, 3),
            shift_template=night_template,
            facility=facility,
            start_datetime=timezone.make_aware(datetime(2026, 8, 3, 21, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 8, 4, 7, 0)),
        )
        for instance in (day_instance, night_instance):
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                optimizer_run=run,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            )

        response = self.client.get(f'/api/optimizer-runs/{run.id}/statistics/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data['month_columns'], [
            {'key': '2026-07', 'label': 'Jul 2026'},
            {'key': '2026-08', 'label': 'Aug 2026'},
        ])
        self.assertEqual([column['id'] for column in data['shift_columns']], [day_template.id, night_template.id])
        self.assertEqual(len(data['users']), 1)
        user_stats = data['users'][0]
        self.assertEqual(user_stats['display_name'], 'Alice Zimmer')
        self.assertEqual(user_stats['total_hours'], 18.0)
        self.assertEqual(user_stats['monthly_hours'], {'2026-07': 8.0, '2026-08': 10.0})
        self.assertEqual(user_stats['total_shifts'], 2)
        self.assertEqual(user_stats['weekend_shifts'], 1)
        self.assertEqual(user_stats['night_shifts'], 1)
        self.assertEqual(user_stats['shift_counts'], {str(day_template.id): 1, str(night_template.id): 1})
        limits = user_stats['limits']
        self.assertEqual(
            (limits['total_hours']['minimum'], limits['total_hours']['maximum']),
            (20.0, 20.0),
        )
        self.assertEqual(limits['total_hours']['rules'][0], {
            'name': 'Workload hours', 'scope': 'Schedule Block',
            'units': 'Hours', 'minimum': 20.0, 'maximum': 20.0,
        })
        self.assertEqual(limits['monthly_hours']['2026-07']['rules'][0]['scope'], 'Jul 2026')
        self.assertEqual(limits['night_shifts']['rules'][0]['name'], 'Night shifts')
        self.assertEqual(limits['weekend_shifts']['rules'][0]['name'], 'Weekend shifts')
        self.assertEqual(
            limits['facility_shift_counts'][str(facility.id)]['rules'][0]['name'],
            facility.name,
        )
        self.assertEqual(
            limits['shift_counts'][str(day_template.id)]['rules'][0]['name'],
            day_template.generated_name(),
        )

    def test_delete_requires_published_block_to_be_unpublished_first(self):
        block = self._create_block(
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )

        response = self.client.delete(f'/api/schedule-blocks/{block.id}/')

        self.assertEqual(response.status_code, 400)
        self.assertTrue(ScheduleBlock.objects.filter(id=block.id).exists())

    def test_enter_preview_uses_the_explicitly_selected_completed_run(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.BUILD)
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Preview Version',
        )
        run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=3,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('25'),
        )

        response = self.client.post(
            f'/api/schedule-blocks/{block.id}/enter-preview/',
            data={'optimizer_run_id': run.id},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        block.refresh_from_db()
        self.assertEqual(block.build_status, ScheduleBlock.BuildStatus.PREVIEW)
        self.assertEqual(block.preview_optimizer_run_id, run.id)
        self.assertEqual(response.json()['preview_run_number'], 3)

    @override_settings(ATLAS_SCORING_REVISION='score.current')
    def test_enter_preview_rejects_run_from_prior_scoring_revision(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.BUILD)
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Prior Scoring Version',
        )
        run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=3,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('25'),
            scoring_revision='score.prior',
        )

        response = self.client.post(
            f'/api/schedule-blocks/{block.id}/enter-preview/',
            data={'optimizer_run_id': run.id},
            format='json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('prior schedule or scoring rules', response.json()['optimizer_run_id'])
        block.refresh_from_db()
        self.assertEqual(block.build_status, ScheduleBlock.BuildStatus.BUILD)
        self.assertIsNone(block.preview_optimizer_run_id)
        self.assertTrue(OptimizerRunSerializer(run).data['score_is_stale'])

    def test_enter_preview_requires_an_explicit_completed_run(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.BUILD)

        response = self.client.post(
            f'/api/schedule-blocks/{block.id}/enter-preview/', data={}, format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('optimizer_run_id', response.json())
        block.refresh_from_db()
        self.assertEqual(block.build_status, ScheduleBlock.BuildStatus.BUILD)
        self.assertIsNone(block.preview_optimizer_run_id)

    def test_preview_workspace_defaults_to_the_bound_preview_run(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.PREVIEW)
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Bound Preview Version',
        )
        preview_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            is_active=False,
        )
        OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )
        block.preview_optimizer_run = preview_run
        block.save(update_fields=['preview_optimizer_run'])

        response = self.client.get(f'/api/schedule-blocks/{block.id}/build/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['selected_optimizer_run']['id'], preview_run.id)
        self.assertEqual(response.json()['schedule_block']['preview_run_number'], 1)

    def test_publish_sets_archive_and_timestamp(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.PREVIEW)
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Publish Version',
        )
        run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
        )
        block.preview_optimizer_run = run
        block.save(update_fields=['preview_optimizer_run'])

        response = self.client.post(
            f'/api/schedule-blocks/{block.id}/publish/',
            data={'optimizer_run_id': run.id},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        block.refresh_from_db()
        self.assertEqual(block.build_status, ScheduleBlock.BuildStatus.ARCHIVE)
        self.assertIsNotNone(block.published_at)

    def test_publish_uses_the_explicitly_selected_completed_run(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.PREVIEW)
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Independent V2 Result',
        )
        older_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            is_active=False,
            final_score=Decimal('100'),
        )
        latest_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
            final_score=Decimal('0'),
        )
        block.preview_optimizer_run = older_run
        block.save(update_fields=['preview_optimizer_run'])

        response = self.client.post(
            f'/api/schedule-blocks/{block.id}/publish/',
            data={'optimizer_run_id': older_run.id},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        version.refresh_from_db()
        self.assertEqual(version.published_optimizer_run_id, older_run.id)
        self.assertNotEqual(version.published_optimizer_run_id, latest_run.id)

    def test_publish_requires_an_explicit_completed_run(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.PREVIEW)

        response = self.client.post(
            f'/api/schedule-blocks/{block.id}/publish/', data={}, format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('optimizer_run_id', response.json())
        block.refresh_from_db()
        self.assertIsNone(block.published_at)

    def test_publish_rejects_a_completed_run_other_than_the_preview_run(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.PREVIEW)
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Preview Publication Version',
        )
        preview_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
        )
        other_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            status=OptimizerRun.Status.COMPLETED,
        )
        block.preview_optimizer_run = preview_run
        block.save(update_fields=['preview_optimizer_run'])

        response = self.client.post(
            f'/api/schedule-blocks/{block.id}/publish/',
            data={'optimizer_run_id': other_run.id},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        block.refresh_from_db()
        self.assertIsNone(block.published_at)
        self.assertEqual(block.preview_optimizer_run_id, preview_run.id)

    def test_publish_captures_run_and_freezes_scoring_until_unpublished(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.PREVIEW)
        domain = self.domain
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=domain,
            version_number=1,
            name='Publication Snapshot Version',
        )
        published_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=7,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
            final_score=Decimal('321'),
            score_breakdown={'total_score': 321.0},
        )
        contract = Contract.objects.create(
            domain=domain,
            name='Publication Snapshot Contract',
            active=True,
        )
        block.preview_optimizer_run = published_run
        block.save(update_fields=['preview_optimizer_run'])

        response = self.client.post(
            f'/api/schedule-blocks/{block.id}/publish/',
            data={'optimizer_run_id': published_run.id},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['published_runs'][0]['run_number'], 7)
        version.refresh_from_db()
        published_run.refresh_from_db()
        self.assertEqual(version.published_optimizer_run_id, published_run.id)
        self.assertTrue(version.published_violation_report)
        self.assertTrue(version.original_published_snapshot)
        self.assertFalse(version.score_is_stale)
        self.assertFalse(published_run.score_is_stale)

        api._mark_contract_domain_scores_stale(contract)
        version.refresh_from_db()
        published_run.refresh_from_db()
        self.assertFalse(version.score_is_stale)
        self.assertFalse(published_run.score_is_stale)

        context = self.client.get(f'/api/schedule-blocks/{block.id}/build/').json()
        self.assertIsNone(context['workload_feasibility'])
        self.assertEqual(
            context['selected_version']['published_optimizer_run']['run_number'],
            7,
        )
        self.assertTrue(
            next(run for run in context['optimizer_runs'] if run['id'] == published_run.id)[
                'is_published'
            ]
        )

        frozen_report = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/'
        )
        self.assertEqual(frozen_report.status_code, 200)
        self.assertEqual(frozen_report.json(), version.published_violation_report)

        unpublish = self.client.post(
            f'/api/schedule-blocks/{block.id}/unpublish/', data={}, format='json',
        )
        self.assertEqual(unpublish.status_code, 200)
        version.refresh_from_db()
        published_run.refresh_from_db()
        self.assertEqual(version.published_optimizer_run_id, published_run.id)
        self.assertTrue(version.published_violation_report)
        self.assertTrue(version.original_published_snapshot)
        self.assertTrue(version.score_is_stale)
        self.assertTrue(published_run.score_is_stale)
        context = self.client.get(f'/api/schedule-blocks/{block.id}/build/').json()
        self.assertIsNotNone(context['workload_feasibility'])

    def test_unpublish_returns_archived_block_to_build(self):
        block = self._create_block(
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )

        response = self.client.post(f'/api/schedule-blocks/{block.id}/unpublish/', data={}, format='json')

        self.assertEqual(response.status_code, 200)
        block.refresh_from_db()
        self.assertEqual(block.build_status, ScheduleBlock.BuildStatus.BUILD)
        self.assertIsNone(block.published_at)

    def test_expired_run_cleanup_preserves_live_run_and_pauses_in_build(self):
        expired_block = self._create_block(
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now() - timedelta(days=31),
        )
        expired_version = ScheduleVersion.objects.create(
            schedule_block=expired_block,
            domain=self.domain,
            version_number=1,
            name='Expired published schedule',
        )
        live_run = OptimizerRun.objects.create(
            schedule_version=expired_version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
        )
        unused_run = OptimizerRun.objects.create(
            schedule_version=expired_version,
            run_number=2,
            status=OptimizerRun.Status.COMPLETED,
        )
        expired_version.published_optimizer_run = live_run
        expired_version.save(update_fields=['published_optimizer_run'])

        build_block = self._create_block(
            start_date=date(2026, 8, 1),
            end_date=date(2026, 8, 31),
            build_status=ScheduleBlock.BuildStatus.BUILD,
            published_at=None,
        )
        build_version = ScheduleVersion.objects.create(
            schedule_block=build_block,
            domain=self.domain,
            version_number=1,
            name='Reopened build',
        )
        build_run = OptimizerRun.objects.create(
            schedule_version=build_version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
        )

        call_command('purge_expired_optimizer_runs')

        self.assertTrue(OptimizerRun.objects.filter(id=live_run.id).exists())
        self.assertFalse(OptimizerRun.objects.filter(id=unused_run.id).exists())
        self.assertTrue(OptimizerRun.objects.filter(id=build_run.id).exists())

    def test_published_schedule_uses_frozen_published_run_assignments(self):
        block = self._create_block(
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )
        domain = self.domain
        facility = Facility.objects.create(name='Published Hospital', short_name='PUB', sort_order=7)
        physician_user = get_user_model().objects.create_user(
            username='published@example.com',
            first_name='Published',
            last_name='Physician',
        )
        physician = Physician.objects.create(user=physician_user, display_name='Published Physician')
        template = ShiftTemplate.objects.create(
            facility=facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=domain,
            version_number=1,
            name='Published Version',
        )
        instance = ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=block,
            date=date(2026, 7, 1),
            shift_template=template,
            facility=facility,
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 1, 16, 0)),
            required_staffing=1,
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        active_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=physician,
            created_by=self.user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=active_run,
        )
        version.published_optimizer_run = active_run
        version.save(update_fields=['published_optimizer_run'])
        active_run.is_active = False
        active_run.save(update_fields=['is_active'])
        later_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )
        later_user = get_user_model().objects.create_user(
            username='later@example.com',
            first_name='Later',
            last_name='Physician',
        )
        later_physician = Physician.objects.create(
            user=later_user,
            display_name='Later Physician',
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=later_physician,
            created_by=self.user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=later_run,
        )

        response = self.client.get('/api/published-schedule/')

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload), 1)
        self.assertEqual(payload[0]['physician_name'], 'Published Physician')
        self.assertEqual(payload[0]['facility_name'], 'Published Hospital')
        self.assertEqual(payload[0]['facility_short_name'], 'PUB')
        self.assertEqual(payload[0]['facility_sort_order'], 7)
        self.assertEqual(payload[0]['domain'], domain.id)
        self.assertEqual(payload[0]['domain_name'], domain.name)
        self.assertEqual(payload[0]['region'], domain.region_id)
        self.assertNotEqual(payload[0]['physician_name'], 'Later Physician')

    def test_published_schedule_recovers_latest_completed_independent_run(self):
        block = self._create_block(
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )
        facility = Facility.objects.create(
            name='Independent Run Hospital', short_name='IRH', sort_order=1,
        )
        physician_user = get_user_model().objects.create_user(
            username='independent@example.com', first_name='Independent', last_name='APP',
        )
        physician = Physician.objects.create(
            user=physician_user, display_name='Independent APP',
        )
        template = ShiftTemplate.objects.create(
            facility=facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            version_number=1,
            name='Published Independent Version',
        )
        instance = ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=block,
            date=date(2026, 7, 1),
            shift_template=template,
            facility=facility,
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
            required_staffing=1,
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        independent_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=4,
            status=OptimizerRun.Status.COMPLETED,
            is_active=False,
            final_score=Decimal('0'),
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=physician,
            created_by=self.user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=independent_run,
        )

        response = self.client.get('/api/published-schedule/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]['physician_name'], 'Independent APP')

    def test_published_schedule_authority_is_independent_per_domain(self):
        other_domain = Domain.objects.create(name='APP Schedule Domain', active=True)
        first_block = self._create_block(
            domain=self.domain,
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now() - timedelta(minutes=1),
        )
        second_block = self._create_block(
            domain=other_domain,
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )

        published_blocks, authority = api._published_schedule_authority([
            self.domain.id,
            other_domain.id,
        ])

        self.assertEqual({block.id for block in published_blocks}, {first_block.id, second_block.id})
        self.assertEqual(authority[(self.domain.id, date(2026, 7, 1))], first_block.id)
        self.assertEqual(authority[(other_domain.id, date(2026, 7, 1))], second_block.id)

    def test_preview_block_fields_are_read_only(self):
        block = self._create_block(build_status=ScheduleBlock.BuildStatus.PREVIEW)

        response = self.client.patch(
            f'/api/schedule-blocks/{block.id}/',
            data={'end_date': '2026-08-31'},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        block.refresh_from_db()
        self.assertEqual(block.end_date, date(2026, 7, 31))


class ScheduleRequestApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()

        self.scheduler_user = get_user_model().objects.create_user(
            username='scheduler@example.com',
            email='scheduler@example.com',
            password='password123',
        )
        scheduler_group, _ = Group.objects.get_or_create(name='Scheduler')
        self.scheduler_user.groups.add(scheduler_group)

        self.physician_user = get_user_model().objects.create_user(
            username='physician@example.com',
            email='physician@example.com',
            password='password123',
            first_name='Pat',
            last_name='Physician',
        )
        self.physician = Physician.objects.create(user=self.physician_user, display_name='Pat Physician')

        self.facility = Facility.objects.create(name='Main Hospital', short_name='Main')
        self.shift_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )

        self.block = ScheduleBlock.objects.create(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 31),
            request_open_datetime=timezone.now() - timedelta(days=1),
            request_close_datetime=timezone.now() + timedelta(days=1),
            build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
        )
        self.scheduler_role = RoleTemplate.objects.create(
            region=self.block.domain.region,
            name='Request Test Scheduler',
            permissions=sorted(SCHEDULER_DEFAULTS),
        )
        self.clinical_role = RoleTemplate.objects.create(
            region=self.block.domain.region,
            name='Request Test Clinician',
            permissions=sorted(CLINICAL_DEFAULTS),
        )
        DomainMembership.objects.create(
            domain=self.block.domain,
            user=self.scheduler_user,
            role=DomainMembership.Role.SCHEDULER,
            role_template=self.scheduler_role,
            clinically_active=False,
        )
        DomainMembership.objects.create(
            domain=self.block.domain,
            user=self.physician_user,
            role=DomainMembership.Role.STAFF_PHYSICIAN,
            role_template=self.clinical_role,
            clinically_active=True,
        )

    def _assign_contract(self, request_settings, facilities=None):
        domain = self.block.domain
        contract = Contract.objects.create(
            domain=domain,
            name='Request Contract',
            active=True,
            request_settings=request_settings,
        )
        contract.facilities.set(facilities or [self.facility])
        ContractUserAssignment.objects.create(
            contract=contract,
            domain=domain,
            physician=self.physician,
        )
        return contract

    def test_scheduler_can_store_user_and_admin_request_same_day(self):
        self.client.force_authenticate(user=self.scheduler_user)

        user_payload = {
            'physician_id': self.physician.id,
            'date': '2026-07-01',
            'request_scope': 'USER',
            'request_type': 'DAY_OFF',
            'weight': 'HIGH',
            'shift_template_ids': [],
        }
        admin_payload = {
            'physician_id': self.physician.id,
            'date': '2026-07-01',
            'request_scope': 'ADMIN',
            'request_type': 'DAY_OFF',
            'weight': 'FIXED',
            'shift_template_ids': [],
        }

        user_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data=user_payload,
            format='json',
        )
        admin_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data=admin_payload,
            format='json',
        )

        self.assertEqual(user_response.status_code, 200)
        self.assertEqual(admin_response.status_code, 200)
        self.assertEqual(ScheduleRequest.objects.filter(schedule_block=self.block).count(), 2)

    def test_scheduler_can_block_user_request_dates_and_context_exposes_them(self):
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.put(
            f'/api/schedule-blocks/{self.block.id}/requests/blocked-dates/',
            data={'dates': ['2026-07-15', '2026-07-12', '2026-07-15']},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['user_request_blocked_dates'], ['2026-07-12', '2026-07-15'])
        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )
        self.assertEqual(context_response.status_code, 200)
        self.assertEqual(
            context_response.json()['schedule_block']['user_request_blocked_dates'],
            ['2026-07-12', '2026-07-15'],
        )

        clear_response = self.client.put(
            f'/api/schedule-blocks/{self.block.id}/requests/blocked-dates/',
            data={'dates': []},
            format='json',
        )
        self.assertEqual(clear_response.status_code, 200)
        self.block.refresh_from_db()
        self.assertEqual(self.block.user_request_blocked_dates, [])

    def test_user_request_is_blocked_until_reopened_while_admin_request_remains_allowed(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'high_request_limit': '5',
                'medium_request_limit': '5',
                'low_request_unlimited': True,
            }
        )
        self.block.user_request_blocked_dates = ['2026-07-12', '2026-07-15']
        self.block.save(update_fields=['user_request_blocked_dates'])

        user_payload = {
            'physician_id': self.physician.id,
            'date': '2026-07-12',
            'request_scope': 'USER',
            'request_type': 'DAY_OFF',
            'weight': 'HIGH',
            'shift_template_ids': [],
        }
        self.client.force_authenticate(user=self.physician_user)
        user_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data=user_payload,
            format='json',
        )

        self.client.force_authenticate(user=self.scheduler_user)
        admin_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={**user_payload, 'request_scope': 'ADMIN', 'weight': 'MEDIUM'},
            format='json',
        )

        self.assertEqual(user_response.status_code, 400)
        self.assertIn('blocked', user_response.json()['date'].lower())
        self.assertEqual(admin_response.status_code, 200)
        self.assertFalse(ScheduleRequest.objects.filter(request_scope='USER').exists())
        self.assertTrue(ScheduleRequest.objects.filter(request_scope='ADMIN').exists())

        unblock_response = self.client.put(
            f'/api/schedule-blocks/{self.block.id}/requests/blocked-dates/',
            data={'dates': ['2026-07-15']},
            format='json',
        )
        self.assertEqual(unblock_response.status_code, 200)
        self.assertEqual(unblock_response.json()['user_request_blocked_dates'], ['2026-07-15'])

        self.client.force_authenticate(user=self.physician_user)
        reopened_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data=user_payload,
            format='json',
        )
        still_blocked_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={**user_payload, 'date': '2026-07-15'},
            format='json',
        )
        self.assertEqual(reopened_response.status_code, 200)
        self.assertEqual(still_blocked_response.status_code, 400)
        self.assertTrue(ScheduleRequest.objects.filter(schedule_block=self.block, request_scope='ADMIN').exists())

    def test_bulk_user_requests_reject_blocked_dates(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'high_request_limit': '5',
                'medium_request_limit': '5',
                'low_request_unlimited': True,
            }
        )
        self.block.user_request_blocked_dates = ['2026-07-12']
        self.block.save(update_fields=['user_request_blocked_dates'])
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={
                'physician_ids': [self.physician.id],
                'dates': ['2026-07-11', '2026-07-12'],
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('2026-07-12', response.json()['dates'])
        self.assertFalse(ScheduleRequest.objects.exists())

    def test_fixed_priority_is_not_available_for_user_requests(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'high_request_limit': '5',
                'medium_request_limit': '5',
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'FIXED',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('only available for Admin requests', response.json()['weight'])
        self.assertFalse(ScheduleRequest.objects.exists())

    def test_fixed_admin_requests_require_separate_permission(self):
        self.scheduler_role.permissions = ['administer_requests']
        self.scheduler_role.save(update_fields=['permissions', 'updated_at'])
        self.client.force_authenticate(user=self.scheduler_user)

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )
        fixed_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'ADMIN',
                'request_type': 'DAY_OFF',
                'weight': 'FIXED',
                'shift_template_ids': [],
            },
            format='json',
        )
        high_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-02',
                'request_scope': 'ADMIN',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(context_response.status_code, 200)
        self.assertFalse(context_response.json()['can_manage_fixed_requests'])
        self.assertEqual(fixed_response.status_code, 403)
        self.assertEqual(high_response.status_code, 200)
        self.assertEqual(ScheduleRequest.objects.count(), 1)

    def test_fixed_request_cannot_be_overwritten_without_separate_permission(self):
        fixed_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 1),
            request_scope=ScheduleRequest.RequestScope.ADMIN,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.FIXED,
            created_by=self.scheduler_user,
        )
        self.scheduler_role.permissions = ['administer_requests']
        self.scheduler_role.save(update_fields=['permissions', 'updated_at'])
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'ADMIN',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 403)
        fixed_request.refresh_from_db()
        self.assertEqual(fixed_request.weight, ScheduleRequest.Weight.FIXED)

    def test_non_admin_cannot_view_admin_requests(self):
        self._assign_contract({'allow_day_off': True, 'low_request_unlimited': True})
        user_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 1),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.LOW,
            created_by=self.physician_user,
        )
        admin_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 2),
            request_scope=ScheduleRequest.RequestScope.ADMIN,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.FIXED,
            created_by=self.scheduler_user,
        )
        self.client.force_authenticate(user=self.physician_user)

        list_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/')
        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )
        detail_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/{admin_request.id}/'
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual([item['id'] for item in list_response.json()], [user_request.id])
        self.assertEqual(context_response.status_code, 200)
        self.assertEqual(
            [item['id'] for item in context_response.json()['requests']],
            [user_request.id],
        )
        self.assertEqual(
            [item['id'] for item in context_response.json()['visible_requests']],
            [user_request.id],
        )
        self.assertEqual(context_response.json()['request_totals']['ADMIN']['FIXED'], 0)
        self.assertEqual(detail_response.status_code, 403)

    def test_preview_block_rejects_request_writes(self):
        self.client.force_authenticate(user=self.scheduler_user)
        self.block.build_status = ScheduleBlock.BuildStatus.PREVIEW
        self.block.save(update_fields=['build_status', 'updated_at'])

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(ScheduleRequest.objects.count(), 0)

    def test_single_request_rejects_dates_outside_schedule_block(self):
        self.client.force_authenticate(user=self.scheduler_user)
        request_url = f'/api/schedule-blocks/{self.block.id}/requests/upsert/'
        common_payload = {
            'physician_id': self.physician.id,
            'request_scope': 'USER',
            'request_type': 'DAY_OFF',
            'weight': 'HIGH',
            'shift_template_ids': [],
        }

        before_response = self.client.post(
            request_url,
            data={**common_payload, 'date': '2026-06-30'},
            format='json',
        )
        after_response = self.client.post(
            request_url,
            data={**common_payload, 'date': '2026-08-01'},
            format='json',
        )

        self.assertEqual(before_response.status_code, 400)
        self.assertEqual(after_response.status_code, 400)
        self.assertEqual(ScheduleRequest.objects.count(), 0)

    def test_request_reads_and_counters_exclude_dates_outside_schedule_block(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'high_request_limit': '5',
                'medium_request_limit': '5',
                'low_request_unlimited': True,
            }
        )
        in_range = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 1),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.MEDIUM,
            created_by=self.scheduler_user,
        )
        ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 8, 1),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.HIGH,
            created_by=self.scheduler_user,
        )
        self.client.force_authenticate(user=self.scheduler_user)

        list_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/')
        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual([item['id'] for item in list_response.json()], [in_range.id])
        self.assertEqual(context_response.status_code, 200)
        self.assertEqual([item['id'] for item in context_response.json()['requests']], [in_range.id])
        self.assertEqual([item['id'] for item in context_response.json()['visible_requests']], [in_range.id])
        self.assertEqual(context_response.json()['request_counters']['MEDIUM']['used'], 1)
        self.assertEqual(context_response.json()['request_counters']['HIGH']['used'], 0)

    def test_request_context_separates_scope_totals_and_counts_weekends_independent_of_priority(self):
        self.shift_template.active_days_of_week = ['Friday']
        self.shift_template.weekend_days = ['Friday']
        self.shift_template.save(update_fields=['active_days_of_week', 'weekend_days'])
        self._assign_contract({'allow_day_off': True, 'allow_shift_off': True})
        user_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 3),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.HIGH,
            created_by=self.scheduler_user,
        )
        admin_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 3),
            request_scope=ScheduleRequest.RequestScope.ADMIN,
            request_type=ScheduleRequest.RequestType.SHIFT_OFF,
            weight=ScheduleRequest.Weight.FIXED,
            created_by=self.scheduler_user,
        )
        admin_request.shift_templates.add(self.shift_template)
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )

        self.assertEqual(response.status_code, 200)
        totals = response.json()['request_totals']
        self.assertEqual(totals['USER']['HIGH'], 1)
        self.assertEqual(totals['USER']['WEEKEND'], 1)
        self.assertEqual(totals['ADMIN']['FIXED'], 1)
        self.assertEqual(totals['ADMIN']['WEEKEND'], 1)
        self.assertEqual(totals['USER']['MEDIUM'], 0)

    def test_stale_request_outside_schedule_block_is_not_available_by_detail(self):
        stale_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 8, 1),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.HIGH,
            created_by=self.scheduler_user,
        )
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/{stale_request.id}/'
        )

        self.assertEqual(response.status_code, 404)

    def test_context_returns_schedule_block_data_for_scheduler(self):
        self.client.force_authenticate(user=self.scheduler_user)
        inactive_user = get_user_model().objects.create_user(
            username='inactive@example.com',
            email='inactive@example.com',
        )
        inactive_physician = Physician.objects.create(
            user=inactive_user,
            display_name='Inactive Physician',
            active=False,
        )

        response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/context/')

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['schedule_block']['id'], self.block.id)
        self.assertTrue(payload['is_scheduler_or_admin'])
        self.assertEqual(payload['selected_physician_id'], self.physician.id)
        returned_ids = {item['id'] for item in payload['physicians']}
        self.assertIn(self.physician.id, returned_ids)
        self.assertNotIn(inactive_physician.id, returned_ids)

    def test_request_context_and_writes_are_scoped_to_schedule_block_domain(self):
        physician_domain = Domain.objects.create(name='Physician Request Domain', active=True)
        app_domain = Domain.objects.create(name='APP Request Domain', active=True)
        self.block.domain = app_domain
        self.block.save(update_fields=['domain', 'updated_at'])
        DomainMembership.objects.create(
            domain=app_domain,
            user=self.scheduler_user,
            role=DomainMembership.Role.SCHEDULER,
            role_template=self.scheduler_role,
            clinically_active=False,
        )

        self.shift_template.domain = physician_domain
        self.shift_template.save(update_fields=['domain'])
        app_template = ShiftTemplate.objects.create(
            domain=app_domain,
            facility=self.facility,
            start_time=time(9, 0),
            end_time=time(17, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )

        DomainMembership.objects.create(
            domain=app_domain,
            user=self.physician_user,
            role=DomainMembership.Role.VIEW_ONLY,
        )
        app_user = get_user_model().objects.create_user(
            username='app.request.user@example.com',
            email='app.request.user@example.com',
            first_name='Alex',
            last_name='APP',
        )
        app_physician = Physician.objects.create(user=app_user, display_name='Alex APP')
        DomainMembership.objects.create(
            domain=app_domain,
            user=app_user,
            role=DomainMembership.Role.APP,
        )
        DomainMembership.objects.create(
            domain=physician_domain,
            user=app_user,
            role=DomainMembership.Role.VIEW_ONLY,
        )
        app_contract = Contract.objects.create(
            domain=app_domain,
            name='APP Request Contract',
            active=True,
            request_settings={'allow_shift_on': True},
        )
        app_contract.facilities.add(self.facility)
        ContractUserAssignment.objects.create(
            contract=app_contract,
            domain=app_domain,
            physician=app_physician,
        )

        self.client.force_authenticate(user=self.scheduler_user)
        context_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/context/')

        self.assertEqual(context_response.status_code, 200)
        self.assertEqual(
            {item['id'] for item in context_response.json()['physicians']},
            {app_physician.id},
        )
        self.assertEqual(
            {item['id'] for item in context_response.json()['shift_templates']},
            {app_template.id},
        )

        foreign_user_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )
        foreign_shift_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': app_physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'SHIFT_ON',
                'weight': 'HIGH',
                'shift_template_ids': [self.shift_template.id],
            },
            format='json',
        )
        app_shift_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': app_physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'SHIFT_ON',
                'weight': 'HIGH',
                'shift_template_ids': [app_template.id],
            },
            format='json',
        )

        self.assertEqual(foreign_user_response.status_code, 400)
        self.assertEqual(foreign_shift_response.status_code, 400)
        self.assertEqual(app_shift_response.status_code, 200)

    def test_shift_template_lists_follow_calendar_facility_and_start_time_order(self):
        self.facility.sort_order = 2
        self.facility.save(update_fields=['sort_order'])
        first_facility = Facility.objects.create(
            name='Zulu Hospital', short_name='Zulu', sort_order=1,
        )
        last_facility = Facility.objects.create(
            name='Alpha Hospital', short_name='Alpha', sort_order=3,
        )
        first_late = ShiftTemplate.objects.create(
            facility=first_facility,
            start_time=time(15, 0),
            end_time=time(23, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            active=True,
        )
        first_early = ShiftTemplate.objects.create(
            facility=first_facility,
            start_time=time(6, 0),
            end_time=time(14, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            active=True,
        )
        last = ShiftTemplate.objects.create(
            facility=last_facility,
            start_time=time(5, 0),
            end_time=time(13, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            active=True,
        )
        expected_ids = [
            first_early.id,
            first_late.id,
            self.shift_template.id,
            last.id,
        ]
        self.client.force_authenticate(user=self.scheduler_user)

        list_response = self.client.get('/api/shift-templates/')
        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/'
        )

        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(
            [item['id'] for item in list_response.json()],
            expected_ids,
        )
        self.assertEqual(
            [item['id'] for item in context_response.json()['shift_templates']],
            expected_ids,
        )
        self.assertEqual(
            [item['facility_sort_order'] for item in list_response.json()],
            [1, 1, 2, 3],
        )

    def test_domain_request_permission_grants_scheduler_context_access(self):
        permission_user = get_user_model().objects.create_user(
            username='request-manager@example.com',
            email='request-manager@example.com',
        )
        request_role = RoleTemplate.objects.create(
            region=self.block.domain.region,
            name='Request Administrator',
            permissions=['administer_requests'],
        )
        DomainMembership.objects.create(
            domain=self.block.domain,
            user=permission_user,
            role=DomainMembership.Role.SCHEDULER,
            role_template=request_role,
            clinically_active=False,
        )
        self.client.force_authenticate(user=permission_user)

        response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/context/')

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload['is_scheduler_or_admin'])
        self.assertEqual(payload['selected_physician_id'], self.physician.id)

    def test_context_requires_domain_request_permission(self):
        user_without_physician = get_user_model().objects.create_user(
            username='observer@example.com',
            email='observer@example.com',
            password='password123',
        )
        self.client.force_authenticate(user=user_without_physician)

        response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/context/')

        self.assertEqual(response.status_code, 403)

    def test_regular_user_sees_latest_published_and_all_unexpired_upcoming_request_blocks(self):
        older_published = ScheduleBlock.objects.create(
            start_date=date(2026, 4, 1),
            end_date=date(2026, 4, 30),
            request_open_datetime=timezone.now() - timedelta(days=120),
            request_close_datetime=timezone.now() - timedelta(days=110),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now() - timedelta(days=90),
        )
        latest_published = ScheduleBlock.objects.create(
            start_date=date(2026, 8, 1),
            end_date=date(2026, 8, 31),
            request_open_datetime=timezone.now() - timedelta(days=60),
            request_close_datetime=timezone.now() - timedelta(days=50),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now() - timedelta(days=2),
        )
        upcoming = ScheduleBlock.objects.create(
            start_date=timezone.localdate() + timedelta(days=30),
            end_date=timezone.localdate() + timedelta(days=60),
            request_open_datetime=timezone.now() + timedelta(days=1),
            request_close_datetime=timezone.now() + timedelta(days=10),
            build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
        )
        second_upcoming = ScheduleBlock.objects.create(
            start_date=timezone.localdate() + timedelta(days=90),
            end_date=timezone.localdate() + timedelta(days=120),
            request_open_datetime=timezone.now() - timedelta(days=1),
            request_close_datetime=timezone.now() + timedelta(days=20),
            build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
        )
        expired_upcoming = ScheduleBlock.objects.create(
            start_date=timezone.localdate() + timedelta(days=150),
            end_date=timezone.localdate() + timedelta(days=180),
            request_open_datetime=timezone.now() - timedelta(days=20),
            request_close_datetime=timezone.now() - timedelta(days=1),
            build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
        )
        ScheduleRequest.objects.create(
            schedule_block=latest_published,
            physician=self.physician,
            date=date(2026, 8, 10),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.HIGH,
            created_by=self.physician_user,
        )
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.get('/api/schedule-blocks/')

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        returned_ids = {item['id'] for item in payload}
        self.assertEqual(
            returned_ids,
            {latest_published.id, upcoming.id, second_upcoming.id},
        )
        self.assertNotIn(older_published.id, returned_ids)
        self.assertNotIn(expired_upcoming.id, returned_ids)
        published_payload = next(item for item in payload if item['id'] == latest_published.id)
        self.assertEqual(len(published_payload['my_requests']), 1)
        self.assertEqual(published_payload['my_requests'][0]['request_type'], 'DAY_OFF')

    def test_regular_user_cannot_write_outside_request_window_but_scheduler_can(self):
        self.block.request_open_datetime = timezone.now() - timedelta(days=3)
        self.block.request_close_datetime = timezone.now() - timedelta(days=2)
        self.block.save(update_fields=['request_open_datetime', 'request_close_datetime'])
        payload = {
            'physician_id': self.physician.id,
            'date': '2026-07-01',
            'request_scope': 'USER',
            'request_type': 'DAY_OFF',
            'weight': 'HIGH',
            'shift_template_ids': [],
        }
        self.client.force_authenticate(user=self.physician_user)
        physician_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data=payload,
            format='json',
        )
        self.client.force_authenticate(user=self.scheduler_user)
        scheduler_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data=payload,
            format='json',
        )

        self.assertEqual(physician_response.status_code, 403)
        self.assertEqual(scheduler_response.status_code, 200)

    def test_normal_user_request_options_and_templates_follow_contract(self):
        other_facility = Facility.objects.create(name='Other Hospital', short_name='Other')
        other_template = ShiftTemplate.objects.create(
            facility=other_facility,
            start_time=time(8, 0),
            end_time=time(16, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self._assign_contract(
            {
                'allow_day_off': False,
                'allow_shift_off': True,
                'allow_day_on': False,
                'allow_shift_on': True,
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.physician_user)

        context_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/context/')

        self.assertEqual(context_response.status_code, 200)
        payload = context_response.json()
        self.assertEqual(payload['request_policy']['allowed_request_types'], ['SHIFT_OFF', 'SHIFT_ON'])
        returned_template_ids = {item['id'] for item in payload['shift_templates']}
        self.assertIn(self.shift_template.id, returned_template_ids)
        self.assertNotIn(other_template.id, returned_template_ids)

        disallowed_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(disallowed_response.status_code, 400)
        self.assertIn('request_type', disallowed_response.json())

    def test_scheduler_bulk_templates_include_domain_facilities_outside_selected_user_contract(self):
        other_facility = Facility.objects.create(
            name='Sawmill', short_name='SM',
        )
        sawmill_template = ShiftTemplate.objects.create(
            domain=self.block.domain,
            facility=other_facility,
            start_time=time(6, 0),
            end_time=time(18, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self._assign_contract(
            {
                'allow_shift_off': True,
                'low_request_unlimited': True,
            },
            facilities=[self.facility],
        )
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/'
            f'?physician_id={self.physician.id}'
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertNotIn(
            sawmill_template.id,
            {item['id'] for item in payload['shift_templates']},
        )
        self.assertIn(
            sawmill_template.id,
            {item['id'] for item in payload['bulk_shift_templates']},
        )

    def test_scheduler_has_all_request_types_even_when_contract_restricts_user(self):
        self._assign_contract(
            {
                'allow_day_off': False,
                'allow_shift_off': False,
                'allow_day_on': False,
                'allow_shift_on': False,
            }
        )
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            set(response.json()['request_policy']['allowed_request_types']),
            {'DAY_OFF', 'SHIFT_OFF', 'DAY_ON', 'SHIFT_ON'},
        )

    def test_normal_user_without_unambiguous_contract_cannot_create_request(self):
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('request_type', response.json())

    def test_user_request_limit_is_enforced_and_returned_in_counters(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'allow_shift_off': True,
                'allow_day_on': True,
                'allow_shift_on': True,
                'high_request_limit': '1',
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.physician_user)
        payload = {
            'physician_id': self.physician.id,
            'request_scope': 'USER',
            'request_type': 'DAY_OFF',
            'weight': 'HIGH',
            'shift_template_ids': [],
        }

        first_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={**payload, 'date': '2026-07-01'},
            format='json',
        )
        second_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={**payload, 'date': '2026-07-02'},
            format='json',
        )
        context_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/context/')

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 400)
        self.assertIn('request_limit', second_response.json())
        high_counter = context_response.json()['request_counters']['HIGH']
        self.assertEqual(high_counter, {'used': 1, 'limit': 1, 'unlimited': False})

    def test_weekend_counter_uses_shift_template_weekend_designation(self):
        self.shift_template.active_days_of_week = ['Friday', 'Monday']
        self.shift_template.weekend_days = ['Friday', 'Monday']
        self.shift_template.save(update_fields=['active_days_of_week', 'weekend_days'])
        self._assign_contract(
            {
                'allow_day_off': True,
                'allow_shift_off': True,
                'allow_day_on': True,
                'allow_shift_on': True,
                'weekend_request_limit': '2',
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.physician_user)

        save_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-03',
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [],
            },
            format='json',
        )
        monday_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-06',
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [],
            },
            format='json',
        )
        context_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/context/')

        self.assertEqual(save_response.status_code, 200)
        self.assertEqual(monday_response.status_code, 200)
        self.assertEqual(context_response.json()['request_counters']['WEEKEND']['used'], 2)

    def test_user_counters_increment_and_none_decrements_selected_scope_only(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'allow_shift_off': True,
                'allow_day_on': True,
                'allow_shift_on': True,
                'high_request_limit': '5',
                'medium_request_limit': '5',
                'low_request_limit': '5',
                'low_request_unlimited': False,
            }
        )
        self.client.force_authenticate(user=self.scheduler_user)
        request_url = f'/api/schedule-blocks/{self.block.id}/requests/upsert/'
        base_payload = {
            'physician_id': self.physician.id,
            'request_scope': 'USER',
            'request_type': 'DAY_OFF',
            'shift_template_ids': [],
        }

        for request_date, weight in [
            ('2026-07-01', 'HIGH'),
            ('2026-07-02', 'MEDIUM'),
            ('2026-07-03', 'LOW'),
        ]:
            response = self.client.post(
                request_url,
                data={**base_payload, 'date': request_date, 'weight': weight},
                format='json',
            )
            self.assertEqual(response.status_code, 200)

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )
        counters = context_response.json()['request_counters']
        self.assertEqual(counters['HIGH']['used'], 1)
        self.assertEqual(counters['MEDIUM']['used'], 1)
        self.assertEqual(counters['LOW']['used'], 1)

        delete_response = self.client.post(
            request_url,
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'NONE',
            },
            format='json',
        )
        self.assertEqual(delete_response.status_code, 200)

        refreshed_context = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )
        refreshed_counters = refreshed_context.json()['request_counters']
        self.assertEqual(refreshed_counters['HIGH']['used'], 0)
        self.assertEqual(refreshed_counters['MEDIUM']['used'], 1)
        self.assertEqual(refreshed_counters['LOW']['used'], 1)

    def test_admin_request_does_not_create_user_request_or_consume_counter(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'high_request_limit': '5',
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.scheduler_user)
        request_url = f'/api/schedule-blocks/{self.block.id}/requests/upsert/'

        admin_response = self.client.post(
            request_url,
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'ADMIN',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(admin_response.status_code, 200)
        self.assertEqual(
            ScheduleRequest.objects.filter(
                schedule_block=self.block,
                physician=self.physician,
                request_scope='ADMIN',
            ).count(),
            1,
        )
        self.assertFalse(
            ScheduleRequest.objects.filter(
                schedule_block=self.block,
                physician=self.physician,
                request_scope='USER',
            ).exists()
        )

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )
        self.assertEqual(context_response.json()['request_counters']['HIGH']['used'], 0)

        user_response = self.client.post(
            request_url,
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'USER',
                'request_type': 'DAY_ON',
                'weight': 'MEDIUM',
                'shift_template_ids': [],
            },
            format='json',
        )
        self.assertEqual(user_response.status_code, 200)
        self.assertEqual(
            ScheduleRequest.objects.filter(
                schedule_block=self.block,
                physician=self.physician,
                date=date(2026, 7, 1),
            ).count(),
            2,
        )

    def test_multiple_weekend_shift_off_templates_count_as_one_weekend_request(self):
        self.shift_template.active_days_of_week = ['Friday']
        self.shift_template.weekend_days = ['Friday']
        self.shift_template.save(update_fields=['active_days_of_week', 'weekend_days'])
        second_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(16, 0),
            end_time=time(23, 0),
            active_days_of_week=['Friday'],
            weekend_days=['Friday'],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self._assign_contract(
            {
                'allow_shift_off': True,
                'weekend_request_limit': '5',
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-03',
                'request_scope': 'USER',
                'request_type': 'SHIFT_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [self.shift_template.id, second_template.id],
            },
            format='json',
        )
        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(context_response.json()['request_counters']['WEEKEND']['used'], 1)

    def test_shift_off_allows_extra_templates_when_one_occurs_on_request_date(self):
        friday_only_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(12, 0),
            end_time=time(22, 0),
            active_days_of_week=['Friday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-02',  # Thursday
                'request_scope': 'USER',
                'request_type': 'SHIFT_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [self.shift_template.id, friday_only_template.id],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        saved_request = ScheduleRequest.objects.get(schedule_block=self.block)
        self.assertEqual(
            set(saved_request.shift_templates.values_list('id', flat=True)),
            {self.shift_template.id, friday_only_template.id},
        )

    def test_shift_off_rejects_selection_when_no_template_occurs_on_request_date(self):
        friday_only_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(12, 0),
            end_time=time(22, 0),
            active_days_of_week=['Friday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-02',  # Thursday
                'request_scope': 'USER',
                'request_type': 'SHIFT_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [friday_only_template.id],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('shift_template_ids', response.json())
        self.assertEqual(ScheduleRequest.objects.count(), 0)

    def test_bulk_shift_off_preserves_all_templates_when_each_date_has_a_match(self):
        friday_only_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(12, 0),
            end_time=time(22, 0),
            active_days_of_week=['Friday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={
                'physician_ids': [self.physician.id],
                'dates': ['2026-07-02', '2026-07-03'],
                'request_scope': 'USER',
                'request_type': 'SHIFT_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [self.shift_template.id, friday_only_template.id],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['saved_count'], 2)
        for saved_request in ScheduleRequest.objects.filter(schedule_block=self.block):
            self.assertEqual(
                set(saved_request.shift_templates.values_list('id', flat=True)),
                {self.shift_template.id, friday_only_template.id},
            )

    def test_normal_user_request_list_hides_admin_request(self):
        ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 1),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.HIGH,
            created_by=self.physician_user,
        )
        ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 1),
            request_scope=ScheduleRequest.RequestScope.ADMIN,
            request_type=ScheduleRequest.RequestType.DAY_ON,
            weight=ScheduleRequest.Weight.FIXED,
            created_by=self.scheduler_user,
        )
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.get(f'/api/schedule-blocks/{self.block.id}/requests/')

        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()), 1)
        self.assertEqual(response.json()[0]['request_scope'], 'USER')

    def test_scheduler_bulk_request_creates_one_request_per_physician_and_date(self):
        second_user = get_user_model().objects.create_user(
            username='second.physician@example.com',
            email='second.physician@example.com',
            password='password123',
        )
        second_physician = Physician.objects.create(user=second_user, display_name='Second Physician')
        DomainMembership.objects.create(
            domain=self.block.domain,
            user=second_user,
            role=DomainMembership.Role.STAFF_PHYSICIAN,
            role_template=self.clinical_role,
            clinically_active=True,
        )
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={
                'physician_ids': [self.physician.id, second_physician.id],
                'dates': ['2026-07-01', '2026-07-02'],
                'request_type': 'DAY_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['saved_count'], 4)
        self.assertEqual(ScheduleRequest.objects.filter(schedule_block=self.block).count(), 4)

    def test_scheduler_bulk_shift_off_skips_ineligible_user_and_saves_eligible_user(self):
        sawmill = Facility.objects.create(name='Sawmill Hospital', short_name='Sawmill')
        sawmill_shift = ShiftTemplate.objects.create(
            facility=sawmill,
            domain=self.block.domain,
            start_time=time(6, 0),
            end_time=time(18, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self._assign_contract(
            {'allow_shift_off': True, 'low_request_unlimited': True},
            facilities=[self.facility],
        )
        second_user = get_user_model().objects.create_user(
            username='sawmill.physician@example.com',
            email='sawmill.physician@example.com',
            password='password123',
        )
        second_physician = Physician.objects.create(
            user=second_user,
            display_name='Sawmill Physician',
        )
        DomainMembership.objects.create(
            domain=self.block.domain,
            user=second_user,
            role=DomainMembership.Role.STAFF_PHYSICIAN,
            role_template=self.clinical_role,
            clinically_active=True,
        )
        second_contract = Contract.objects.create(
            domain=self.block.domain,
            name='Sawmill Contract',
            active=True,
            request_settings={'allow_shift_off': True, 'low_request_unlimited': True},
        )
        second_contract.facilities.set([sawmill])
        ContractUserAssignment.objects.create(
            contract=second_contract,
            domain=self.block.domain,
            physician=second_physician,
        )
        self.client.force_authenticate(user=self.scheduler_user)
        url = f'/api/schedule-blocks/{self.block.id}/requests/bulk/'
        payload = {
            'physician_ids': [self.physician.id, second_physician.id],
            'dates': ['2026-07-01'],
            'request_scope': 'ADMIN',
            'request_type': 'SHIFT_OFF',
            'weight': 'HIGH',
            'shift_template_ids': [sawmill_shift.id],
        }

        preview_response = self.client.post(
            url,
            data={**payload, 'preview_only': True},
            format='json',
        )

        self.assertEqual(preview_response.status_code, 200)
        preview = preview_response.json()
        self.assertTrue(preview['can_save'])
        self.assertEqual(preview['recipient_count'], 1)
        self.assertEqual(preview['request_count'], 1)
        self.assertEqual(preview['skipped_requests'][0]['physician_id'], self.physician.id)

        save_response = self.client.post(url, data=payload, format='json')

        self.assertEqual(save_response.status_code, 200)
        self.assertEqual(save_response.json()['saved_count'], 1)
        self.assertEqual(len(save_response.json()['skipped_requests']), 1)
        saved_request = ScheduleRequest.objects.get(schedule_block=self.block)
        self.assertEqual(saved_request.physician_id, second_physician.id)
        self.assertEqual(
            list(saved_request.shift_templates.values_list('id', flat=True)),
            [sawmill_shift.id],
        )

    def test_regular_user_can_save_multiple_own_request_dates_atomically(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'medium_request_limit': '5',
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={
                'physician_ids': [self.physician.id],
                'dates': ['2026-07-01', '2026-07-02'],
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['saved_count'], 2)
        self.assertEqual(
            list(
                ScheduleRequest.objects.filter(schedule_block=self.block)
                .order_by('date')
                .values_list('date', flat=True)
            ),
            [date(2026, 7, 1), date(2026, 7, 2)],
        )

    def test_regular_user_multi_date_save_cannot_target_another_user(self):
        self._assign_contract({'allow_day_off': True, 'low_request_unlimited': True})
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={
                'physician_ids': [self.physician.id + 1000],
                'dates': ['2026-07-01', '2026-07-02'],
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'LOW',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 403)
        self.assertEqual(ScheduleRequest.objects.count(), 0)

    def test_regular_user_multi_date_limit_failure_saves_nothing(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'high_request_limit': '1',
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={
                'physician_ids': [self.physician.id],
                'dates': ['2026-07-01', '2026-07-02'],
                'request_scope': 'USER',
                'request_type': 'DAY_OFF',
                'weight': 'HIGH',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('request_limit', response.json())
        self.assertEqual(ScheduleRequest.objects.count(), 0)

    def test_bulk_request_rejects_any_date_outside_schedule_block(self):
        self.client.force_authenticate(user=self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={
                'physician_ids': [self.physician.id],
                'dates': ['2026-07-01', '2026-08-01'],
                'request_type': 'DAY_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(ScheduleRequest.objects.count(), 0)

    def test_bulk_request_scope_creates_only_the_selected_scope_without_duplicates(self):
        self._assign_contract(
            {
                'allow_day_off': True,
                'medium_request_limit': '5',
                'low_request_unlimited': True,
            }
        )
        self.client.force_authenticate(user=self.scheduler_user)
        bulk_url = f'/api/schedule-blocks/{self.block.id}/requests/bulk/'
        common_payload = {
            'physician_ids': [self.physician.id],
            'dates': ['2026-07-01', '2026-07-02'],
            'request_type': 'DAY_OFF',
            'shift_template_ids': [],
        }

        user_response = self.client.post(
            bulk_url,
            data={
                **common_payload,
                'request_scope': 'USER',
                'weight': 'MEDIUM',
            },
            format='json',
        )
        admin_response = self.client.post(
            bulk_url,
            data={
                **common_payload,
                'request_scope': 'ADMIN',
                'weight': 'FIXED',
            },
            format='json',
        )
        repeated_admin_response = self.client.post(
            bulk_url,
            data={
                **common_payload,
                'request_scope': 'ADMIN',
                'weight': 'FIXED',
            },
            format='json',
        )
        confirmed_admin_response = self.client.post(
            bulk_url,
            data={
                **common_payload,
                'request_scope': 'ADMIN',
                'weight': 'FIXED',
                'acknowledge_duplicates': True,
            },
            format='json',
        )

        self.assertEqual(user_response.status_code, 200)
        self.assertEqual(admin_response.status_code, 200)
        self.assertEqual(repeated_admin_response.status_code, 409)
        self.assertTrue(repeated_admin_response.json()['requires_duplicate_confirmation'])
        self.assertEqual(confirmed_admin_response.status_code, 200)
        self.assertEqual(
            ScheduleRequest.objects.filter(
                schedule_block=self.block,
                physician=self.physician,
                request_scope='USER',
            ).count(),
            2,
        )
        self.assertEqual(
            ScheduleRequest.objects.filter(
                schedule_block=self.block,
                physician=self.physician,
                request_scope='ADMIN',
            ).count(),
            2,
        )
        self.assertEqual(
            ScheduleRequest.objects.filter(
                schedule_block=self.block,
                physician=self.physician,
            ).count(),
            4,
        )

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/?physician_id={self.physician.id}'
        )
        self.assertEqual(context_response.json()['request_counters']['MEDIUM']['used'], 2)

    def test_clear_requests_removes_only_requested_scope(self):
        user_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 1),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.HIGH,
            created_by=self.scheduler_user,
        )
        admin_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 1),
            request_scope=ScheduleRequest.RequestScope.ADMIN,
            request_type=ScheduleRequest.RequestType.DAY_ON,
            weight=ScheduleRequest.Weight.FIXED,
            created_by=self.scheduler_user,
        )
        self.client.force_authenticate(user=self.scheduler_user)
        clear_url = f'/api/schedule-blocks/{self.block.id}/requests/clear/'

        user_clear_response = self.client.post(
            clear_url,
            data={'request_scope': 'USER'},
            format='json',
        )

        self.assertEqual(user_clear_response.status_code, 200)
        self.assertFalse(ScheduleRequest.objects.filter(id=user_request.id).exists())
        self.assertTrue(ScheduleRequest.objects.filter(id=admin_request.id).exists())

        admin_clear_response = self.client.post(
            clear_url,
            data={'request_scope': 'ADMIN'},
            format='json',
        )

        self.assertEqual(admin_clear_response.status_code, 200)
        self.assertFalse(ScheduleRequest.objects.filter(id=admin_request.id).exists())

    def test_normal_user_cannot_clear_schedule_block_requests(self):
        self.client.force_authenticate(user=self.physician_user)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/clear/',
            data={'request_scope': 'USER'},
            format='json',
        )

        self.assertEqual(response.status_code, 403)

    def test_scheduler_can_create_and_reuse_domain_request_group(self):
        self.client.force_authenticate(user=self.scheduler_user)
        create_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/request-groups/',
            data={'name': ' Medical Directors ', 'physician_ids': [self.physician.id]},
            format='json',
        )

        self.assertEqual(create_response.status_code, 201)
        group_payload = create_response.json()
        self.assertEqual(group_payload['name'], 'Medical Directors')
        self.assertEqual(group_payload['member_count'], 1)
        self.assertFalse(group_payload['needs_attention'])

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/requests/context/'
        )
        self.assertEqual(context_response.status_code, 200)
        self.assertEqual(context_response.json()['request_groups'][0]['id'], group_payload['id'])

    def test_request_group_edit_clears_transient_attention_and_rejects_stale_revision(self):
        self.client.force_authenticate(user=self.scheduler_user)
        create_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/request-groups/',
            data={'name': 'Medical Directors', 'physician_ids': [self.physician.id]},
            format='json',
        )
        group_payload = create_response.json()
        detail_url = (
            f'/api/schedule-blocks/{self.block.id}/request-groups/{group_payload["id"]}/'
        )

        update_response = self.client.patch(
            detail_url,
            data={
                'name': 'Group Admin',
                'physician_ids': [self.physician.id],
                'revision': group_payload['revision'],
            },
            format='json',
        )
        self.assertEqual(update_response.status_code, 200)
        updated_payload = update_response.json()
        self.assertEqual(updated_payload['name'], 'Group Admin')
        self.assertFalse(updated_payload['needs_attention'])
        self.assertEqual(updated_payload['revision'], group_payload['revision'] + 1)

        stale_response = self.client.patch(
            detail_url,
            data={
                'name': 'Stale Change',
                'physician_ids': [self.physician.id],
                'revision': group_payload['revision'],
            },
            format='json',
        )
        self.assertEqual(stale_response.status_code, 409)

    def test_group_bulk_preview_deduplicates_individual_recipient_and_saves_audit(self):
        self.client.force_authenticate(user=self.scheduler_user)
        group_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/request-groups/',
            data={'name': 'Group Admin', 'physician_ids': [self.physician.id]},
            format='json',
        )
        group = group_response.json()
        payload = {
            'physician_ids': [self.physician.id],
            'group_ids': [group['id']],
            'dates': ['2026-07-01', '2026-07-02'],
            'request_scope': 'ADMIN',
            'request_type': 'DAY_OFF',
            'weight': 'MEDIUM',
            'shift_template_ids': [],
        }

        preview_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={**payload, 'preview_only': True},
            format='json',
        )
        self.assertEqual(preview_response.status_code, 200)
        preview = preview_response.json()
        self.assertEqual(preview['recipient_count'], 1)
        self.assertEqual(preview['request_count'], 2)

        save_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/bulk/',
            data={
                **payload,
                'group_revisions': preview['group_revisions'],
                'acknowledge_duplicates': True,
            },
            format='json',
        )
        self.assertEqual(save_response.status_code, 200)
        self.assertEqual(ScheduleRequest.objects.filter(schedule_block=self.block).count(), 2)
        operation = ScheduleRequestBulkOperation.objects.get(id=save_response.json()['audit_operation_id'])
        self.assertEqual(operation.items.count(), 2)
        self.assertEqual(operation.group_snapshot[0]['name'], 'Group Admin')

    def test_same_scope_duplicate_requires_confirmation_but_other_scope_is_additive(self):
        self._assign_contract({'allow_day_off': True, 'medium_request_limit': '5'})
        ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physician,
            date=date(2026, 7, 1),
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.MEDIUM,
            created_by=self.scheduler_user,
        )
        self.client.force_authenticate(user=self.scheduler_user)
        url = f'/api/schedule-blocks/{self.block.id}/requests/bulk/'
        base = {
            'physician_ids': [self.physician.id],
            'dates': ['2026-07-01'],
            'request_type': 'DAY_ON',
            'weight': 'MEDIUM',
            'shift_template_ids': [],
        }

        user_response = self.client.post(
            url, data={**base, 'request_scope': 'USER'}, format='json',
        )
        self.assertEqual(user_response.status_code, 409)
        self.assertTrue(user_response.json()['requires_duplicate_confirmation'])

        admin_response = self.client.post(
            url, data={**base, 'request_scope': 'ADMIN'}, format='json',
        )
        self.assertEqual(admin_response.status_code, 200)
        self.assertEqual(
            ScheduleRequest.objects.filter(
                schedule_block=self.block,
                physician=self.physician,
                date=date(2026, 7, 1),
            ).count(),
            2,
        )

    def test_domain_removal_marks_newly_empty_group_for_attention(self):
        self.client.force_authenticate(user=self.scheduler_user)
        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/request-groups/',
            data={'name': 'Medical Directors', 'physician_ids': [self.physician.id]},
            format='json',
        )
        group = ScheduleRequestGroup.objects.get(id=response.json()['id'])
        DomainMembership.objects.get(
            domain=self.block.domain,
            user=self.physician_user,
        ).delete()

        group.refresh_from_db()
        self.assertTrue(group.needs_attention)
        self.assertEqual(group.memberships.count(), 0)
        self.assertEqual(group.revision, response.json()['revision'] + 1)

    def test_request_mutation_marks_existing_build_scores_stale(self):
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.block.domain,
            version_number=1,
            name='Build 1',
            score_is_stale=False,
        )
        run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            score_is_stale=False,
        )
        self.client.force_authenticate(user=self.scheduler_user)
        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/requests/upsert/',
            data={
                'physician_id': self.physician.id,
                'date': '2026-07-01',
                'request_scope': 'ADMIN',
                'request_type': 'DAY_OFF',
                'weight': 'MEDIUM',
                'shift_template_ids': [],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        version.refresh_from_db()
        run.refresh_from_db()
        self.assertTrue(version.score_is_stale)
        self.assertTrue(run.score_is_stale)


class ScheduleBuildWorkspaceApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.scheduler_user = get_user_model().objects.create_user(
            username='build-scheduler@example.com',
            password='password123',
            first_name='Build',
            last_name='Scheduler',
        )
        scheduler_group, _ = Group.objects.get_or_create(name='Scheduler')
        self.scheduler_user.groups.add(scheduler_group)
        self.client.force_authenticate(user=self.scheduler_user)

        self.domain = Domain.objects.create(name='Physician', active=True)
        self.scheduler_role = RoleTemplate.objects.create(
            region=self.domain.region,
            name='Build Workspace Test Scheduler',
            permissions=sorted(SCHEDULER_DEFAULTS),
        )
        self.clinical_role = RoleTemplate.objects.create(
            region=self.domain.region,
            name='Build Workspace Test Clinician',
            permissions=sorted(CLINICAL_DEFAULTS),
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=self.scheduler_user,
            role=DomainMembership.Role.SCHEDULER,
            role_template=self.scheduler_role,
            clinically_active=False,
        )
        self.facility = Facility.objects.create(
            name='Berkeley Hospital',
            short_name='Berkeley',
            timezone='UTC',
        )
        self.day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=2,
            active=True,
        )
        self.overnight_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        self.inactive_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(10, 0),
            end_time=time(18, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=False,
        )
        self.inactive_facility = Facility.objects.create(
            name='Closed Hospital',
            short_name='Closed',
            timezone='UTC',
            active=False,
        )
        self.inactive_facility_template = ShiftTemplate.objects.create(
            facility=self.inactive_facility,
            start_time=time(8, 0),
            end_time=time(17, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.block = ScheduleBlock.objects.create(
            domain=self.domain,
            start_date=date(2026, 7, 6),
            end_date=date(2026, 7, 7),
            request_open_datetime=timezone.make_aware(datetime(2026, 5, 1, 12, 0)),
            request_close_datetime=timezone.make_aware(datetime(2026, 5, 15, 12, 0)),
            build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
        )

    def _create_assignment_physician(self, email, display_name, facilities=None, active=True):
        name_parts = display_name.split()
        user = get_user_model().objects.create_user(
            username=email,
            email=email,
            first_name=name_parts[0],
            last_name=name_parts[-1],
        )
        physician = Physician.objects.create(
            user=user,
            display_name=display_name,
            active=active,
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=user,
            role=DomainMembership.Role.STAFF_PHYSICIAN,
            role_template=self.clinical_role,
            clinically_active=active,
            active=active,
        )
        contract = Contract.objects.create(
            domain=self.domain,
            name=f'{display_name} Contract',
            active=True,
        )
        contract.facilities.set(facilities or [])
        ContractUserAssignment.objects.create(
            contract=contract,
            domain=self.domain,
            physician=physician,
        )
        return physician

    def _optimizer_run_signature(self, optimizer_run):
        return tuple(
            ScheduleShiftAssignment.objects.filter(optimizer_run=optimizer_run)
            .order_by('shift_instance_id', 'physician_id')
            .values_list('shift_instance_id', 'physician_id')
        )

    def _create_build_version(self, start_date=None, end_date=None):
        if start_date is not None:
            self.block.start_date = start_date
        if end_date is not None:
            self.block.end_date = end_date
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        return ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )

    def _create_shift_instance(self, version, template, target_date):
        end_date = target_date + timedelta(days=1) if template.end_time <= template.start_time else target_date
        return ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=template,
            facility=template.facility,
            date=target_date,
            start_datetime=timezone.make_aware(datetime.combine(target_date, template.start_time)),
            end_datetime=timezone.make_aware(datetime.combine(end_date, template.end_time)),
            required_staffing=1,
        )

    def test_block_hours_preserves_monthly_and_weekly_contract_workload_rules(self):
        version = self._create_build_version(date(2027, 2, 1), date(2027, 4, 30))
        physician = self._create_assignment_physician(
            'period-workload@example.com', 'Period Workload', [self.facility],
        )
        assignment = ContractUserAssignment.objects.select_related('contract').get(
            domain=self.domain,
            physician=physician,
        )
        assignment.contract.workload_settings = {'period_rules': [
            {
                'period_type': 'MONTH', 'units': 'HOURS',
                'min_value': '120', 'max_value': '140',
                'min_penalty_weight': '10000', 'max_penalty_weight': '10000',
                'spread_violations': True,
            },
            {
                'period_type': 'WEEK', 'units': 'SHIFTS',
                'min_value': '2', 'max_value': '5',
                'min_penalty_weight': '5000', 'max_penalty_weight': '5000',
            },
            {
                'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                'min_value': '360', 'max_value': '420',
                'min_penalty_weight': '10000', 'max_penalty_weight': '10000',
            },
            {
                'period_type': 'SCHEDULE_BLOCK', 'units': 'SHIFTS',
                'min_value': '36', 'max_value': '45',
                'min_penalty_weight': '5000', 'max_penalty_weight': '5000',
            },
        ]}
        assignment.contract.save(update_fields=['workload_settings', 'updated_at'])
        self.block.user_planning_settings = {
            str(physician.id): {
                'target_hours': '405',
                'minimum_hours': '385',
                'maximum_hours': '425',
                'target_shifts': '42',
                'minimum_shifts': '40',
                'maximum_shifts': '44',
            },
        }
        self.block.save(update_fields=['user_planning_settings', 'updated_at'])

        target = _version_contract_target(
            version,
            physician.id,
            assignment.contract,
            Decimal('0'),
            Decimal('0'),
        )

        rules = {
            (rule['period_type'], rule['units']): rule
            for rule in target['rules']
        }
        self.assertEqual(rules['MONTH', 'HOURS']['min_value'], Decimal('120'))
        self.assertEqual(rules['MONTH', 'HOURS']['max_value'], Decimal('140'))
        self.assertEqual(rules['WEEK', 'SHIFTS']['min_value'], Decimal('2'))
        self.assertEqual(rules['WEEK', 'SHIFTS']['max_value'], Decimal('5'))
        self.assertEqual(rules['SCHEDULE_BLOCK', 'HOURS']['min_value'], Decimal('385'))
        self.assertEqual(rules['SCHEDULE_BLOCK', 'HOURS']['max_value'], Decimal('425'))
        self.assertEqual(rules['SCHEDULE_BLOCK', 'SHIFTS']['min_value'], Decimal('40'))
        self.assertEqual(rules['SCHEDULE_BLOCK', 'SHIFTS']['max_value'], Decimal('44'))
        self.assertEqual(target['target'], Decimal('405'))

    def test_block_hours_identifies_manual_assignment_only_contracts(self):
        optimizer_physician = self._create_assignment_physician(
            'optimizer-managed@example.com', 'Optimizer Managed', [self.facility],
        )
        manual_physician = self._create_assignment_physician(
            'manual-only@example.com', 'Manual Only', [self.facility],
        )
        manual_assignment = ContractUserAssignment.objects.select_related(
            'contract',
        ).get(domain=self.domain, physician=manual_physician)
        manual_assignment.contract.manual_assignment_only = True
        manual_assignment.contract.save(
            update_fields=['manual_assignment_only', 'updated_at'],
        )

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/users/',
        )

        self.assertEqual(response.status_code, 200)
        rows = {
            row['physician_id']: row for row in response.json()['users']
        }
        self.assertFalse(
            rows[optimizer_physician.id]['manual_assignment_only'],
        )
        self.assertTrue(
            rows[manual_physician.id]['manual_assignment_only'],
        )

    def test_block_user_planning_values_and_partial_availability_are_enforced(self):
        physician = self._create_assignment_physician(
            'partial-block@example.com', 'Partial Block', [self.facility],
        )
        other_domain = Domain.objects.create(name='APP', active=True)
        DomainMembership.objects.create(
            domain=other_domain,
            user=physician.user,
            role=DomainMembership.Role.VIEW_ONLY,
            clinically_active=False,
            active=True,
        )
        contract = ContractUserAssignment.objects.get(
            domain=self.domain, physician=physician,
        ).contract
        contract.workload_settings = {'period_rules': [
            {
                'period_type': 'MONTH', 'units': 'HOURS',
                'min_value': '120', 'max_value': '140',
                'min_penalty_weight': '9000', 'max_penalty_weight': '10000',
            },
            {
                'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                'min_value': '240', 'max_value': '280',
                'min_penalty_weight': '9000', 'max_penalty_weight': '10000',
            },
        ]}
        contract.save(update_fields=['workload_settings', 'updated_at'])
        users_url = f'/api/schedule-blocks/{self.block.id}/users/'

        initial = self.client.get(users_url)
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial.json()['users'][0]['physician_id'], physician.id)
        self.assertEqual(initial.json()['users'][0]['minimum_hours'], '240')
        self.assertEqual(initial.json()['users'][0]['maximum_hours'], '280')

        saved = self.client.patch(
            users_url,
            data={'users': [{
                'physician_id': physician.id,
                'target_hours': '120',
                'minimum_hours': '110',
                'maximum_hours': '130',
                'target_shifts': '12',
                'minimum_shifts': '11',
                'maximum_shifts': '13',
            }]},
            format='json',
        )
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(saved.json()['users'][0]['minimum_hours'], '110')

        partial_url = (
            f'/api/schedule-blocks/{self.block.id}/users/'
            f'{physician.id}/partial/'
        )
        partial = self.client.patch(
            partial_url,
            data={'unavailable_dates': ['2026-07-06']},
            format='json',
        )
        self.assertEqual(partial.status_code, 200)
        self.assertEqual(partial.json()['unavailable_dates'], ['2026-07-06'])
        self.assertEqual(partial.json()['block_values']['target_hours'], '60')
        self.assertEqual(partial.json()['block_values']['minimum_hours'], '55')
        self.assertEqual(partial.json()['block_values']['maximum_hours'], '65')
        self.assertEqual(partial.json()['block_values']['target_shifts'], '6')
        self.assertEqual(partial.json()['block_values']['minimum_shifts'], '5')
        self.assertEqual(partial.json()['block_values']['maximum_shifts'], '7')

        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        shift_instance = ScheduleShiftInstance.objects.get(
            shift_template=self.day_template,
        )
        assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{shift_instance.id}/assignments/'
        )
        context = self.client.get(assignment_url)
        physician_context = {
            row['id']: row for row in context.json()['eligible_physicians']
        }[physician.id]
        self.assertFalse(physician_context['block_date_eligible'])
        self.assertFalse(physician_context['can_assign'])
        rejected = self.client.post(
            assignment_url, data={'physician_id': physician.id}, format='json',
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn('Temporary Partial Block Contract', rejected.json()['physician_id'])

        removed = self.client.delete(partial_url)
        self.assertEqual(removed.status_code, 200)
        self.assertEqual(removed.json()['block_values']['target_hours'], '120')
        self.assertEqual(removed.json()['block_values']['minimum_hours'], '110')
        self.assertEqual(removed.json()['block_values']['maximum_hours'], '130')

    def test_workload_target_adjustment_preserves_baseline_for_next_block(self):
        physician = self._create_assignment_physician(
            'target-adjustment@example.com', 'Target Adjustment', [self.facility],
        )
        users_url = f'/api/schedule-blocks/{self.block.id}/users/'
        response = self.client.patch(
            users_url,
            data={'users': [{
                'physician_id': physician.id,
                'target_hours': '100',
                'minimum_hours': '90',
                'maximum_hours': '110',
                'min_hours_adjustment': '10',
                'max_hours_adjustment': '10',
                'apply_workload_adjustment': True,
                'workload_adjustment_base_values': {
                    'target_hours': '120',
                    'minimum_hours': '110',
                    'maximum_hours': '130',
                    'min_hours_adjustment': '10',
                    'max_hours_adjustment': '10',
                },
            }]},
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        current = response.json()['users'][0]
        self.assertTrue(current['workload_adjusted'])
        self.assertEqual(current['target_hours'], '100')
        self.assertEqual(
            current['workload_adjustment_base_values']['target_hours'], '120',
        )

        next_block = ScheduleBlock.objects.create(
            domain=self.domain,
            start_date=date(2026, 8, 1),
            end_date=date(2026, 8, 31),
            request_open_datetime=timezone.make_aware(datetime(2026, 6, 1, 12, 0)),
            request_close_datetime=timezone.make_aware(datetime(2026, 6, 15, 12, 0)),
            build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
        )
        carried = self.client.get(
            f'/api/schedule-blocks/{next_block.id}/users/',
        )
        self.assertEqual(carried.status_code, 200)
        row = next(
            item for item in carried.json()['users']
            if item['physician_id'] == physician.id
        )
        self.assertEqual(row['target_hours'], '120')
        self.assertEqual(row['minimum_hours'], '110')
        self.assertEqual(row['maximum_hours'], '130')

    def test_partial_user_carries_full_block_baseline_and_requires_confirmation(self):
        physician = self._create_assignment_physician(
            'partial-carry@example.com', 'Partial Carry', [self.facility],
        )
        users_url = f'/api/schedule-blocks/{self.block.id}/users/'
        saved = self.client.patch(
            users_url,
            data={'users': [{
                'physician_id': physician.id,
                'target_hours': '120',
                'minimum_hours': '110',
                'maximum_hours': '130',
            }]},
            format='json',
        )
        self.assertEqual(saved.status_code, 200)
        partial_url = (
            f'/api/schedule-blocks/{self.block.id}/users/'
            f'{physician.id}/partial/'
        )
        partial = self.client.patch(
            partial_url,
            data={'unavailable_dates': ['2026-07-06']},
            format='json',
        )
        self.assertEqual(partial.status_code, 200)
        self.assertEqual(partial.json()['block_values']['target_hours'], '60')

        next_block = ScheduleBlock.objects.create(
            domain=self.domain,
            start_date=date(2026, 8, 1),
            end_date=date(2026, 8, 31),
            request_open_datetime=timezone.make_aware(datetime(2026, 6, 1, 12, 0)),
            request_close_datetime=timezone.make_aware(datetime(2026, 6, 15, 12, 0)),
            build_status=ScheduleBlock.BuildStatus.PRE_BUILD,
        )
        next_url = f'/api/schedule-blocks/{next_block.id}/users/'
        carried = self.client.get(next_url)
        self.assertEqual(carried.status_code, 200)
        row = next(
            item for item in carried.json()['users']
            if item['physician_id'] == physician.id
        )
        self.assertEqual(row['target_hours'], '120')
        self.assertEqual(row['minimum_hours'], '110')
        self.assertEqual(row['maximum_hours'], '130')
        self.assertTrue(row['carried_from_partial_block'])
        self.assertTrue(row['carry_confirmation_required'])
        self.assertFalse(row['partial_block'])

        rejected = self.client.patch(
            next_url,
            data={'users': [{
                'physician_id': physician.id,
                'target_hours': '120',
                'minimum_hours': '110',
                'maximum_hours': '130',
            }]},
            format='json',
        )
        self.assertEqual(rejected.status_code, 400)

        confirmed = self.client.patch(
            next_url,
            data={'users': [{
                'physician_id': physician.id,
                'target_hours': '120',
                'minimum_hours': '110',
                'maximum_hours': '130',
                'carry_forward_confirmed': True,
            }]},
            format='json',
        )
        self.assertEqual(confirmed.status_code, 200)
        confirmed_row = next(
            item for item in confirmed.json()['users']
            if item['physician_id'] == physician.id
        )
        self.assertFalse(confirmed_row['carry_confirmation_required'])
        self.assertFalse(confirmed_row['partial_block'])
        self.block.refresh_from_db()
        self.assertTrue(
            self.block.user_planning_settings[str(physician.id)][
                'temporary_contract_source'
            ]
        )

    def test_generate_creates_open_dated_instances_and_moves_block_to_build(self):
        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['created_count'], 2)
        self.block.refresh_from_db()
        self.assertEqual(self.block.build_status, ScheduleBlock.BuildStatus.BUILD)

        version = ScheduleVersion.objects.get(schedule_block=self.block)
        self.assertEqual(version.domain, self.domain)
        self.assertEqual(version.status, ScheduleVersion.Status.BUILD)

        instances = ScheduleShiftInstance.objects.filter(schedule_version=version)
        self.assertEqual(instances.count(), 2)
        self.assertFalse(
            instances.filter(shift_template=self.inactive_template).exists()
        )
        self.assertFalse(
            instances.filter(shift_template=self.inactive_facility_template).exists()
        )
        day_instance = instances.get(shift_template=self.day_template)
        self.assertEqual(day_instance.date, date(2026, 7, 6))
        self.assertEqual(day_instance.required_staffing, 2)
        self.assertFalse(day_instance.assignments.exists())
        self.assertEqual(day_instance.status, ScheduleShiftInstance.Status.OPEN)

        overnight_instance = instances.get(shift_template=self.overnight_template)
        self.assertEqual(overnight_instance.start_datetime.date(), date(2026, 7, 6))
        self.assertEqual(overnight_instance.end_datetime.date(), date(2026, 7, 7))
        self.assertGreater(overnight_instance.end_datetime, overnight_instance.start_datetime)

    def test_generate_uses_shift_template_only_inside_availability_window(self):
        self.block.end_date = date(2026, 7, 20)
        self.block.save(update_fields=['end_date', 'updated_at'])
        windowed_template = ShiftTemplate.objects.create(
            domain=self.domain,
            facility=self.facility,
            start_time=time(11, 0),
            end_time=time(20, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            availability_start_date=date(2026, 7, 13),
            availability_end_date=date(2026, 7, 13),
            default_staffing_count=1,
            active=True,
        )

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )

        self.assertEqual(response.status_code, 200, response.json())
        self.assertEqual(
            list(ScheduleShiftInstance.objects.filter(
                shift_template=windowed_template,
            ).values_list('date', flat=True)),
            [date(2026, 7, 13)],
        )

    def test_publish_preserves_original_assignments_after_live_schedule_changes(self):
        version = self._create_build_version()
        instance = self._create_shift_instance(version, self.day_template, date(2026, 7, 6))
        original_physician = self._create_assignment_physician(
            'original-published@example.com', 'Original Published', [self.facility],
        )
        replacement_physician = self._create_assignment_physician(
            'live-replacement@example.com', 'Live Replacement', [self.facility],
        )
        run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )
        assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=original_physician,
            optimizer_run=run,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
        )
        self.block.build_status = ScheduleBlock.BuildStatus.PREVIEW
        self.block.preview_optimizer_run = run
        self.block.save(update_fields=['build_status', 'preview_optimizer_run', 'updated_at'])

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/publish/',
            data={'optimizer_run_id': run.id},
            format='json',
        )
        self.assertEqual(response.status_code, 200)
        version.refresh_from_db()
        self.assertEqual(
            version.original_published_snapshot['assignments'][0]['physician_id'],
            original_physician.id,
        )

        assignment.physician = replacement_physician
        assignment.save(update_fields=['physician', 'updated_at'])
        version.refresh_from_db()
        self.assertEqual(
            version.original_published_snapshot['assignments'][0]['physician_id'],
            original_physician.id,
        )

    def test_original_published_snapshot_can_seed_an_isolated_run(self):
        from .optimizer_v2_runner import _materialize_original_published_snapshot

        version = self._create_build_version()
        instance = self._create_shift_instance(version, self.day_template, date(2026, 7, 6))
        physician = self._create_assignment_physician(
            'snapshot-seed@example.com', 'Snapshot Seed', [self.facility],
        )
        version.original_published_snapshot = {
            'published_at': timezone.now().isoformat(),
            'assignments': [{
                'shift_instance_id': instance.id,
                'physician_id': physician.id,
                'assignment_source': ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
                'is_locked': False,
            }],
            'locked_open_shift_instance_ids': [],
        }
        version.save(update_fields=['original_published_snapshot'])
        run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.ORIGINAL_PUBLISHED_SCHEDULE,
            run_kind='OPTIMIZER_V2',
        )

        _materialize_original_published_snapshot(
            version,
            run,
            created_by=self.scheduler_user,
        )

        seeded = ScheduleShiftAssignment.objects.get(optimizer_run=run)
        self.assertEqual(seeded.shift_instance_id, instance.id)
        self.assertEqual(seeded.physician_id, physician.id)

    def test_generate_uses_only_shift_templates_from_selected_domain(self):
        other_region = Region.objects.create(
            organization=self.domain.region.organization,
            name='Other Region',
        )
        other_domain = Domain.objects.create(
            region=other_region,
            name='Other Physician Domain',
        )
        other_facility = Facility.objects.create(
            region=other_region,
            name='Other Hospital',
            short_name='Other',
            timezone='UTC',
        )
        other_template = ShiftTemplate.objects.create(
            domain=other_domain,
            facility=other_facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            default_staffing_count=1,
            active=True,
        )

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )

        self.assertEqual(response.status_code, 200, response.json())
        version = ScheduleVersion.objects.get(id=response.json()['schedule_version']['id'])
        instances = ScheduleShiftInstance.objects.filter(schedule_version=version)
        self.assertEqual(instances.count(), 2)
        self.assertFalse(instances.filter(shift_template=other_template).exists())

    def test_generate_rejects_a_domain_other_than_the_block_domain(self):
        other_domain = Domain.objects.create(name='Wrong Build Domain', active=True)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': other_domain.id},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('different Domain', response.json()['domain_id'])
        self.assertFalse(ScheduleVersion.objects.filter(schedule_block=self.block).exists())

    def test_generate_is_idempotent_for_existing_build_version(self):
        generate_url = f'/api/schedule-blocks/{self.block.id}/build/generate/'

        first_response = self.client.post(
            generate_url,
            data={'domain_id': self.domain.id},
            format='json',
        )
        with patch.object(
            ScheduleShiftInstance.objects,
            'get_or_create',
            side_effect=AssertionError('unchanged templates should skip the date scan'),
        ):
            second_response = self.client.post(
                generate_url,
                data={'domain_id': self.domain.id},
                format='json',
            )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(second_response.json()['created_count'], 0)
        self.assertEqual(second_response.json()['updated_count'], 0)
        self.assertNotIn('optimizer_summary', second_response.json()['schedule_version'])
        self.assertEqual(ScheduleVersion.objects.filter(schedule_block=self.block).count(), 1)
        self.assertEqual(ScheduleShiftInstance.objects.filter(schedule_block=self.block).count(), 2)

    def test_generate_synchronizes_changed_shift_template(self):
        generate_url = f'/api/schedule-blocks/{self.block.id}/build/generate/'
        generated = self.client.post(
            generate_url, data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(id=generated.json()['schedule_version']['id'])
        version.score_is_stale = False
        version.save(update_fields=['score_is_stale'])

        self.day_template.start_time = time(9, 0)
        self.day_template.end_time = time(18, 0)
        self.day_template.default_staffing_count = 3
        self.day_template.save(
            update_fields=['start_time', 'end_time', 'default_staffing_count'],
        )
        response = self.client.post(
            generate_url, data={'domain_id': self.domain.id}, format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['created_count'], 0)
        self.assertEqual(response.json()['updated_count'], 1)
        day_instance = ScheduleShiftInstance.objects.get(
            schedule_version=version, shift_template=self.day_template,
        )
        version.refresh_from_db()
        self.assertEqual(day_instance.start_datetime.time(), time(9, 0))
        self.assertEqual(day_instance.end_datetime.time(), time(18, 0))
        self.assertEqual(day_instance.required_staffing, 3)
        self.assertTrue(version.score_is_stale)

    def test_context_and_list_endpoints_return_selected_version_and_instances(self):
        generate_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version_id = generate_response.json()['schedule_version']['id']

        context_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/build/')
        versions_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/build/versions/')
        shifts_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version_id}/shifts/'
        )

        self.assertEqual(context_response.status_code, 200)
        self.assertEqual(context_response.json()['selected_version']['id'], version_id)
        self.assertFalse(context_response.json()['shift_generation_required'])
        self.assertEqual(len(context_response.json()['shift_instances']), 2)
        feasibility = context_response.json()['workload_feasibility']
        self.assertEqual(
            feasibility['total_available_scheduled_hours'],
            sum(
                float(_shift_hours(instance)) * instance.required_staffing
                for instance in ScheduleShiftInstance.objects.filter(schedule_version_id=version_id)
            ),
        )
        self.assertEqual(feasibility['status'], 'maximum_infeasible')
        self.assertIn('physicians_without_hour_ranges', feasibility)
        self.assertEqual(versions_response.status_code, 200)
        self.assertEqual(len(versions_response.json()), 1)
        self.assertEqual(shifts_response.status_code, 200)
        self.assertEqual(len(shifts_response.json()), 2)
        self.assertEqual(shifts_response.json()[0]['assigned_count'], 0)

    def test_context_marks_shift_generation_required_when_templates_change(self):
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version_id = generated.json()['schedule_version']['id']

        current_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version_id}',
        )
        self.assertEqual(current_response.status_code, 200)
        self.assertFalse(current_response.json()['shift_generation_required'])

        self.day_template.default_staffing_count = 3
        self.day_template.save(update_fields=['default_staffing_count'])

        changed_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version_id}',
        )
        self.assertEqual(changed_response.status_code, 200)
        self.assertTrue(changed_response.json()['shift_generation_required'])

    def test_request_off_feasibility_lists_dates_with_unavoidable_shortages(self):
        physicians = [
            self._create_assignment_physician(
                f'off-{index}@example.com', f'Off Physician {index}', facilities=[self.facility],
            )
            for index in range(2)
        ]
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version_id = generated.json()['schedule_version']['id']
        for physician in physicians:
            ScheduleRequest.objects.create(
                schedule_block=self.block,
                physician=physician,
                date=self.block.start_date,
                request_scope=ScheduleRequest.RequestScope.USER,
                request_type=ScheduleRequest.RequestType.DAY_OFF,
                weight=ScheduleRequest.Weight.HIGH,
            )

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version_id}',
        )

        self.assertEqual(response.status_code, 200)
        feasibility = response.json()['workload_feasibility']['request_off_feasibility']
        self.assertEqual(feasibility['status'], 'infeasible')
        self.assertEqual(len(feasibility['affected_dates']), 1)
        affected = feasibility['affected_dates'][0]
        self.assertEqual(affected['date'], self.block.start_date.isoformat())
        self.assertEqual(affected['required_staffing'], 2)
        self.assertEqual(affected['maximum_staffable'], 0)
        self.assertEqual(affected['shortage'], 2)
        self.assertEqual(affected['physicians_requested_off'], 2)

    def test_request_off_feasibility_ignores_medium_and_low_requests(self):
        physicians = [
            self._create_assignment_physician(
                f'lower-priority-off-{index}@example.com',
                f'Lower Priority Off Physician {index}',
                facilities=[self.facility],
            )
            for index in range(2)
        ]
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version_id = generated.json()['schedule_version']['id']
        for physician, weight in zip(
            physicians,
            [ScheduleRequest.Weight.MEDIUM, ScheduleRequest.Weight.LOW],
        ):
            ScheduleRequest.objects.create(
                schedule_block=self.block,
                physician=physician,
                date=self.block.start_date,
                request_scope=ScheduleRequest.RequestScope.USER,
                request_type=ScheduleRequest.RequestType.DAY_OFF,
                weight=weight,
            )

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version_id}',
        )

        self.assertEqual(response.status_code, 200)
        feasibility = response.json()['workload_feasibility']['request_off_feasibility']
        self.assertEqual(feasibility['status'], 'feasible')
        self.assertEqual(feasibility['affected_dates'], [])
        self.assertIn('Fixed and High', feasibility['scope_note'])

    def test_weekend_feasibility_uses_designated_days_and_configured_weights(self):
        physician = self._create_assignment_physician(
            'weekend-volume@example.com', 'Weekend Volume', facilities=[self.facility],
        )
        contract = ContractUserAssignment.objects.get(physician=physician).contract
        self.day_template.weekend_days = ['Monday']
        self.day_template.save(update_fields=['weekend_days'])
        version = self._create_build_version()
        self._create_shift_instance(version, self.day_template, self.block.start_date)
        self._create_shift_instance(version, self.overnight_template, self.block.start_date)
        contract.weekend_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'min_volume': 2,
                'min_penalty_weight': 0,
            }],
        }
        contract.save(update_fields=['weekend_settings'])
        url = f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}'
        unweighted = self.client.get(url).json()['workload_feasibility']['weekend_feasibility']
        self.assertEqual(unweighted['weekend_shift_slots'], 1)
        self.assertEqual(unweighted['status'], 'no_conflict_found')
        self.assertEqual(unweighted['checked_rule_count'], 0)

        contract.weekend_settings['period_rules'][0]['min_penalty_weight'] = 100
        contract.save(update_fields=['weekend_settings'])
        weighted = self.client.get(url).json()['workload_feasibility']['weekend_feasibility']
        self.assertEqual(weighted['status'], 'conflict_proven')
        self.assertTrue(any(row['rule'] == 'Weekend minimum' for row in weighted['conflicts']))

    def test_weekend_feasibility_counts_manual_only_shift_on_as_fixed(self):
        regular = self._create_assignment_physician(
            'weekend-regular@example.com', 'Weekend Regular', facilities=[self.facility],
        )
        contract = ContractUserAssignment.objects.get(physician=regular).contract
        contract.weekend_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'min_volume': 1,
                'min_penalty_weight': 100,
            }],
        }
        contract.save(update_fields=['weekend_settings'])
        manual = self._create_assignment_physician(
            'weekend-manual@example.com', 'Weekend Manual', facilities=[self.facility],
        )
        manual_contract = ContractUserAssignment.objects.get(physician=manual).contract
        manual_contract.manual_assignment_only = True
        manual_contract.save(update_fields=['manual_assignment_only'])
        self.day_template.weekend_days = ['Monday']
        self.day_template.save(update_fields=['weekend_days'])
        version = self._create_build_version()
        self._create_shift_instance(version, self.day_template, self.block.start_date)
        request = ScheduleRequest.objects.create(
            schedule_block=self.block, physician=manual, date=self.block.start_date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            weight=ScheduleRequest.Weight.FIXED,
        )
        request.shift_templates.add(self.day_template)

        report = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        ).json()['workload_feasibility']['weekend_feasibility']
        self.assertEqual(report['fixed_weekend_shifts'], 1)
        self.assertEqual(report['status'], 'conflict_proven')
        self.assertTrue(any(row['rule'] == 'Combined weekend minimums' for row in report['conflicts']))

    def test_weekend_feasibility_pairs_minimum_with_required_maximum_increase(self):
        physicians = [
            self._create_assignment_physician(
                f'weekend-range-{index}@example.com',
                f'Weekend Range {index}',
                facilities=[self.facility],
            )
            for index in range(4)
        ]
        for physician in physicians:
            contract = ContractUserAssignment.objects.get(
                physician=physician,
            ).contract
            contract.weekend_settings = {
                'period_rules': [{
                    'period_type': 'MONTH',
                    'min_volume': 2,
                    'max_volume': 3,
                    'min_penalty_weight': 5000,
                    'max_penalty_weight': 5000,
                }],
            }
            contract.save(update_fields=['weekend_settings'])
        self.day_template.weekend_days = ['Monday']
        self.day_template.save(update_fields=['weekend_days'])
        version = self._create_build_version(
            date(2026, 7, 1), date(2026, 7, 31),
        )
        for target_date in (
            date(2026, 7, 6), date(2026, 7, 13),
            date(2026, 7, 20), date(2026, 7, 27),
        ):
            instance = self._create_shift_instance(
                version, self.day_template, target_date,
            )
            instance.required_staffing = 4
            instance.save(update_fields=['required_staffing'])

        report = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        ).json()['workload_feasibility']['weekend_feasibility']

        month = next(
            row for row in report['volume_periods']
            if row['period_type'] == 'MONTH'
        )
        self.assertEqual(month['status'], 'maximum_shortfall')
        self.assertEqual(month['remaining_weekend_assignments'], 16)
        self.assertEqual(month['remaining_minimum_weekend_assignments'], 8)
        self.assertEqual(month['remaining_maximum_weekend_assignments'], 12)
        self.assertEqual(month['range_adjustment']['required_change'], 4)
        self.assertEqual(month['range_adjustment']['proposed_minimum'], 12)
        self.assertEqual(month['range_adjustment']['proposed_maximum'], 16)
        self.assertIn(
            'raise the corresponding minimums',
            month['range_adjustment']['explanation'],
        )

    def test_weekend_feasibility_combines_month_and_block_volume_ranges(self):
        physicians = [
            self._create_assignment_physician(
                f'weekend-hierarchy-{index}@example.com',
                f'Weekend Hierarchy {index}',
                facilities=[self.facility],
            )
            for index in range(4)
        ]
        for physician in physicians:
            contract = ContractUserAssignment.objects.get(
                physician=physician,
            ).contract
            contract.weekend_settings = {
                'period_rules': [
                    {
                        'period_type': 'MONTH',
                        'min_volume': 1,
                        'max_volume': 3,
                        'min_penalty_weight': 5000,
                        'max_penalty_weight': 5000,
                    },
                    {
                        'period_type': 'SCHEDULE_BLOCK',
                        'min_volume': 6,
                        'max_volume': 6,
                        'min_penalty_weight': 5000,
                        'max_penalty_weight': 5000,
                    },
                ],
            }
            contract.save(update_fields=['weekend_settings'])
        self.day_template.weekend_days = ['Monday']
        self.day_template.save(update_fields=['weekend_days'])
        version = self._create_build_version(
            date(2026, 7, 1), date(2026, 9, 30),
        )
        for target_date in (
            date(2026, 7, 6), date(2026, 7, 13),
            date(2026, 8, 3), date(2026, 8, 10),
            date(2026, 9, 7), date(2026, 9, 14),
        ):
            instance = self._create_shift_instance(
                version, self.day_template, target_date,
            )
            instance.required_staffing = 4
            instance.save(update_fields=['required_staffing'])

        report = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        ).json()['workload_feasibility']['weekend_feasibility']

        months = [
            row for row in report['volume_periods']
            if row['period_type'] == 'MONTH'
        ]
        block = next(
            row for row in report['volume_periods']
            if row['period_type'] == 'SCHEDULE_BLOCK'
        )
        self.assertEqual(len(months), 3)
        self.assertTrue(all(row['status'] == 'within_range' for row in months))
        self.assertEqual(block['status'], 'within_range')
        self.assertEqual(block['remaining_weekend_assignments'], 24)
        self.assertEqual(block['remaining_minimum_weekend_assignments'], 24)
        self.assertEqual(block['remaining_maximum_weekend_assignments'], 24)
        self.assertEqual(report['status'], 'no_conflict_found')

    def test_request_review_lists_both_dates_for_overnight_lock(self):
        version = self._create_build_version()
        physician = self._create_assignment_physician('overnight@example.com', 'Night Physician', [self.facility])
        self.overnight_template.end_time = time(8)
        self.overnight_template.save()
        night = self._create_shift_instance(version, self.overnight_template, self.block.start_date)
        morning = self._create_shift_instance(version, self.day_template, self.block.end_date)
        assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=night, physician=physician, is_locked=True,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
        )
        request = ScheduleRequest.objects.create(
            schedule_block=self.block, physician=physician, date=morning.date,
            request_type='SHIFT_ON', weight='HIGH',
        )
        request.shift_templates.add(self.day_template)
        url = f'/api/schedule-versions/{version.id}/optimizer-preflight/'
        report = self.client.post(url, {}, format='json').json()
        self.assertFalse(report['has_conflicts'])
        self.assertTrue(report['request_review']['complete'])
        issue, = report['request_review']['conflicts']
        self.assertEqual(issue['dates'], [night.date.isoformat(), morning.date.isoformat()])
        self.assertEqual(issue['requests'][0]['id'], request.id)
        self.assertEqual(issue['related_shifts'][0]['shift'], night.shift_template.name)
        self.assertIn('Overlaps', issue['related_shifts'][0]['detail'])
        self.assertTrue(ScheduleShiftAssignment.objects.get(pk=assignment.pk).is_locked)
        self.assertTrue(ScheduleRequest.objects.filter(pk=request.id, weight='HIGH').exists())
        self.assertFalse(OptimizerRun.objects.filter(schedule_version=version).exists())

        night.end_datetime = morning.start_datetime
        night.save(update_fields=['end_datetime'])
        self.assertEqual(self.client.post(url, {}, format='json').json()['request_review']['conflicts'], [])

    def test_request_review_reports_competing_requests_and_respects_alternative_placements(self):
        version = self._create_build_version()
        first = self._create_assignment_physician('first@example.com', 'First Physician', [self.facility])
        second = self._create_assignment_physician('second@example.com', 'Second Physician', [self.facility])
        for day in [self.block.start_date, self.block.end_date]:
            self._create_shift_instance(version, self.day_template, day)
            for physician in (first, second):
                ScheduleRequest.objects.create(
                    schedule_block=self.block, date=day, physician=physician,
                    request_type='DAY_ON', weight='HIGH',
                )
        url = f'/api/schedule-versions/{version.id}/optimizer-preflight/'
        review = self.client.post(url, {}, format='json').json()['request_review']
        self.assertTrue(review['complete'])
        self.assertEqual([row['dates'] for row in review['conflicts']],
                         [[self.block.start_date.isoformat()], [self.block.end_date.isoformat()]])
        for conflict in review['conflicts']:
            self.assertEqual({row['physician'] for row in conflict['requests']}, {'First Physician', 'Second Physician'})
            self.assertIn('1 available position', conflict['reason'])
        for day in [self.block.start_date, self.block.end_date]:
            self._create_shift_instance(version, self.overnight_template, day)
        admin_request = ScheduleRequest.objects.create(
            schedule_block=self.block, date=self.block.start_date, physician=first,
            request_scope='ADMIN', request_type='SHIFT_ON', weight='FIXED',
        )
        admin_request.shift_templates.add(self.day_template)
        self.assertEqual(self.client.post(url, {}, format='json').json()['request_review']['conflicts'], [])

        admin_request.request_type = 'DAY_OFF'
        admin_request.save(update_fields=['request_type'])
        issue, = self.client.post(url, {}, format='json').json()['request_review']['conflicts']
        self.assertEqual([(r['physician'], r['weight']) for r in issue['requests']],
                         [('First Physician', 'High'), ('First Physician', 'Fixed')])
        admin_request.weight = 'MEDIUM'
        admin_request.save(update_fields=['weight'])
        self.assertEqual(self.client.post(url, {}, format='json').json()['request_review']['conflicts'], [])

    def test_request_review_uses_selected_source_locks_and_block_availability(self):
        version = self._create_build_version()
        physician = self._create_assignment_physician('working@example.com', 'Working Physician', [self.facility])
        manual = self._create_assignment_physician('manual@example.com', 'Manual Physician', [self.facility])
        contract = ContractUserAssignment.objects.get(physician=manual).contract
        contract.manual_assignment_only = True
        contract.save(update_fields=['manual_assignment_only'])
        day = self.block.start_date
        shift = self._create_shift_instance(version, self.day_template, day)
        request = ScheduleRequest.objects.create(schedule_block=self.block, date=day, physician=physician,
                                                 request_type='DAY_ON', weight='HIGH')
        manual_on = ScheduleRequest.objects.create(schedule_block=self.block, date=day, physician=manual,
                                                   request_type='SHIFT_ON', weight='FIXED')
        manual_on.shift_templates.add(self.day_template)
        url = f'/api/schedule-versions/{version.id}/optimizer-preflight/'
        def review(start_mode):
            return self.client.post(url, {'start_mode': start_mode}, format='json').json()['request_review']

        issue, = review('FRESH_FILL')['conflicts']
        self.assertEqual(issue['requests'][0]['id'], request.id)
        self.assertIn(f'Manual Physician (Fixed Shift On #{manual_on.id})', issue['related_shifts'][0]['detail'])
        self.block.user_planning_settings = {str(manual.id): {'unavailable_dates': [day.isoformat()]}}
        self.block.save(update_fields=['user_planning_settings'])
        self.assertEqual(review('FRESH_FILL')['conflicts'], [])
        version.original_published_snapshot = {'assignments': [], 'locked_open_shift_instance_ids': [shift.id]}
        version.save(update_fields=['original_published_snapshot'])
        issue, = review('ORIGINAL_PUBLISHED_SCHEDULE')['conflicts']
        self.assertEqual(issue['related_shifts'][0]['detail'], 'Locked open')
        self.assertEqual(review('FRESH_FILL')['conflicts'], [])

    def test_request_review_manual_shift_on_skips_locked_open_and_uses_alternative(self):
        from .optimizer_v3.runner import load_context

        version = self._create_build_version()
        manual = self._create_assignment_physician('manual-lock@example.com', 'Manual Lock', [self.facility])
        contract = ContractUserAssignment.objects.get(physician=manual).contract
        contract.manual_assignment_only = True
        contract.save(update_fields=['manual_assignment_only'])
        day = self.block.start_date
        first = self._create_shift_instance(version, self.day_template, day)
        first.is_locked_open = True
        first.save(update_fields=['is_locked_open'])
        request = ScheduleRequest.objects.create(
            schedule_block=self.block, physician=manual, date=day,
            request_type='SHIFT_ON', weight='HIGH',
        )
        request.shift_templates.add(self.day_template)
        url = f'/api/schedule-versions/{version.id}/optimizer-preflight/'

        def preflight(**options):
            response = self.client.post(url, {'start_mode': 'FRESH_FILL', **options}, format='json')
            self.assertEqual(response.status_code, 200)
            return response.json()

        report = preflight()
        self.assertFalse(report['has_conflicts'])  # No overstaffing. The request warning is advisory.
        issue, = report['request_review']['conflicts']
        self.assertEqual(issue['dates'], [day.isoformat()])
        self.assertEqual(issue['requests'][0]['id'], request.id)
        self.assertEqual(issue['related_shifts'][0]['detail'], 'Locked open')
        self.assertEqual(report['unresolved_requests'][0]['request_id'], request.id)
        with self.assertRaisesMessage(ValueError, 'no_matching_shift_instance'):
            load_context(version, None, 'FRESH_FILL')

        second = self._create_shift_instance(version, self.overnight_template, day)
        request.shift_templates.add(self.overnight_template)
        report = preflight()
        self.assertEqual(report['request_review']['conflicts'], [])
        self.assertEqual(report['unresolved_requests'], [])
        _, locks, _ = load_context(version, None, 'FRESH_FILL')
        self.assertEqual(locks, {(second.id, manual.id)})

        other = self._create_assignment_physician('second-seat@example.com', 'Second Seat', [self.facility])
        competing = ScheduleRequest.objects.create(
            schedule_block=self.block, physician=other, date=day,
            request_type='SHIFT_ON', weight='FIXED', request_scope='ADMIN',
        )
        competing.shift_templates.add(self.overnight_template)
        issue, = preflight()['request_review']['conflicts']
        self.assertEqual(issue['requests'][0]['id'], competing.id)
        self.assertIn('Manual Lock', issue['related_shifts'][0]['detail'])

        # A selected source with no locked-open shifts supersedes the live lock.
        source = OptimizerRun.objects.create(
            schedule_version=version, run_number=1, status=OptimizerRun.Status.COMPLETED,
            locked_open_shift_instance_ids=[],
        )
        self.assertEqual(preflight(currently_viewed_run_id=source.id)['request_review']['conflicts'], [])
        self.assertFalse(ScheduleShiftAssignment.objects.filter(shift_instance__schedule_version=version).exists())

    def test_optimizer_preflight_blocks_locked_assignment_request_overstaffing(self):
        locked_physician = self._create_assignment_physician(
            'locked-preflight@example.com', 'Locked Preflight', facilities=[self.facility],
        )
        requested_physician = self._create_assignment_physician(
            'requested-preflight@example.com', 'Requested Preflight', facilities=[self.facility],
        )
        requested_contract = ContractUserAssignment.objects.get(
            physician=requested_physician,
        ).contract
        requested_contract.manual_assignment_only = True
        requested_contract.save(update_fields=['manual_assignment_only', 'updated_at'])
        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        locked_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=locked_physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )
        schedule_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=requested_physician,
            date=self.block.start_date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            weight=ScheduleRequest.Weight.FIXED,
        )
        schedule_request.shift_templates.add(self.day_template)

        preflight = self.client.post(
            f'/api/schedule-versions/{version.id}/optimizer-preflight/',
            data={'start_mode': OptimizerRun.StartMode.FRESH_FILL},
            format='json',
        )

        self.assertEqual(preflight.status_code, 200)
        report = preflight.json()
        self.assertEqual(report['status'], 'conflict')
        self.assertEqual(report['conflict_count'], 1)
        conflict = report['conflicts'][0]
        self.assertEqual(conflict['shift_instance_id'], instance.id)
        self.assertEqual(conflict['required_staffing'], 1)
        self.assertEqual(conflict['mandatory_assignments'], 2)
        sources = {
            source['type']
            for contributor in conflict['contributors']
            for source in contributor['sources']
        }
        self.assertEqual(
            sources,
            {'LOCKED_ASSIGNMENT', 'AUTHORITATIVE_SHIFT_ON_REQUEST'},
        )
        self.assertTrue(any(
            source.get('assignment_id') == locked_assignment.id
            for contributor in conflict['contributors']
            for source in contributor['sources']
        ))
        self.assertTrue(any(
            source.get('request_id') == schedule_request.id
            for contributor in conflict['contributors']
            for source in contributor['sources']
        ))

        start = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'start_mode': OptimizerRun.StartMode.FRESH_FILL,
                'max_runtime_minutes': 120,
            },
            format='json',
        )
        self.assertEqual(start.status_code, 409)
        self.assertEqual(start.json()['optimizer_preflight']['conflict_count'], 1)
        self.assertFalse(OptimizerRun.objects.filter(schedule_version=version).exists())
        self.assertFalse(OptimizerControl.objects.filter(schedule_version=version).exists())

        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
            final_score=Decimal('100'),
        )
        from_previous = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'source_run_id': source_run.id,
                'max_runtime_minutes': 120,
            },
            format='json',
        )
        self.assertEqual(from_previous.status_code, 409)
        self.assertEqual(
            from_previous.json()['optimizer_preflight']['conflict_count'], 1,
        )
        self.assertEqual(
            OptimizerRun.objects.filter(schedule_version=version).count(), 1,
        )

        recalculate = self.client.post(
            f'/api/schedule-versions/{version.id}/recalculate-score/',
            data={'optimizer_run_id': source_run.id},
            format='json',
        )
        self.assertEqual(recalculate.status_code, 409)
        self.assertEqual(
            recalculate.json()['optimizer_preflight']['conflict_count'], 1,
        )

    def test_optimizer_preflight_allows_mandatory_assignments_within_capacity(self):
        locked_physician = self._create_assignment_physician(
            'capacity-locked@example.com', 'Capacity Locked', facilities=[self.facility],
        )
        requested_physician = self._create_assignment_physician(
            'capacity-requested@example.com', 'Capacity Requested', facilities=[self.facility],
        )
        requested_contract = ContractUserAssignment.objects.get(
            physician=requested_physician,
        ).contract
        requested_contract.manual_assignment_only = True
        requested_contract.save(update_fields=['manual_assignment_only', 'updated_at'])
        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        instance.required_staffing = 2
        instance.save(update_fields=['required_staffing'])
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=locked_physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )
        schedule_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=requested_physician,
            date=self.block.start_date,
            request_scope=ScheduleRequest.RequestScope.ADMIN,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            weight=ScheduleRequest.Weight.FIXED,
        )
        schedule_request.shift_templates.add(self.day_template)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/optimizer-preflight/',
            data={'start_mode': OptimizerRun.StartMode.FRESH_FILL},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'ready')
        self.assertEqual(response.json()['conflicts'], [])

    def test_previous_run_optimizer_assignment_yields_to_new_authoritative_request(self):
        previous_owner = self._create_assignment_physician(
            'previous-owner@example.com', 'Previous Owner', facilities=[self.facility],
        )
        requested_physician = self._create_assignment_physician(
            'new-request@example.com', 'New Request', facilities=[self.facility],
        )
        requested_contract = ContractUserAssignment.objects.get(
            physician=requested_physician,
        ).contract
        requested_contract.manual_assignment_only = True
        requested_contract.save(update_fields=['manual_assignment_only', 'updated_at'])
        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            start_mode=OptimizerRun.StartMode.FRESH_FILL,
            seed=1122,
            initial_score=0,
            final_score=0,
            is_active=True,
        )
        previous_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=previous_owner,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=source_run,
            is_locked=False,
        )
        schedule_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=requested_physician,
            date=self.block.start_date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            weight=ScheduleRequest.Weight.FIXED,
        )
        schedule_request.shift_templates.add(self.day_template)

        preflight = self.client.post(
            f'/api/schedule-versions/{version.id}/optimizer-preflight/',
            data={
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'source_run_id': source_run.id,
            },
            format='json',
        )
        self.assertEqual(preflight.status_code, 200)
        self.assertEqual(preflight.json()['status'], 'ready')
        self.assertEqual(preflight.json()['conflicts'], [])

        optimized = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            data={
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'source_run_id': source_run.id,
            },
            format='json',
        )

        self.assertEqual(optimized.status_code, 200)
        completed_run = OptimizerRun.objects.get(
            id=optimized.json()['optimizer_run_id'],
        )
        self.assertTrue(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=completed_run,
                shift_instance=instance,
                physician=requested_physician,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
                is_locked=True,
            ).exists()
        )
        self.assertFalse(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=completed_run,
                shift_instance=instance,
                physician=previous_owner,
            ).exists()
        )
        self.assertTrue(
            ScheduleShiftAssignment.objects.filter(id=previous_assignment.id).exists()
        )

    def test_weekend_feasibility_detects_isolated_fixed_minimum_streak(self):
        physician = self._create_assignment_physician(
            'weekend-streak@example.com', 'Weekend Streak', facilities=[self.facility],
        )
        contract = ContractUserAssignment.objects.get(physician=physician).contract
        contract.weekend_settings = {
            'min_consecutive_weekend_shifts': 2,
            'min_consecutive_weekend_shifts_penalty_weight': 100,
        }
        contract.save(update_fields=['weekend_settings'])
        self.day_template.weekend_days = ['Monday']
        self.day_template.save(update_fields=['weekend_days'])
        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance, physician=physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )

        report = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        ).json()['workload_feasibility']['weekend_feasibility']
        self.assertEqual(report['status'], 'conflict_proven')
        self.assertTrue(any(
            row['rule'] == 'Minimum consecutive weekend shifts'
            for row in report['conflicts']
        ))

    def test_weekend_feasibility_checks_friday_night_only_when_configured(self):
        physician = self._create_assignment_physician(
            'friday-weekend@example.com', 'Friday Weekend', facilities=[self.facility],
        )
        contract = ContractUserAssignment.objects.get(physician=physician).contract
        version = self._create_build_version(date(2026, 7, 3), date(2026, 7, 5))
        instance = self._create_shift_instance(
            version, self.overnight_template, date(2026, 7, 3),
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance, physician=physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )
        url = f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}'
        contract.weekend_settings = {
            'block_friday_night_before_weekend_off': True,
            'block_friday_night_before_weekend_off_penalty_weight': 0,
        }
        contract.save(update_fields=['weekend_settings'])
        self.assertEqual(
            self.client.get(url).json()['workload_feasibility']['weekend_feasibility']['status'],
            'no_conflict_found',
        )
        contract.weekend_settings['block_friday_night_before_weekend_off_penalty_weight'] = 100
        contract.save(update_fields=['weekend_settings'])
        report = self.client.get(url).json()['workload_feasibility']['weekend_feasibility']
        self.assertEqual(report['status'], 'conflict_proven')
        self.assertTrue(any(
            row['rule'] == 'Friday night before weekend off'
            for row in report['conflicts']
        ))

    def test_request_off_feasibility_does_not_add_nonoverlapping_staffing(self):
        for index in range(2):
            self._create_assignment_physician(
                f'available-{index}@example.com', f'Available Physician {index}',
                facilities=[self.facility],
            )
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )

        response = self.client.get(
            f"/api/schedule-blocks/{self.block.id}/build/?version_id={generated.json()['schedule_version']['id']}",
        )

        self.assertEqual(response.status_code, 200)
        feasibility = response.json()['workload_feasibility']['request_off_feasibility']
        self.assertEqual(feasibility['status'], 'feasible')
        self.assertEqual(feasibility['affected_dates'], [])

    def test_request_off_feasibility_excludes_unused_manual_only_capacity(self):
        manual_only = self._create_assignment_physician(
            'manual-only-off@example.com', 'Manual Only Off', facilities=[self.facility],
        )
        manual_contract = ContractUserAssignment.objects.get(
            physician=manual_only,
        ).contract
        manual_contract.manual_assignment_only = True
        manual_contract.save(update_fields=['manual_assignment_only', 'updated_at'])
        available = self._create_assignment_physician(
            'optimizer-off@example.com', 'Optimizer Off', facilities=[self.facility],
        )
        ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=available,
            date=self.block.start_date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.HIGH,
        )
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )

        response = self.client.get(
            f"/api/schedule-blocks/{self.block.id}/build/?version_id={generated.json()['schedule_version']['id']}",
        )

        feasibility = response.json()['workload_feasibility']['request_off_feasibility']
        self.assertEqual(feasibility['status'], 'infeasible')
        self.assertGreater(feasibility['affected_dates'][0]['shortage'], 0)

    def test_workload_adjustment_is_fte_weighted_and_schedule_version_only(self):
        full_time = self._create_assignment_physician('full@example.com', 'Full Time')
        half_time = self._create_assignment_physician('half@example.com', 'Half Time')
        full_time.fte = Decimal('1.00')
        full_time.save(update_fields=['fte'])
        half_time.fte = Decimal('0.50')
        half_time.save(update_fields=['fte'])
        for assignment in ContractUserAssignment.objects.filter(physician__in=[full_time, half_time]):
            assignment.contract.workload_settings = {
                'period_rules': [{
                    'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                    'min_value': '0', 'max_value': '10',
                }],
            }
            assignment.contract.save(update_fields=['workload_settings'])
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(id=generated.json()['schedule_version']['id'])
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/workload-hour-adjustment/',
            data={'hours_per_fte': 5}, format='json',
        )

        self.assertEqual(response.status_code, 200)
        version.refresh_from_db()
        self.assertEqual(Decimal(version.workload_hour_overrides[str(full_time.id)]['maximum_hours']), Decimal('15'))
        self.assertEqual(Decimal(version.workload_hour_overrides[str(half_time.id)]['maximum_hours']), Decimal('12.5'))
        self.assertEqual(
            ContractUserAssignment.objects.get(physician=full_time).contract.workload_settings['period_rules'][0]['max_value'],
            '10',
        )
        context = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        ).json()
        adjustments = {
            row['fte']: row
            for row in context['workload_feasibility']['workload_contract_adjustments']
        }
        self.assertEqual(set(adjustments), {1.0, 0.5})
        self.assertEqual(adjustments[1.0]['user_count'], 1)
        self.assertEqual(adjustments[1.0]['original_block_maximum_hours'], 10.0)
        self.assertEqual(adjustments[1.0]['effective_block_maximum_hours'], 15.0)
        self.assertEqual(adjustments[1.0]['maximum_adjustment_hours'], 5.0)
        self.assertEqual(adjustments[0.5]['effective_block_maximum_hours'], 12.5)

        violation_report = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/',
        ).json()
        half_time_row = next(
            row for row in violation_report['workload_contract_adjustments']
            if row['fte'] == 0.5
        )
        self.assertEqual(half_time_row['user_count'], 1)
        self.assertEqual(half_time_row['original_block_maximum_hours'], 10.0)
        self.assertEqual(half_time_row['effective_block_maximum_hours'], 12.5)
        self.assertEqual(half_time_row['maximum_adjustment_hours'], 2.5)

        full_time_assignment = ContractUserAssignment.objects.get(physician=full_time)
        full_time_assignment.contract.workload_settings['period_rules'].insert(0, {
            'period_type': 'MONTH', 'units': 'HOURS',
            'min_value': '0', 'max_value': '4',
        })
        full_time_assignment.contract.save(update_fields=['workload_settings'])
        version.workload_hour_overrides[str(full_time.id)] = {
            'minimum_hours': '0',
            'maximum_hours': '10',
        }
        version.save(update_fields=['workload_hour_overrides'])
        context = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        ).json()
        remaining_adjustments = context['workload_feasibility']['workload_contract_adjustments']
        self.assertEqual(len(remaining_adjustments), 1)
        self.assertEqual(remaining_adjustments[0]['fte'], 0.5)

        violation_report = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/',
        ).json()
        self.assertEqual(len(violation_report['workload_contract_adjustments']), 1)
        self.assertEqual(violation_report['workload_contract_adjustments'][0]['fte'], 0.5)

        reset = self.client.post(
            f'/api/schedule-versions/{version.id}/workload-hour-adjustment/',
            data={'reset': True}, format='json',
        )
        self.assertEqual(reset.status_code, 200)
        version.refresh_from_db()
        self.assertEqual(version.workload_hour_overrides, {})

    def test_workload_adjustment_requires_whole_hours_per_fte(self):
        physician = self._create_assignment_physician('whole-hours@example.com', 'Whole Hours')
        assignment = ContractUserAssignment.objects.get(physician=physician)
        assignment.contract.workload_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                'min_value': '0', 'max_value': '1',
            }],
        }
        assignment.contract.save(update_fields=['workload_settings'])
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(id=generated.json()['schedule_version']['id'])

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/workload-hour-adjustment/',
            data={'hours_per_fte': '2.31'}, format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['hours_per_fte'], 'Enter a whole number of hours.')

    def test_night_feasibility_subtracts_locked_manual_nights_and_limits(self):
        physician = self._create_assignment_physician(
            'fixed.nights@example.com', 'Fixed Nights', facilities=[self.facility],
        )
        assignment = ContractUserAssignment.objects.get(physician=physician)
        assignment.contract.night_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK',
                'min_shifts': 1,
                'max_shifts': 1,
            }],
        }
        assignment.contract.save(update_fields=['night_settings'])
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(id=generated.json()['schedule_version']['id'])
        night_instance = ScheduleShiftInstance.objects.get(
            schedule_version=version, shift_template=self.overnight_template,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=night_instance,
            physician=physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        )
        night = response.json()['workload_feasibility']['night_feasibility']
        period = night['periods'][0]
        self.assertEqual(night['status'], 'feasible')
        self.assertEqual(period['required_night_shifts'], 1)
        self.assertEqual(period['fixed_manual_night_shifts'], 1)
        self.assertEqual(period['remaining_night_shifts'], 0)
        self.assertEqual(period['remaining_minimum_night_shifts'], 0)
        self.assertEqual(period['remaining_maximum_night_shifts'], 0)

    def test_night_feasibility_subtracts_manual_only_shift_on_requests(self):
        regular = self._create_assignment_physician(
            'regular.request.nights@example.com', 'Regular Request Nights',
            facilities=[self.facility],
        )
        regular_contract = ContractUserAssignment.objects.get(
            physician=regular,
        ).contract
        regular_contract.night_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'min_shifts': 0,
                'max_shifts': 0,
            }],
        }
        regular_contract.save(update_fields=['night_settings'])
        manual_only = self._create_assignment_physician(
            'manual.request.nights@example.com', 'Manual Request Nights',
            facilities=[self.facility],
        )
        manual_contract = ContractUserAssignment.objects.get(
            physician=manual_only,
        ).contract
        manual_contract.manual_assignment_only = True
        manual_contract.save(update_fields=[
            'manual_assignment_only', 'updated_at',
        ])
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(
            id=generated.json()['schedule_version']['id'],
        )
        night_instance = ScheduleShiftInstance.objects.get(
            schedule_version=version, shift_template=self.overnight_template,
        )
        request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=manual_only,
            date=night_instance.date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            weight=ScheduleRequest.Weight.MEDIUM,
            created_by=self.scheduler_user,
        )
        request.shift_templates.add(self.overnight_template)

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        )

        night = response.json()['workload_feasibility']['night_feasibility']
        period = night['periods'][0]
        self.assertEqual(night['status'], 'feasible')
        self.assertEqual(period['required_night_shifts'], 1)
        self.assertEqual(period['fixed_manual_night_shifts'], 1)
        self.assertEqual(period['remaining_night_shifts'], 0)
        self.assertEqual(period['remaining_maximum_night_shifts'], 0)

        ScheduleShiftAssignment.objects.create(
            shift_instance=night_instance,
            physician=manual_only,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )
        deduped = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        ).json()['workload_feasibility']['night_feasibility']['periods'][0]
        self.assertEqual(deduped['fixed_manual_night_shifts'], 1)
        self.assertEqual(deduped['remaining_night_shifts'], 0)

    def test_night_feasibility_excludes_manual_only_unused_capacity(self):
        regular = self._create_assignment_physician(
            'regular.nights@example.com', 'Regular Nights', facilities=[self.facility],
        )
        regular_contract = ContractUserAssignment.objects.get(physician=regular).contract
        regular_contract.night_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'min_shifts': 0, 'max_shifts': 0,
            }],
        }
        regular_contract.save(update_fields=['night_settings'])
        manual_only = self._create_assignment_physician(
            'manual.only.nights@example.com', 'Manual Only Nights', facilities=[self.facility],
        )
        manual_contract = ContractUserAssignment.objects.get(physician=manual_only).contract
        manual_contract.manual_assignment_only = True
        manual_contract.night_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'min_shifts': 0, 'max_shifts': 100,
            }],
        }
        manual_contract.save(update_fields=[
            'manual_assignment_only', 'night_settings', 'updated_at',
        ])
        generated = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )

        response = self.client.get(
            f"/api/schedule-blocks/{self.block.id}/build/?version_id={generated.json()['schedule_version']['id']}",
        )

        night = response.json()['workload_feasibility']['night_feasibility']
        self.assertEqual(night['status'], 'penalty_unavoidable')
        period = night['periods'][0]
        self.assertEqual(period['remaining_night_shifts'], 1)
        self.assertEqual(period['remaining_maximum_night_shifts'], 0)

    def test_night_feasibility_enforces_month_and_block_limits_simultaneously(self):
        physician = self._create_assignment_physician(
            'overlap.nights@example.com', 'Overlap Nights', facilities=[self.facility],
        )
        assignment = ContractUserAssignment.objects.get(physician=physician)
        assignment.contract.night_settings = {
            'period_rules': [
                {'period_type': 'MONTH', 'min_shifts': 1, 'max_shifts': 4},
                {'period_type': 'SCHEDULE_BLOCK', 'min_shifts': 2, 'max_shifts': 6},
            ],
        }
        assignment.contract.save(update_fields=['night_settings'])
        version = self._create_build_version(date(2026, 12, 1), date(2027, 1, 31))
        dates = [
            date(2026, 12, day) for day in (1, 8, 15, 22)
        ] + [
            date(2027, 1, day) for day in (1, 8, 15, 22)
        ]
        instances = [
            self._create_shift_instance(version, self.overnight_template, target_date)
            for target_date in dates
        ]
        for instance in instances[:4]:
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
                is_locked=True,
            )

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}',
        )
        periods = response.json()['workload_feasibility']['night_feasibility']['periods']
        months = [row for row in periods if row['period_type'] == 'MONTH']
        block = next(row for row in periods if row['period_type'] == 'SCHEDULE_BLOCK')

        self.assertTrue(all(row['status'] == 'feasible' for row in months))
        self.assertEqual(block['remaining_night_shifts'], 4)
        self.assertEqual(block['remaining_maximum_night_shifts'], 2)
        self.assertEqual(block['status'], 'penalty_unavoidable')

    def test_manual_assignment_and_locked_open_state_persist_in_context(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        shift_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        physician = self._create_assignment_physician(
            'locked.manual@example.com', 'Locked Manual', facilities=[self.facility]
        )
        url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{shift_instance.id}/assignments/'
        )
        assigned = self.client.post(
            url, data={'physician_id': physician.id, 'is_locked': True}, format='json'
        )
        self.assertEqual(assigned.status_code, 201)
        self.assertTrue(assigned.json()['shift_instance']['assignments'][0]['is_locked'])

        opened = self.client.patch(
            url, data={'physician_id': None, 'is_locked_open': True}, format='json'
        )
        self.assertEqual(opened.status_code, 200)
        self.assertEqual(opened.json()['shift_instance']['assignments'], [])
        self.assertTrue(opened.json()['shift_instance']['is_locked_open'])
        refreshed = self.client.get(url)
        self.assertTrue(refreshed.json()['shift_instance']['is_locked_open'])

    def test_generate_rejects_preview_or_archived_block(self):
        self.block.build_status = ScheduleBlock.BuildStatus.PREVIEW
        self.block.save(update_fields=['build_status', 'updated_at'])

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertFalse(ScheduleVersion.objects.filter(schedule_block=self.block).exists())

    def test_preview_moves_back_to_build_without_losing_data_and_restores_manual_edits(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        shift_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        first = self._create_assignment_physician(
            'preview.first@example.com', 'Preview First', facilities=[self.facility]
        )
        second = self._create_assignment_physician(
            'preview.second@example.com', 'Preview Second', facilities=[self.facility]
        )
        assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{shift_instance.id}/assignments/'
        )
        assigned = self.client.post(
            assignment_url, data={'physician_id': first.id}, format='json'
        )
        self.assertEqual(assigned.status_code, 201)
        existing_assignment_id = assigned.json()['shift_instance']['assignments'][0]['id']
        existing_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=0,
            is_active=True,
        )
        self.block.build_status = ScheduleBlock.BuildStatus.PREVIEW
        self.block.preview_optimizer_run = existing_run
        self.block.save(update_fields=['build_status', 'preview_optimizer_run', 'updated_at'])

        blocked_assignment = self.client.post(
            assignment_url, data={'physician_id': second.id}, format='json'
        )
        blocked_optimizer = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            data={}, format='json',
        )
        self.assertEqual(blocked_assignment.status_code, 400)
        self.assertEqual(blocked_optimizer.status_code, 400)

        moved = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/move-back-to-build/',
            data={}, format='json',
        )

        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.json()['build_status'], ScheduleBlock.BuildStatus.BUILD)
        self.block.refresh_from_db()
        self.assertIsNone(self.block.preview_optimizer_run_id)
        self.assertTrue(ScheduleVersion.objects.filter(id=version.id).exists())
        self.assertTrue(ScheduleShiftInstance.objects.filter(id=shift_instance.id).exists())
        self.assertTrue(OptimizerRun.objects.filter(id=existing_run.id).exists())
        self.assertTrue(ScheduleShiftAssignment.objects.filter(id=existing_assignment_id).exists())
        restored_assignment = self.client.post(
            assignment_url, data={'physician_id': second.id}, format='json'
        )
        self.assertEqual(restored_assignment.status_code, 201)
        restored_optimizer = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            data={}, format='json',
        )
        self.assertEqual(
            restored_optimizer.status_code, 200, restored_optimizer.json(),
        )

    def test_view_preview_permission_allows_read_only_preview_workspace(self):
        self.block.build_status = ScheduleBlock.BuildStatus.PREVIEW
        self.block.save(update_fields=['build_status', 'updated_at'])
        viewer = get_user_model().objects.create_user(username='preview-viewer')
        viewer_role = RoleTemplate.objects.create(
            region=self.domain.region,
            name='Preview Viewer',
            permissions=['view_preview'],
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=viewer,
            role=DomainMembership.Role.VIEW_ONLY,
            role_template=viewer_role,
            clinically_active=False,
        )
        self.client.force_authenticate(user=viewer)

        context_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/build/')
        move_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/move-back-to-build/', data={}, format='json'
        )

        self.assertEqual(context_response.status_code, 200)
        self.assertFalse(context_response.json()['can_manage_build_workspace'])
        self.assertTrue(context_response.json()['can_view_preview'])
        self.assertFalse(context_response.json()['can_publish_schedule'])
        self.assertEqual(move_response.status_code, 403)

    def test_authenticated_user_without_preview_permission_cannot_view_preview(self):
        self.block.build_status = ScheduleBlock.BuildStatus.PREVIEW
        self.block.save(update_fields=['build_status', 'updated_at'])
        viewer = get_user_model().objects.create_user(username='no-preview-viewer')
        self.client.force_authenticate(user=viewer)

        response = self.client.get(f'/api/schedule-blocks/{self.block.id}/build/')

        self.assertEqual(response.status_code, 403)

    def test_assign_remove_and_refresh_multiple_physicians(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        shift_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        first = self._create_assignment_physician(
            'turner@example.com',
            'Alex Turner',
            facilities=[self.facility],
        )
        second = self._create_assignment_physician(
            'ng@example.com',
            'Casey Ng',
            facilities=[self.facility],
        )
        third = self._create_assignment_physician(
            'third@example.com',
            'Jamie Third',
            facilities=[self.facility],
        )
        assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{shift_instance.id}/assignments/'
        )

        context_response = self.client.get(assignment_url)
        self.assertEqual(context_response.status_code, 200)
        physician_context = {
            item['id']: item for item in context_response.json()['eligible_physicians']
        }
        self.assertTrue(physician_context[first.id]['can_assign'])
        self.assertTrue(physician_context[second.id]['can_assign'])

        first_response = self.client.post(
            assignment_url,
            data={'physician_id': first.id},
            format='json',
        )
        self.assertEqual(first_response.status_code, 201)
        first_shift = first_response.json()['shift_instance']
        self.assertEqual(first_shift['assigned_count'], 1)
        self.assertEqual(first_shift['open_count'], 1)
        self.assertTrue(first_shift['is_open'])
        self.assertEqual(first_shift['status'], ScheduleShiftInstance.Status.OPEN)

        duplicate_response = self.client.post(
            assignment_url,
            data={'physician_id': first.id},
            format='json',
        )
        self.assertEqual(duplicate_response.status_code, 400)
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(shift_instance=shift_instance).count(),
            1,
        )

        second_response = self.client.post(
            assignment_url,
            data={'physician_id': second.id},
            format='json',
        )
        self.assertEqual(second_response.status_code, 201)
        second_shift = second_response.json()['shift_instance']
        self.assertEqual(second_shift['assigned_count'], 2)
        self.assertEqual(second_shift['open_count'], 0)
        self.assertFalse(second_shift['is_open'])
        self.assertEqual(second_shift['status'], ScheduleShiftInstance.Status.ASSIGNED)

        full_response = self.client.post(
            assignment_url,
            data={'physician_id': third.id},
            format='json',
        )
        self.assertEqual(full_response.status_code, 400)
        self.assertEqual(full_response.json()['detail'], 'This shift instance is already fully staffed.')
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(shift_instance=shift_instance).count(),
            2,
        )

        first_assignment_id = next(
            assignment['id']
            for assignment in second_shift['assignments']
            if assignment['physician'] == first.id
        )
        delete_response = self.client.delete(f'{assignment_url}{first_assignment_id}/')
        self.assertEqual(delete_response.status_code, 200)
        deleted_shift = delete_response.json()['shift_instance']
        self.assertEqual(deleted_shift['assigned_count'], 1)
        self.assertEqual(deleted_shift['open_count'], 1)
        self.assertEqual(deleted_shift['status'], ScheduleShiftInstance.Status.OPEN)

        refresh_response = self.client.get(assignment_url)
        self.assertEqual(refresh_response.status_code, 200)
        refreshed_shift = refresh_response.json()['shift_instance']
        self.assertEqual(refreshed_shift['assigned_count'], 1)
        self.assertEqual(refreshed_shift['assignments'][0]['physician'], second.id)

    def test_assignment_context_marks_facility_ineligible_and_excludes_inactive(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        shift_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        ineligible = self._create_assignment_physician(
            'outside@example.com',
            'Morgan Outside',
        )
        inactive = self._create_assignment_physician(
            'inactive@example.com',
            'Inactive Physician',
            facilities=[self.facility],
            active=False,
        )
        assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{shift_instance.id}/assignments/'
        )

        response = self.client.get(assignment_url)
        self.assertEqual(response.status_code, 200)
        physician_context = {
            item['id']: item for item in response.json()['eligible_physicians']
        }
        self.assertIn(ineligible.id, physician_context)
        self.assertFalse(physician_context[ineligible.id]['facility_eligible'])
        self.assertFalse(physician_context[ineligible.id]['can_assign'])
        self.assertNotIn(inactive.id, physician_context)

        assign_response = self.client.post(
            assignment_url,
            data={'physician_id': ineligible.id},
            format='json',
        )
        self.assertEqual(assign_response.status_code, 400)
        self.assertIn('Contract does not include Berkeley Hospital.', assign_response.json()['physician_id'])
        self.assertFalse(
            ScheduleShiftAssignment.objects.filter(shift_instance=shift_instance).exists()
        )

    def test_assignment_rejects_inactive_and_out_of_domain_physicians_clearly(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        shift_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        inactive = self._create_assignment_physician(
            'inactive.assign@example.com',
            'Inactive Physician',
            facilities=[self.facility],
            active=False,
        )
        other_domain = Domain.objects.create(name='Other Domain', active=True)
        outside_user = get_user_model().objects.create_user(
            username='outside.domain@example.com',
            email='outside.domain@example.com',
            first_name='Outside',
            last_name='Domain',
        )
        outside_physician = Physician.objects.create(
            user=outside_user,
            display_name='Outside Domain',
            active=True,
        )
        outside_contract = Contract.objects.create(
            domain=other_domain,
            name='Outside Domain Contract',
            active=True,
        )
        outside_contract.facilities.set([self.facility])
        ContractUserAssignment.objects.create(
            contract=outside_contract,
            domain=other_domain,
            physician=outside_physician,
        )
        assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{shift_instance.id}/assignments/'
        )

        context_response = self.client.get(assignment_url)
        physician_context = {
            item['id']: item for item in context_response.json()['eligible_physicians']
        }
        self.assertNotIn(inactive.id, physician_context)
        self.assertFalse(physician_context[outside_physician.id]['can_assign'])
        self.assertIn(
            'No active Contract assignment in Physician.',
            physician_context[outside_physician.id]['ineligibility_reason'],
        )

        inactive_response = self.client.post(
            assignment_url,
            data={'physician_id': inactive.id},
            format='json',
        )
        outside_response = self.client.post(
            assignment_url,
            data={'physician_id': outside_physician.id},
            format='json',
        )

        self.assertEqual(inactive_response.status_code, 400)
        self.assertEqual(inactive_response.json()['physician_id'], 'Physician is inactive.')
        self.assertEqual(outside_response.status_code, 400)
        self.assertIn(
            'No active Contract assignment in Physician.',
            outside_response.json()['physician_id'],
        )
        self.assertFalse(
            ScheduleShiftAssignment.objects.filter(shift_instance=shift_instance).exists()
        )

    def test_assignment_rejects_overlapping_shift_in_same_version(self):
        overlapping_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(12, 0),
            end_time=time(22, 0),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        day_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        overlapping_instance = ScheduleShiftInstance.objects.get(
            shift_template=overlapping_template
        )
        physician = self._create_assignment_physician(
            'turner.overlap@example.com',
            'Alex Turner',
            facilities=[self.facility],
        )
        day_assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{day_instance.id}/assignments/'
        )
        overlapping_assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{overlapping_instance.id}/assignments/'
        )

        assigned_response = self.client.post(
            day_assignment_url,
            data={'physician_id': physician.id},
            format='json',
        )
        overlap_response = self.client.post(
            overlapping_assignment_url,
            data={'physician_id': physician.id},
            format='json',
        )

        self.assertEqual(assigned_response.status_code, 201)
        self.assertEqual(overlap_response.status_code, 400)
        self.assertIn('Alex Turner is already assigned to Berkeley 7a-4p', str(overlap_response.json()))
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(physician=physician).count(),
            1,
        )

        context_response = self.client.get(overlapping_assignment_url)
        physician_context = {
            item['id']: item for item in context_response.json()['eligible_physicians']
        }
        self.assertFalse(physician_context[physician.id]['can_assign'])
        self.assertIn(
            'overlaps this shift',
            physician_context[physician.id]['ineligibility_reason'],
        )

    def test_assignment_rejects_overnight_overlap(self):
        early_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(6, 0),
            end_time=time(12, 0),
            active_days_of_week=['Tuesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        overnight_instance = ScheduleShiftInstance.objects.get(
            shift_template=self.overnight_template
        )
        early_instance = ScheduleShiftInstance.objects.get(shift_template=early_template)
        physician = self._create_assignment_physician(
            'turner.overnight@example.com',
            'Alex Turner',
            facilities=[self.facility],
        )
        overnight_assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{overnight_instance.id}/assignments/'
        )
        early_assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'shift-instances/{early_instance.id}/assignments/'
        )

        assigned_response = self.client.post(
            overnight_assignment_url,
            data={'physician_id': physician.id},
            format='json',
        )
        overlap_response = self.client.post(
            early_assignment_url,
            data={'physician_id': physician.id},
            format='json',
        )

        self.assertEqual(assigned_response.status_code, 201)
        self.assertEqual(overlap_response.status_code, 400)
        self.assertIn('overlaps this shift', str(overlap_response.json()))
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(physician=physician).count(),
            1,
        )

    def test_optimizer_assigns_open_slots_and_keeps_manual_assignments_locked(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        day_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        manual = self._create_assignment_physician(
            'manual.optimizer@example.com',
            'Manual Locked',
            facilities=[self.facility],
        )
        neutral = self._create_assignment_physician(
            'neutral.optimizer@example.com',
            'Neutral Candidate',
            facilities=[self.facility],
        )
        backup = self._create_assignment_physician(
            'backup.optimizer@example.com',
            'Backup Candidate',
            facilities=[self.facility],
        )
        day_off = self._create_assignment_physician(
            'dayoff.optimizer@example.com',
            'Dayoff Candidate',
            facilities=[self.facility],
        )
        ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=day_off,
            date=day_instance.date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.FIXED,
            created_by=self.scheduler_user,
        )
        manual_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=day_instance,
            physician=manual,
            created_by=self.scheduler_user,
            is_locked=True,
        )

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertGreaterEqual(payload['assignments_made'], 2)
        self.assertEqual(payload['unfilled_shift_count'], 0)
        manual_assignment.refresh_from_db()
        self.assertEqual(manual_assignment.physician, manual)
        day_assignments = list(
            ScheduleShiftAssignment.objects.filter(shift_instance=day_instance)
            .order_by('created_at')
            .values_list('physician_id', 'assignment_source')
        )
        self.assertIn(
            (manual.id, ScheduleShiftAssignment.AssignmentSource.MANUAL),
            day_assignments,
        )
        self.assertTrue(
            any(
                physician_id != manual.id
                and assignment_source == ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
                for physician_id, assignment_source in day_assignments
            )
        )
        self.assertNotIn(
            (day_off.id, ScheduleShiftAssignment.AssignmentSource.OPTIMIZER),
            day_assignments,
        )
        self.assertEqual(day_instance.assignments.count(), day_instance.required_staffing)

    def test_optimizer_schedules_around_manual_assignment_only_contract(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        occupied_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        placeholder = self._create_assignment_physician(
            'placeholder.optimizer@example.com',
            'Manual Placeholder',
            facilities=[self.facility],
        )
        placeholder_contract = placeholder.contract_assignments.get(domain=self.domain).contract
        placeholder_contract.manual_assignment_only = True
        placeholder_contract.save(update_fields=['manual_assignment_only', 'updated_at'])
        candidate = self._create_assignment_physician(
            'candidate.optimizer@example.com',
            'Optimizer Candidate',
            facilities=[self.facility],
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=occupied_instance,
            physician=placeholder,
            created_by=self.scheduler_user,
            is_locked=False,
        )

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        occupied_physician_ids = set(
            ScheduleShiftAssignment.objects.filter(shift_instance=occupied_instance)
            .values_list('physician_id', flat=True)
        )
        self.assertEqual(occupied_physician_ids, {placeholder.id, candidate.id})
        self.assertEqual(
            len(occupied_physician_ids), occupied_instance.required_staffing,
        )

    def test_manual_only_contract_drops_old_optimizer_rows_and_seeds_shift_on_requests(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        day_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        overnight_instance = ScheduleShiftInstance.objects.get(
            shift_template=self.overnight_template
        )
        placeholder = self._create_assignment_physician(
            'former.optimizer.placeholder@example.com',
            'Former Optimizer Placeholder',
            facilities=[self.facility],
        )
        self._create_assignment_physician(
            'replacement.optimizer@example.com',
            'Replacement Candidate',
            facilities=[self.facility],
        )
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            seed=123,
            initial_score=0,
            final_score=0,
            is_active=True,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=day_instance,
            physician=placeholder,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=source_run,
        )
        request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=placeholder,
            date=overnight_instance.date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            weight=ScheduleRequest.Weight.HIGH,
            created_by=self.scheduler_user,
        )
        request.shift_templates.add(self.overnight_template)
        admin_request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=placeholder,
            date=overnight_instance.date,
            request_scope=ScheduleRequest.RequestScope.ADMIN,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            weight=ScheduleRequest.Weight.LOW,
            created_by=self.scheduler_user,
        )
        admin_request.shift_templates.add(self.overnight_template)

        placeholder_contract = placeholder.contract_assignments.get(
            domain=self.domain
        ).contract
        placeholder_contract.manual_assignment_only = True
        placeholder_contract.night_settings = {
            'min_consecutive_night_shifts': '2',
            'min_consecutive_night_shifts_penalty_weight': '20000',
        }
        placeholder_contract.save(
            update_fields=['manual_assignment_only', 'night_settings', 'updated_at']
        )

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            data={
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'currently_viewed_run_id': source_run.id,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        completed_run = version.optimizer_runs.exclude(id=source_run.id).get()
        placeholder_rows = list(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=completed_run, physician=placeholder,
            ).values_list(
                'shift_instance_id', 'assignment_source', 'is_locked'
            )
        )
        self.assertEqual(placeholder_rows, [(
            overnight_instance.id,
            ScheduleShiftAssignment.AssignmentSource.MANUAL,
            True,
        )])
        self.assertEqual(
            completed_run.optimizer_debug[
                'manual_only_optimizer_source_rows_dropped'
            ],
            1,
        )
        self.assertEqual(
            completed_run.optimizer_debug[
                'manual_only_request_assignments_seeded'
            ],
            1,
        )
        self.assertEqual(
            completed_run.optimizer_debug[
                'manual_only_request_assignments_already_present'
            ],
            1,
        )
        self.assertEqual(completed_run.optimizer_debug['score_audit']['warnings'], [])
        self.assertEqual(
            completed_run.optimizer_debug['score_audit']['night_rows_total'],
            completed_run.optimizer_debug['score_audit']['night_score'],
        )
        self.assertNotIn(
            placeholder.id,
            {
                row['physician_id']
                for row in completed_run.optimizer_debug['night_violations']
            },
        )

    def test_background_optimizer_can_be_left_and_reconnected(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 9876}, format='json',
        )

        self.assertEqual(response.status_code, 202)
        run = OptimizerRun.objects.get(id=response.json()['id'])
        self.assertEqual(run.status, OptimizerRun.Status.RUNNING)
        control = OptimizerControl.objects.get(optimizer_run=run)
        self.assertIsNone(control.started_at)
        context = self.client.get(f'/api/schedule-blocks/{self.block.id}/build/').json()
        self.assertTrue(any(row['id'] == run.id and row['status'] == 'RUNNING' for row in context['optimizer_runs']))
        running_row = next(row for row in context['optimizer_runs'] if row['id'] == run.id)
        self.assertIsNone(running_row['started_at'])
        self.assertEqual(running_row['created_by_name'], 'Build Scheduler')
        control.started_at = timezone.now()
        control.live_best_score = Decimal('12345.50')
        control.progress_updated_at = timezone.now()
        control.save(update_fields=[
            'started_at', 'live_best_score', 'progress_updated_at',
        ])
        compact_status = self.client.get(f'/api/optimizer-runs/{run.id}/?compact=1')
        self.assertEqual(compact_status.status_code, 200)
        self.assertEqual(compact_status.json()['status'], 'RUNNING')
        self.assertEqual(compact_status.json()['created_by_name'], 'Build Scheduler')
        self.assertIsNotNone(compact_status.json()['started_at'])
        self.assertEqual(compact_status.json()['live_best_score'], 12345.5)
        self.assertNotIn('optimizer_summary', compact_status.json())

        from apps.scheduling.management.commands.run_optimizer_worker import (
            Command as OptimizerWorkerCommand,
        )
        with patch(
            'apps.scheduling.management.commands.'
            'run_optimizer_worker.close_old_connections',
        ):
            OptimizerWorkerCommand._store_live_best_score(
                control.pk, Decimal('13000'),
            )
            control.refresh_from_db()
            self.assertEqual(control.live_best_score, Decimal('12345.50'))
            OptimizerWorkerCommand._store_live_best_score(
                control.pk, Decimal('12000'),
            )
        control.refresh_from_db()
        self.assertEqual(control.live_best_score, Decimal('12000.00'))

        stopped = self.client.post(
            f'/api/schedule-versions/{version.id}/stop-optimizer/',
            data={'optimizer_run_id': run.id}, format='json',
        )
        self.assertEqual(stopped.status_code, 200)
        control.refresh_from_db()
        self.assertTrue(control.stop_requested)

    def test_background_optimizer_stores_admin_selected_runtime(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'seed': 9877,
                'max_runtime_minutes': 45,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 202)
        run = OptimizerRun.objects.get(id=response.json()['id'])
        self.assertEqual(run.max_runtime_seconds, 45 * 60)
        self.assertEqual(response.json()['max_runtime_seconds'], 45 * 60)

    def test_background_optimizer_defaults_runtime_to_120_minutes(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 9878},
            format='json',
        )

        self.assertEqual(response.status_code, 202)
        run = OptimizerRun.objects.get(id=response.json()['id'])
        self.assertEqual(run.max_runtime_seconds, 120 * 60)
        self.assertEqual(response.json()['max_runtime_seconds'], 120 * 60)

    def test_background_optimizer_stores_distribution_focus(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'seed': 9879,
                'optimization_focus': OptimizerRun.OptimizationFocus.DISTRIBUTION,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 202)
        run = OptimizerRun.objects.get(id=response.json()['id'])
        self.assertEqual(
            run.optimization_focus,
            OptimizerRun.OptimizationFocus.DISTRIBUTION,
        )
        self.assertEqual(
            response.json()['optimization_focus'],
            OptimizerRun.OptimizationFocus.DISTRIBUTION,
        )

    def test_background_optimizer_rejects_unknown_optimization_focus(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'seed': 9880,
                'optimization_focus': 'PENALTY_ONLY',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('optimization_focus', response.json())
        self.assertFalse(
            OptimizerRun.objects.filter(schedule_version=version).exists(),
        )

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=6)
    def test_v3_fresh_fill_restarts_from_first_legal_schedule_with_unavoidable_fixed_request(self):
        from .optimizer_v3.runner import load_context, run_v3

        version = self._create_build_version()
        day = self.block.start_date
        doctor = self._create_assignment_physician('fresh@example.com', 'Fresh Fill', [self.facility])
        locked = self._create_shift_instance(version, self.day_template, day)
        available = self._create_shift_instance(version, self.day_template, day + timedelta(days=1))
        source = OptimizerRun.objects.create(schedule_version=version, run_number=1, run_kind='COPY', status='COMPLETED')
        for shift in (locked, available):
            ScheduleShiftAssignment.objects.create(shift_instance=shift, physician=doctor, optimizer_run=source,
                assignment_source='MANUAL' if shift == locked else 'OPTIMIZER', is_locked=shift == locked)
        ScheduleRequest.objects.create(schedule_block=self.block, physician=doctor, date=available.date,
            request_type='DAY_OFF', weight='FIXED')
        contract = ContractUserAssignment.objects.get(domain=self.domain, physician=doctor).contract
        contract.request_settings = {'weight_fixed': 50000}
        contract.save(update_fields=['request_settings'])
        ctx, locks, _ = load_context(version, source, 'FRESH_FILL')
        self.assertEqual(ctx[2], {locked.pk: [doctor.pk], available.pk: []})
        self.assertEqual(locks, {(locked.pk, doctor.pk)})
        response = self.client.post(f'/api/schedule-versions/{version.pk}/run-optimizer/', {
            'background': True, 'optimizer_engine': 'V3', 'start_mode': 'FRESH_FILL',
            'currently_viewed_run_id': source.pk, 'lane_race': True, 'seed': 125,
        }, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        control = OptimizerControl.objects.filter(source_run=source).first()
        control.started_at = timezone.now()
        control.save(update_fields=['started_at'])
        with self.assertRaises(InterruptedError):
            run_v3(control, lambda: False, Mock(side_effect=InterruptedError('restart')))
        run = control.optimizer_run
        run.refresh_from_db()
        initial = run.initial_score
        self.assertGreaterEqual(initial, 50000)
        self.assertFalse(ScheduleShiftAssignment.objects.filter(optimizer_run=run).exists())
        run_v3(control, lambda: True, Mock())
        run.refresh_from_db()
        self.assertEqual((run.initial_score, run.final_score, run.completion_score), (initial, initial, initial))
        self.assertEqual(run.optimizer_summary['assignments_made'], 2)
        self.assertGreaterEqual(run.optimizer_summary['iterations_run'], 1)
        self.assertEqual(run.optimizer_summary['improvement_count'], 0)
        self.assertIsNone(run.started_from_run_id)
        self.assertEqual(set(assignments_for_viewed_run(version, run).values_list('shift_instance_id', 'is_locked')),
                         {(locked.pk, True), (available.pk, False)})

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=6)
    def test_v3_ordinary_vacancy_keeps_source_score_even_when_filling_costs_more(self):
        from .optimizer import build_violation_report
        from .optimizer_v3.runner import run_v3

        version = self._create_build_version()
        doctor = self._create_assignment_physician('fill@example.com', 'Eligible Physician', [self.facility])
        shift = self._create_shift_instance(version, self.day_template, self.block.start_date)
        contract = ContractUserAssignment.objects.get(domain=self.domain, physician=doctor).contract
        contract.request_settings = {'weight_medium': 4000}
        contract.save(update_fields=['request_settings'])
        ScheduleRequest.objects.create(schedule_block=self.block, physician=doctor, date=shift.date,
                                       request_type='DAY_OFF', weight='MEDIUM')
        source = OptimizerRun.objects.create(schedule_version=version, run_number=1, run_kind='COPY', status='COMPLETED')
        initial = build_violation_report(version, source)
        response = self.client.post(f'/api/schedule-versions/{version.pk}/run-optimizer/', {
            'background': True, 'optimizer_engine': 'V3', 'start_mode': 'CURRENT_SCHEDULE',
            'source_run_id': source.pk, 'lane_race': True, 'seed': 101,
        }, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        control = OptimizerControl.objects.filter(source_run=source).first()
        control.started_at = timezone.now()
        control.save(update_fields=['started_at'])
        stop = []
        run_v3(control, lambda: bool(stop), lambda *args, **kwargs: stop.append(True))
        run = OptimizerRun.objects.get(pk=control.optimizer_run_id)
        self.assertEqual(run.initial_score, initial['total_score'])
        self.assertEqual(run.optimizer_summary['initial_score_breakdown'], initial['score_breakdown'])
        self.assertEqual(run.final_score, build_violation_report(version, run)['total_score'])
        self.assertGreater(run.final_score, run.initial_score)
        self.assertEqual(run.optimizer_summary['first_complete_score'], run.final_score)
        self.assertFalse(assignments_for_viewed_run(version, source).exists())
        self.assertEqual(assignments_for_viewed_run(version, run).get().physician_id, doctor.pk)

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=6)
    def test_v3_rebuilds_movable_assignment_after_eligibility_change(self):
        from .optimizer import build_violation_report
        from .optimizer_v3.runner import run_v3

        version = self._create_build_version()
        former = self._create_assignment_physician('former@example.com', 'Former Clinician', [self.facility])
        current = self._create_assignment_physician('current@example.com', 'Current Clinician', [self.facility])
        shift = self._create_shift_instance(version, self.day_template, self.block.start_date)
        source = OptimizerRun.objects.create(schedule_version=version, run_number=1, run_kind='COPY', status='COMPLETED')
        ScheduleShiftAssignment.objects.create(optimizer_run=source, shift_instance=shift, physician=former,
                                               assignment_source='OPTIMIZER')
        former.active = False
        former.save(update_fields=['active'])
        original = build_violation_report(version, source)
        self.assertGreater(original['score_breakdown']['invalid_assignment_score'], 0)
        response = self.client.post(f'/api/schedule-versions/{version.pk}/run-optimizer/', {
            'background': True, 'optimizer_engine': 'V3', 'start_mode': 'CURRENT_SCHEDULE',
            'source_run_id': source.pk, 'lane_race': True, 'seed': 101,
        }, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        control = OptimizerControl.objects.filter(source_run=source).first()
        control.started_at = timezone.now()
        control.save(update_fields=['started_at'])
        stop = []
        run_v3(control, lambda: bool(stop), lambda *args, **kwargs: stop.append(True))
        run = OptimizerRun.objects.get(pk=control.optimizer_run_id)
        self.assertEqual(run.initial_score, original['total_score'])
        self.assertEqual(run.score_breakdown['invalid_assignment_score'], 0)
        self.assertEqual(assignments_for_viewed_run(version, run).get().physician_id, current.pk)
        self.assertEqual(assignments_for_viewed_run(version, source).get().physician_id, former.pk)

    def test_v3_first_fresh_fill_seeds_manual_only_request_without_writing_live_assignments(self):
        from .optimizer_v3.runner import launch_digest, load_context

        version = self._create_build_version()
        doctor = self._create_assignment_physician('night@example.com', 'Night Physician', [self.facility])
        contract = ContractUserAssignment.objects.get(domain=self.domain, physician=doctor).contract
        contract.manual_assignment_only = True
        contract.save(update_fields=['manual_assignment_only'])
        shift = self._create_shift_instance(version, self.overnight_template, self.block.start_date)
        request = ScheduleRequest.objects.create(schedule_block=self.block, physician=doctor,
            date=shift.date, request_type='SHIFT_ON', weight='HIGH')
        request.shift_templates.add(self.overnight_template)
        signature = launch_digest(version, None, 'FRESH_FILL')
        ctx, locks, manual = load_context(version, None, 'FRESH_FILL')
        self.assertEqual(ctx[2], {shift.pk: [doctor.pk]})
        self.assertEqual(locks, {(shift.pk, doctor.pk)})
        self.assertEqual(manual, locks)
        self.assertFalse(ScheduleShiftAssignment.objects.filter(shift_instance=shift).exists())
        self.assertEqual(signature, launch_digest(version, None, 'FRESH_FILL'))

    def test_v3_fresh_fill_returns_legal_seat_when_two_high_requests_need_it(self):
        from .optimizer_v3.challenger import Challenger
        from .optimizer_v3.runner import load_context

        version = self._create_build_version()
        physicians = [self._create_assignment_physician(f'{name}@example.com', name, [self.facility])
                      for name in ('First', 'Second')]
        shift = self._create_shift_instance(version, self.day_template, self.block.start_date)
        for physician in physicians:
            ScheduleRequest.objects.create(schedule_block=self.block, physician=physician, date=shift.date,
                                           request_type='DAY_ON', weight='HIGH')
        ctx, locks, _ = load_context(version, None, 'FRESH_FILL')
        engine = Challenger(ctx, locks, 125)
        state, _, _ = engine.daily(shift.date, {}, True, 1)
        self.assertEqual(len(state[shift.pk]), 1)
        self.assertIn(state[shift.pk][0], {p.pk for p in physicians})
        self.assertEqual(engine.authoritative(state)['request_violations'], 1)
        self.assertEqual(ScheduleRequest.objects.filter(schedule_block=self.block, weight='HIGH').count(), 2)

    def test_v3_original_snapshot_and_constant_repair_cost(self):
        from ortools.sat.python import cp_model
        from .optimizer_v3.challenger import Challenger
        from .optimizer_v3.runner import load_context

        version = self._create_build_version()
        day = self.block.start_date
        doctor = self._create_assignment_physician('snapshot@example.com', 'Snapshot', [self.facility])
        locked = self._create_shift_instance(version, self.day_template, day)
        vacant = self._create_shift_instance(version, self.day_template, day + timedelta(days=1))
        version.original_published_snapshot = {'assignments': [{
            'shift_instance_id': locked.pk, 'physician_id': doctor.pk, 'is_locked': True, 'assignment_source': 'MANUAL',
        }], 'locked_open_shift_instance_ids': [vacant.pk]}
        version.save(update_fields=['original_published_snapshot'])
        ctx, locks, _ = load_context(version, None, 'ORIGINAL_PUBLISHED_SCHEDULE')
        engine = Challenger(ctx, locks, 125, {})
        engine.price(1, 4000.25)
        engine.prepare()
        solver = cp_model.CpSolver()
        self.assertEqual(solver.solve(engine.model), cp_model.OPTIMAL)
        self.assertEqual(solver.objective_value, 4000.25)
        self.assertEqual(engine.authoritative(ctx[2])['breakdown']['coverage_score'], 1000)
        self.assertEqual(locks, {(locked.pk, doctor.pk)})
        vacant.refresh_from_db()
        self.assertEqual(vacant.required_staffing, 1)

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=6)
    def test_local_v3_continuation_preserves_checkpoint_and_reopens_locked_assignments(self):
        from .optimizer_v3 import REVISION, RUN_KIND
        from .optimizer_v3.runner import run_v3

        version = self._create_build_version()
        doctor = self._create_assignment_physician('v3@example.com', 'Trial Physician', [self.facility])
        shift = self._create_shift_instance(version, self.day_template, self.block.start_date)
        source = OptimizerRun.objects.create(
            schedule_version=version, run_number=1, run_kind='BENCHMARK', status='COMPLETED',
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=shift, physician=doctor, optimizer_run=source,
            assignment_source='MANUAL', is_locked=True,
        )
        endpoint = f'/api/schedule-versions/{version.id}/run-optimizer/'
        data = dict(background=True, optimizer_engine='V3', start_mode='CURRENT_SCHEDULE',
                    source_run_id=source.pk, lane_race=True, seed=125)
        with self.settings(ATLAS_DEFAULT_OPTIMIZER_ENGINE='V2'):
            self.assertEqual(self.client.post(endpoint, data, format='json').status_code, 400)
        response = self.client.post(endpoint, data, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        lanes = OptimizerControl.objects.filter(source_run=source).order_by('optimizer_run__lane_index')
        self.assertEqual(lanes.count(), 6)
        control = lanes.first()
        self.assertEqual((control.optimizer_run.run_kind, control.optimizer_run.optimizer_revision), (RUN_KIND, REVISION))
        control.started_at = timezone.now()
        control.save(update_fields=['started_at'])
        with self.assertRaisesRegex(InterruptedError, 'test worker restart'):
            run_v3(control, lambda: False, Mock(side_effect=InterruptedError('test worker restart')))
        run = control.optimizer_run
        run.refresh_from_db()
        self.assertEqual(run.optimizer_debug['v3_checkpoint']['pairs'], [[shift.pk, doctor.pk]])
        self.assertFalse(ScheduleShiftAssignment.objects.filter(optimizer_run=run).exists())
        run_v3(control, lambda: True, Mock())
        run.refresh_from_db()
        self.assertEqual(run.status, OptimizerRun.Status.COMPLETED)
        self.assertEqual(run.optimizer_summary['restart_count'], 1)
        self.assertEqual(run.final_score, run.completion_score)
        self.assertEqual(run.score_breakdown, run.completion_score_breakdown)
        for result in (source, run):
            rows = assignments_for_viewed_run(version, result)
            self.assertEqual(list(rows.values_list('shift_instance_id', 'physician_id', 'is_locked')),
                             [(shift.pk, doctor.pk, True)])

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=6)
    def test_v3_worker_retains_checkpoint_and_retries_only_the_deadlocked_save(self):
        from django.db import OperationalError
        from psycopg.errors import DeadlockDetected
        from .management.commands.run_optimizer_worker import Command
        from .optimizer_v3 import runner

        version = self._create_build_version()
        doctor = self._create_assignment_physician('retry@example.com', 'Save Retry', [self.facility])
        shift = self._create_shift_instance(version, self.day_template, self.block.start_date)
        source = OptimizerRun.objects.create(
            schedule_version=version, run_number=1, run_kind='BENCHMARK', status='COMPLETED',
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=shift, physician=doctor, optimizer_run=source, assignment_source='MANUAL', is_locked=True,
        )
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            dict(background=True, optimizer_engine='V3', start_mode='CURRENT_SCHEDULE',
                 source_run_id=source.pk, lane_race=True, seed=481),
            format='json',
        )
        self.assertEqual(response.status_code, 202)
        control = OptimizerControl.objects.filter(source_run=source).order_by('optimizer_run__lane_index').first()
        control.started_at = timezone.now()
        control.stop_requested = True
        control.save(update_fields=['started_at', 'stop_requested'])
        run = control.optimizer_run
        rows = ScheduleShiftAssignment.objects.filter(optimizer_run=run)

        def deadlock_after_insert(version, lane):
            self.assertEqual(lane.pk, run.pk)
            self.assertEqual(rows.count(), 1)
            raise OperationalError('final save deadlock') from DeadlockDetected()

        with patch.object(runner.official, 'recalculate_schedule_version_score', side_effect=deadlock_after_insert):
            Command()._run_control(control.pk)
        run.refresh_from_db()
        self.assertEqual(run.status, OptimizerRun.Status.RUNNING)
        self.assertTrue(OptimizerControl.objects.filter(pk=control.pk).exists())
        self.assertFalse(rows.exists())
        checkpoint = run.optimizer_debug['v3_checkpoint']
        self.assertEqual(checkpoint['pairs'], [[shift.pk, doctor.pk]])
        finish = run.optimizer_debug['v3_pending_save']

        with patch.object(runner.Adaptive, 'run') as search:
            Command()._run_control(control.pk)
        search.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, OptimizerRun.Status.COMPLETED)
        self.assertFalse(OptimizerControl.objects.filter(pk=control.pk).exists())
        self.assertEqual(list(rows.values_list('shift_instance_id', 'physician_id', 'is_locked')),
                         [(shift.pk, doctor.pk, True)])
        self.assertEqual(run.completion_score, Decimal(checkpoint['rank'][0]))
        self.assertEqual(run.optimizer_summary['runtime_seconds'], finish['runtime_seconds'])
        self.assertEqual(run.optimizer_summary['stopped_reason'], finish['stopped_reason'])

    @override_settings(
        ATLAS_V2_ENABLED=True, ATLAS_LEGACY_V1_LAUNCH_ENABLED=False,
        OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=6,
    )
    def test_build_launch_uses_configured_default_or_explicit_engine_for_all_lanes(self):
        from django.db import transaction

        version = self._create_build_version()
        self._create_shift_instance(version, self.day_template, self.block.start_date)
        endpoint = f'/api/schedule-versions/{version.pk}/run-optimizer/'
        for default, choice, expected_kind in [
            ('V3', None, 'OPTIMIZER_V3'),
            ('V3', 'V2', 'OPTIMIZER_V2'),
            ('V2', None, 'OPTIMIZER_V2'),
        ]:
            with (
                self.subTest(default=default, choice=choice),
                self.settings(ATLAS_DEFAULT_OPTIMIZER_ENGINE=default),
                transaction.atomic(),
            ):
                data = {'background': True, 'lane_race': True}
                if choice is not None:
                    data['optimizer_engine'] = choice
                response = self.client.post(endpoint, data, format='json')
                self.assertEqual(response.status_code, 202, response.data)
                lanes = OptimizerRun.objects.filter(telemetry_group_id=response.data['telemetry_group_id'])
                self.assertEqual(list(lanes.values_list('run_kind', flat=True)), [expected_kind] * 6)
                transaction.set_rollback(True)

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=6)
    def test_lane_race_queues_six_independent_runs_from_one_source(self):
        version = self._create_build_version()
        source = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('1000'),
            is_active=True,
        )

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'lane_race': True,
                'seed': 2200,
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'source_run_id': source.id,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 202)
        payload = response.json()
        self.assertEqual(len(payload['optimizer_runs']), 6)
        lanes = list(
            OptimizerRun.objects.filter(
                schedule_version=version,
                telemetry_group_id=payload['telemetry_group_id'],
            ).order_by('run_number')
        )
        self.assertEqual([lane.run_number for lane in lanes], [2, 3, 4, 5, 6, 7])
        self.assertEqual([lane.seed for lane in lanes], [2200, 2201, 2202, 2203, 2204, 2205])
        self.assertTrue(all(lane.is_internal_lane for lane in lanes))
        self.assertEqual([lane.lane_index for lane in lanes], [1, 2, 3, 4, 5, 6])
        self.assertTrue(all(lane.started_from_run_id == source.id for lane in lanes))
        self.assertEqual(
            OptimizerControl.objects.filter(optimizer_run__in=lanes).count(),
            6,
        )

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=6)
    def test_lane_race_requires_all_six_slots(self):
        version = self._create_build_version()
        OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
        )

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'lane_race': True},
            format='json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()['detail'],
            'Another optimizer search is already in progress.',
        )
        self.assertEqual(
            OptimizerRun.objects.filter(schedule_version=version).count(),
            1,
        )

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=2)
    def test_background_optimizer_accepts_two_independent_runs_and_rejects_third(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        first = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 1101, 'start_mode': 'FRESH_FILL'},
            format='json',
        )
        second = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 1102, 'start_mode': 'FRESH_FILL'},
            format='json',
        )
        third = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 1103, 'start_mode': 'FRESH_FILL'},
            format='json',
        )

        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 202)
        self.assertEqual(third.status_code, 409)
        self.assertEqual(third.json()['optimizer_concurrency_limit'], 2)
        self.assertEqual(
            list(
                OptimizerRun.objects.filter(schedule_version=version)
                .order_by('run_number')
                .values_list('run_number', 'seed')
            ),
            [(1, 1101), (2, 1102)],
        )
        self.assertEqual(
            OptimizerControl.objects.filter(schedule_version=version).count(),
            2,
        )

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=2)
    def test_parallel_runs_can_use_two_different_completed_source_runs(self):
        version = self._create_build_version()
        first_source = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('1000'),
            is_active=True,
        )
        second_source = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('900'),
        )

        first = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'source_run_id': first_source.id,
                'currently_viewed_run_id': second_source.id,
                'seed': 2101,
            },
            format='json',
        )
        second = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'source_run_id': second_source.id,
                'currently_viewed_run_id': first_source.id,
                'seed': 2102,
            },
            format='json',
        )

        self.assertEqual(first.status_code, 202)
        self.assertEqual(second.status_code, 202)
        first_run = OptimizerRun.objects.get(id=first.json()['id'])
        second_run = OptimizerRun.objects.get(id=second.json()['id'])
        self.assertEqual(first_run.started_from_run_id, first_source.id)
        self.assertEqual(second_run.started_from_run_id, second_source.id)
        self.assertEqual(first_run.started_from_run_number, first_source.run_number)
        self.assertEqual(second_run.started_from_run_number, second_source.run_number)
        self.assertIsNone(first_run.initial_score)
        self.assertIsNone(second_run.initial_score)
        self.assertEqual(
            list(
                OptimizerControl.objects.filter(optimizer_run__in=[first_run, second_run])
                .order_by('optimizer_run__run_number')
                .values_list('source_run_id', flat=True)
            ),
            [first_source.id, second_source.id],
        )

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=2)
    def test_parallel_run_number_is_assigned_when_submitted_not_completed(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        first = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 1201}, format='json',
        )
        second = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 1202}, format='json',
        )
        first_run = OptimizerRun.objects.get(id=first.json()['id'])
        second_run = OptimizerRun.objects.get(id=second.json()['id'])

        second_run.status = OptimizerRun.Status.COMPLETED
        second_run.save(update_fields=['status'])
        first_run.status = OptimizerRun.Status.COMPLETED
        first_run.save(update_fields=['status'])

        first_run.refresh_from_db()
        second_run.refresh_from_db()
        self.assertEqual(first_run.run_number, 1)
        self.assertEqual(second_run.run_number, 2)
        self.assertLess(first_run.created_at, second_run.created_at)

    @override_settings(OPTIMIZER_MAX_CONCURRENT_RUNS_PER_VERSION=2)
    def test_two_workers_claim_distinct_parallel_controls(self):
        from apps.scheduling.management.commands.run_optimizer_worker import Command

        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for seed in (1301, 1302):
            response = self.client.post(
                f'/api/schedule-versions/{version.id}/run-optimizer/',
                data={'background': True, 'seed': seed}, format='json',
            )
            self.assertEqual(response.status_code, 202)

        worker_one_control_id = Command()._claim_next()
        worker_two_control_id = Command()._claim_next()

        self.assertIsNotNone(worker_one_control_id)
        self.assertIsNotNone(worker_two_control_id)
        self.assertNotEqual(worker_one_control_id, worker_two_control_id)
        self.assertEqual(
            OptimizerControl.objects.filter(started_at__isnull=False).count(),
            2,
        )

        Command()._release_control_lock(worker_one_control_id)
        Command()._release_control_lock(worker_two_control_id)

    def test_parallel_worker_supervisor_starts_one_process_per_queued_job(self):
        from apps.scheduling.management.commands.run_optimizer_worker import Command

        children = []

        def start_child(*_args, **_kwargs):
            child = Mock()
            child.pid = 1000 + len(children)
            child.poll.return_value = 0
            children.append(child)
            return child

        options = {
            'once': True,
            'poll_seconds': 0.1,
            'parallel_workers': 6,
            'job_timeout_seconds': None,
        }
        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'OptimizerControl.objects.filter',
        ) as controls, patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'subprocess.Popen',
            side_effect=start_child,
        ) as popen, patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'time.sleep',
        ):
            controls.return_value.count.side_effect = [2, 0]
            Command()._run_parallel_supervisor(options)

        self.assertEqual(popen.call_count, 2)
        for call in popen.call_args_list:
            command = call.args[0]
            self.assertIn('--once', command)
            self.assertNotIn('--parallel-workers', command)

    def test_parallel_worker_supervisor_never_exceeds_configured_ceiling(self):
        from apps.scheduling.management.commands.run_optimizer_worker import Command

        children = []

        def start_child(*_args, **_kwargs):
            child = Mock()
            child.pid = 2000 + len(children)
            child.poll.return_value = 0
            children.append(child)
            return child

        options = {
            'once': True,
            'poll_seconds': 0.1,
            'parallel_workers': 3,
            'job_timeout_seconds': None,
        }
        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'OptimizerControl.objects.filter',
        ) as controls, patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'subprocess.Popen',
            side_effect=start_child,
        ) as popen, patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'time.sleep',
        ):
            controls.return_value.count.side_effect = [8, 0]
            Command()._run_parallel_supervisor(options)

        self.assertEqual(popen.call_count, 3)

    def test_worker_reclaims_started_control_after_owner_lock_is_released(self):
        from apps.scheduling.management.commands.run_optimizer_worker import Command

        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 1303}, format='json',
        )
        control = OptimizerControl.objects.get(
            optimizer_run_id=response.json()['id'],
        )
        first_worker = Command()
        claimed_id = first_worker._claim_next()
        self.assertEqual(claimed_id, control.pk)

        self.assertIsNone(Command()._claim_next())
        first_worker._release_control_lock(claimed_id)

        reclaimed_id = Command()._claim_next()
        self.assertEqual(reclaimed_id, control.pk)
        Command()._release_control_lock(reclaimed_id)

    def test_background_optimizer_rejects_runtime_outside_admin_range(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'max_runtime_minutes': 241},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('max_runtime_minutes', response.json())
        self.assertFalse(
            OptimizerRun.objects.filter(schedule_version=version).exists(),
        )

    def test_background_worker_completes_queued_optimizer_job(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'seed': 4321,
                'optimization_focus': OptimizerRun.OptimizationFocus.DISTRIBUTION,
            },
            format='json',
        )
        run = OptimizerRun.objects.get(id=response.json()['id'])

        def complete_job(_version, **kwargs):
            queued_run = kwargs['optimizer_run']
            queued_run.status = OptimizerRun.Status.COMPLETED
            queued_run.final_score = 0
            queued_run.is_active = True
            queued_run.save(update_fields=['status', 'final_score', 'is_active'])
            return {'optimizer_run_id': queued_run.id, 'final_score': 0}

        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.optimize_schedule_version',
            side_effect=complete_job,
        ) as optimize:
            call_command('run_optimizer_worker', '--once')

        run.refresh_from_db()
        self.assertEqual(run.status, OptimizerRun.Status.COMPLETED)
        self.assertTrue(run.is_active)
        self.assertFalse(OptimizerControl.objects.filter(optimizer_run=run).exists())
        optimize.assert_called_once()
        self.assertEqual(optimize.call_args.kwargs['max_runtime_seconds'], 120 * 60)
        self.assertEqual(
            optimize.call_args.kwargs['optimization_focus'],
            OptimizerRun.OptimizationFocus.DISTRIBUTION,
        )

    def test_background_worker_cooperative_stop_respects_recorded_runtime(self):
        from apps.scheduling.management.commands.run_optimizer_worker import Command

        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 4325}, format='json',
        )
        run = OptimizerRun.objects.get(id=response.json()['id'])
        run.run_kind = 'OPTIMIZER'
        run.max_runtime_seconds = 1
        run.save(update_fields=['run_kind', 'max_runtime_seconds'])
        control = OptimizerControl.objects.get(optimizer_run=run)
        control.started_at = timezone.now() - timedelta(seconds=2)
        control.save(update_fields=['started_at'])
        deadline_observed = []

        def complete_after_deadline(_version, **kwargs):
            deadline_observed.append(kwargs['stop_requested']())
            queued_run = kwargs['optimizer_run']
            queued_run.status = OptimizerRun.Status.COMPLETED
            queued_run.final_score = 0
            queued_run.save(update_fields=['status', 'final_score'])

        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'optimize_schedule_version',
            side_effect=complete_after_deadline,
        ):
            Command()._run_control(control.pk)

        self.assertEqual(deadline_observed, [True])
        self.assertFalse(OptimizerControl.objects.filter(pk=control.pk).exists())

    def test_background_worker_deadline_uses_wall_clock_after_host_sleep(self):
        from apps.scheduling.management.commands.run_optimizer_worker import Command

        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 4326}, format='json',
        )
        run = OptimizerRun.objects.get(id=response.json()['id'])
        run.run_kind = 'OPTIMIZER'
        run.max_runtime_seconds = 60
        run.save(update_fields=['run_kind', 'max_runtime_seconds'])
        control = OptimizerControl.objects.get(optimizer_run=run)
        control.started_at = timezone.now()
        control.save(update_fields=['started_at'])
        deadline_observed = []

        def complete_after_host_sleep(_version, **kwargs):
            with patch(
                'apps.scheduling.management.commands.run_optimizer_worker.'
                'timezone.now',
                return_value=control.started_at + timedelta(seconds=61),
            ):
                deadline_observed.append(kwargs['stop_requested']())
            queued_run = kwargs['optimizer_run']
            queued_run.status = OptimizerRun.Status.COMPLETED
            queued_run.final_score = 0
            queued_run.save(update_fields=['status', 'final_score'])

        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'optimize_schedule_version',
            side_effect=complete_after_host_sleep,
        ):
            Command()._run_control(control.pk)

        self.assertEqual(deadline_observed, [True])
        self.assertFalse(OptimizerControl.objects.filter(pk=control.pk).exists())

    @override_settings(
        ATLAS_V2_ENABLED=True,
        ATLAS_LEGACY_V1_LAUNCH_ENABLED=False,
    )
    def test_production_optimizer_rejects_new_v1_runs(self):
        version = self._create_build_version()

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'optimizer_engine': 'V1',
                'start_mode': 'FRESH_FILL',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('historical', response.json()['optimizer_engine'])
        self.assertFalse(
            OptimizerRun.objects.filter(schedule_version=version).exists(),
        )

    @override_settings(
        ATLAS_V2_ENABLED=True,
        ATLAS_LEGACY_V1_LAUNCH_ENABLED=False,
        ATLAS_OPTIMIZER_REVISION='v2.stable.2026-10-17',
        ATLAS_SCORING_REVISION='score.test.1',
    )
    def test_production_optimizer_defaults_new_runs_to_six_pinned_v3_lanes(self):
        from .optimizer_v3 import REVISION, RUN_KIND

        version = self._create_build_version()

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'start_mode': 'FRESH_FILL',
            },
            format='json',
        )

        self.assertEqual(response.status_code, 202)
        lanes = OptimizerRun.objects.filter(telemetry_group_id=response.data['telemetry_group_id'])
        self.assertEqual(lanes.count(), 6)
        for lane in lanes:
            self.assertEqual((lane.run_kind, lane.optimizer_revision, lane.scoring_revision),
                             (RUN_KIND, REVISION, 'score.test.1'))
            self.assertTrue(lane.optimizer_commit)
            self.assertTrue(lane.configuration_digest)

    @override_settings(
        ATLAS_V2_ENABLED=True,
        ATLAS_LEGACY_V1_LAUNCH_ENABLED=False,
        ATLAS_OPTIMIZER_REVISION='v2.unapproved',
    )
    def test_production_optimizer_fails_closed_for_unknown_revision(self):
        version = self._create_build_version()

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'start_mode': 'FRESH_FILL', 'optimizer_engine': 'V2'},
            format='json',
        )

        self.assertEqual(response.status_code, 503)
        self.assertIn('not supported', response.json()['optimizer_engine'])
        self.assertFalse(
            OptimizerRun.objects.filter(schedule_version=version).exists(),
        )

    @override_settings(
        ATLAS_V2_ENABLED=True,
        ATLAS_LEGACY_V1_LAUNCH_ENABLED=False,
    )
    def test_historical_v1_run_remains_visible_when_launch_is_disabled(self):
        version = self._create_build_version()
        historical_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='OPTIMIZER',
            final_score=100,
        )

        response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/'
            f'?version_id={version.id}&optimizer_run_id={historical_run.id}'
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            payload['selected_optimizer_run']['id'], historical_run.id,
        )
        self.assertTrue(any(
            row['id'] == historical_run.id
            for row in payload['optimizer_runs']
        ))

    @override_settings(ATLAS_V2_ENABLED=True)
    def test_background_atlas_v2_test_supports_fresh_fill_and_previous_run(self):
        version = self._create_build_version()
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=100,
        )

        fresh_fill_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'optimizer_engine': 'V2',
                'start_mode': 'FRESH_FILL',
            },
            format='json',
        )
        self.assertEqual(fresh_fill_response.status_code, 202)
        fresh_fill_run = OptimizerRun.objects.get(
            id=fresh_fill_response.json()['id'],
        )
        self.assertEqual(
            fresh_fill_run.start_mode, OptimizerRun.StartMode.FRESH_FILL,
        )
        self.assertIsNone(fresh_fill_run.started_from_run_id)
        self.assertIsNone(fresh_fill_run.initial_score)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'optimizer_engine': 'V2_TEST',
                'start_mode': 'CURRENT_SCHEDULE',
                'source_run_id': source_run.id,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 202)
        queued_run = OptimizerRun.objects.get(id=response.json()['id'])
        self.assertEqual(queued_run.run_kind, 'OPTIMIZER_V2')
        self.assertEqual(queued_run.started_from_run_id, source_run.id)
        self.assertIsNone(queued_run.initial_score)

    def test_atlas_v2_fresh_fill_bootstraps_same_isolated_run(self):
        from apps.scheduling.optimizer_v2_runner import (
            optimize_schedule_version_v2_test,
        )

        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        physician = self._create_assignment_physician(
            'v2.fresh@example.com', 'V2 Fresh', facilities=[self.facility],
        )
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.FRESH_FILL,
            run_kind='OPTIMIZER_V2_TEST',
            max_runtime_seconds=60,
            seed=9182,
        )

        def bootstrap(_version, **kwargs):
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                created_by=self.scheduler_user,
                assignment_source=(
                    ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
                ),
                optimizer_run=kwargs['optimizer_run'],
            )
            return {
                'unfilled_shift_count': 0,
                'final_overlap_violations': 0,
                'final_score': 0,
            }

        published_scores = []

        def return_search(_command_name, **kwargs):
            self.assertEqual(published_scores, [0.0])
            kwargs['stdout'].write(json.dumps({
                'swaps': [],
                'wall_seconds': 0.25,
                'stopped_reason': 'local_optimum',
                'total_evaluations': 1,
                'accepted_transitions': 0,
                'predicted_final_score': 0,
            }))

        with patch(
            'apps.scheduling.initial_schedule.construct_complete_fresh_fill_schedule',
            side_effect=bootstrap,
        ) as build_start, patch(
            'apps.scheduling.optimizer_v2_runner.call_command',
            side_effect=return_search,
        ) as search:
            summary = optimize_schedule_version_v2_test(
                version,
                optimizer_run=v2_run,
                source_run=None,
                created_by=self.scheduler_user,
                progress_callback=lambda score, **_kwargs: (
                    published_scores.append(float(score))
                ),
            )

        v2_run.refresh_from_db()
        self.assertEqual(v2_run.status, OptimizerRun.Status.COMPLETED)
        self.assertEqual(v2_run.start_mode, OptimizerRun.StartMode.FRESH_FILL)
        self.assertIsNone(v2_run.started_from_run_id)
        self.assertEqual(summary['start_mode'], OptimizerRun.StartMode.FRESH_FILL)
        self.assertIsNotNone(summary['fresh_fill_bootstrap'])
        self.assertEqual(
            build_start.call_args.kwargs['optimizer_run'].id,
            v2_run.id,
        )
        self.assertEqual(search.call_args.kwargs['run_id'], v2_run.id)
        self.assertEqual(
            list(
                ScheduleShiftAssignment.objects.filter(optimizer_run=v2_run)
                .values_list('shift_instance_id', 'physician_id')
            ),
            [(instance.id, physician.id)],
        )

    def test_multistart_fresh_fill_selects_and_restores_best_candidate(self):
        from apps.scheduling.optimizer_revisions import (
            MULTISTART_FRESH_FILL_V2_REVISION,
        )
        from apps.scheduling.optimizer_v2_runner import (
            MULTISTART_FRESH_FILL_CANDIDATE_COUNT,
            _construct_multistart_initial_schedule,
            _fresh_fill_candidate_seeds,
        )

        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        ordinary_physician = self._create_assignment_physician(
            'v2.multi.ordinary@example.com',
            'V2 Multi Ordinary',
            facilities=[self.facility],
        )
        best_physician = self._create_assignment_physician(
            'v2.multi.best@example.com',
            'V2 Multi Best',
            facilities=[self.facility],
        )
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.FRESH_FILL,
            run_kind='OPTIMIZER_V2_TEST',
            optimizer_revision=MULTISTART_FRESH_FILL_V2_REVISION,
            max_runtime_seconds=60,
            seed=9186,
        )
        seeds = _fresh_fill_candidate_seeds(
            v2_run.seed, MULTISTART_FRESH_FILL_CANDIDATE_COUNT,
        )
        selected_seed = seeds[5]
        published_scores = []

        def bootstrap(_version, **kwargs):
            physician = (
                best_physician
                if kwargs['seed'] == selected_seed
                else ordinary_physician
            )
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                created_by=self.scheduler_user,
                assignment_source=(
                    ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
                ),
                optimizer_run=kwargs['optimizer_run'],
            )
            return {
                'unfilled_shift_count': 0,
                'final_overlap_violations': 0,
                'final_score': 100 if physician == best_physician else 200,
            }

        def report(_version, **kwargs):
            assignment = ScheduleShiftAssignment.objects.get(
                optimizer_run=kwargs['optimizer_run'],
            )
            best = assignment.physician_id == best_physician.id
            return {
                'total_score': 100 if best else 200,
                'score_breakdown': {
                    'overlap_score': 0,
                    'invalid_assignment_score': 0,
                    'coverage_score': 0,
                },
                'proportionality': {'total': 10 if best else 20},
            }

        with patch(
            'apps.scheduling.optimizer_v2_runner.'
            'construct_complete_initial_schedule',
            side_effect=bootstrap,
        ) as constructor, patch(
            'apps.scheduling.optimizer_v2_runner.build_violation_report',
            side_effect=report,
        ):
            summary = _construct_multistart_initial_schedule(
                version,
                optimizer_run=v2_run,
                created_by=self.scheduler_user,
                progress_callback=published_scores.append,
            )

        self.assertEqual(constructor.call_count, 6)
        self.assertEqual(
            [call.kwargs['seed'] for call in constructor.call_args_list],
            list(seeds),
        )
        self.assertEqual(v2_run.seed, 9186)
        self.assertEqual(
            summary['multi_start']['selected_candidate_index'], 5,
        )
        self.assertEqual(
            summary['multi_start']['selected_seed'], selected_seed,
        )
        self.assertEqual(summary['multi_start']['selected_score'], 100)
        self.assertEqual(published_scores, [Decimal('200'), Decimal('100')])
        self.assertEqual(
            list(
                ScheduleShiftAssignment.objects.filter(optimizer_run=v2_run)
                .values_list('shift_instance_id', 'physician_id')
            ),
            [(instance.id, best_physician.id)],
        )

    def test_candidate_constructor_restores_persisted_search_seed(self):
        from apps.scheduling.optimizer_v1_constructor import (
            construct_complete_fresh_fill_schedule,
        )
        from apps.scheduling.optimizer_revisions import (
            MULTISTART_FRESH_FILL_V2_REVISION,
        )

        version = self._create_build_version()
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.FRESH_FILL,
            run_kind='OPTIMIZER_V2_TEST',
            optimizer_revision=MULTISTART_FRESH_FILL_V2_REVISION,
            max_runtime_seconds=60,
            seed=9186,
        )

        def legacy_constructor(_version, **kwargs):
            OptimizerRun.objects.filter(pk=kwargs['optimizer_run'].pk).update(
                seed=kwargs['seed'],
            )
            return {
                'unfilled_shift_count': 0,
                'final_overlap_violations': 0,
                'final_score': 100,
            }

        with patch(
            'apps.scheduling.optimizer.optimize_schedule_version',
            side_effect=legacy_constructor,
        ) as constructor:
            construct_complete_fresh_fill_schedule(
                version,
                optimizer_run=v2_run,
                seed=4411,
                created_by=self.scheduler_user,
            )

        self.assertEqual(constructor.call_args.kwargs['seed'], 4411)
        v2_run.refresh_from_db()
        self.assertEqual(v2_run.seed, 9186)

    def test_atlas_v2_fresh_fill_real_constructor_handoff(self):
        from apps.scheduling.optimizer_v2_runner import (
            optimize_schedule_version_v2_test,
        )

        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        physician = self._create_assignment_physician(
            'v2.real.fresh@example.com', 'V2 Real Fresh',
            facilities=[self.facility],
        )
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.FRESH_FILL,
            run_kind='OPTIMIZER_V2_TEST',
            max_runtime_seconds=60,
            seed=9183,
        )

        def return_search(_command_name, **kwargs):
            kwargs['stdout'].write(json.dumps({
                'swaps': [],
                'wall_seconds': 0.25,
                'stopped_reason': 'local_optimum',
                'total_evaluations': 1,
                'accepted_transitions': 0,
                'predicted_final_score': 0,
            }))

        with patch(
            'apps.scheduling.optimizer_v2_runner.call_command',
            side_effect=return_search,
        ):
            summary = optimize_schedule_version_v2_test(
                version,
                optimizer_run=v2_run,
                source_run=None,
                created_by=self.scheduler_user,
            )

        v2_run.refresh_from_db()
        self.assertEqual(v2_run.status, OptimizerRun.Status.COMPLETED)
        self.assertEqual(summary['unfilled_shift_count'], 0)
        self.assertEqual(
            list(
                ScheduleShiftAssignment.objects.filter(optimizer_run=v2_run)
                .values_list('shift_instance_id', 'physician_id')
            ),
            [(instance.id, physician.id)],
        )

    def test_atlas_v2_current_schedule_fills_new_shift_before_search(self):
        from apps.scheduling.optimizer import build_violation_report
        from apps.scheduling.optimizer_v2_runner import (
            optimize_schedule_version_v2_test,
        )

        version = self._create_build_version()
        first_instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        second_instance = self._create_shift_instance(
            version,
            self.day_template,
            self.block.start_date + timedelta(days=1),
        )
        first_physician = self._create_assignment_physician(
            'v2.current.first@example.com', 'V2 Current First',
            facilities=[self.facility],
        )
        self._create_assignment_physician(
            'v2.current.second@example.com', 'V2 Current Second',
            facilities=[self.facility],
        )
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            start_mode=OptimizerRun.StartMode.FRESH_FILL,
            run_kind='OPTIMIZER_V2_TEST',
            final_score=1000,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=first_instance,
            physician=first_physician,
            optimizer_run=source_run,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
        )
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            started_from_run=source_run,
            run_kind='OPTIMIZER_V2_TEST',
            max_runtime_seconds=60,
            seed=9185,
        )

        def return_search(_command_name, **kwargs):
            report = build_violation_report(version, optimizer_run=v2_run)
            kwargs['stdout'].write(json.dumps({
                'swaps': [],
                'wall_seconds': 0.25,
                'stopped_reason': 'local_optimum',
                'total_evaluations': 1,
                'accepted_transitions': 0,
                'predicted_final_score': float(report['total_score']),
                'score_checkpoints': [{
                    'accepted_transitions': 0,
                    'score': float(report['total_score']),
                }],
            }))

        with patch(
            'apps.scheduling.optimizer_v2_runner.call_command',
            side_effect=return_search,
        ):
            summary = optimize_schedule_version_v2_test(
                version,
                optimizer_run=v2_run,
                source_run=source_run,
                created_by=self.scheduler_user,
            )

        self.assertEqual(summary['unfilled_shift_count'], 0)
        self.assertIsNotNone(summary['source_completion_bootstrap'])
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=v2_run,
                shift_instance=second_instance,
            ).count(),
            1,
        )

    def test_atlas_v2_completes_zero_score_fixed_manual_schedule_without_search(self):
        from apps.scheduling.optimizer_v2_runner import (
            optimize_schedule_version_v2_test,
        )

        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        physician = self._create_assignment_physician(
            'v2.manual.complete@example.com', 'V2 Manual Complete',
            facilities=[self.facility],
        )
        manual_contract = Contract.objects.get(
            user_assignments__physician=physician,
        )
        manual_contract.manual_assignment_only = True
        manual_contract.save(update_fields=[
            'manual_assignment_only', 'updated_at',
        ])
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.FRESH_FILL,
            run_kind='OPTIMIZER_V2_TEST',
            max_runtime_seconds=60,
            seed=9184,
        )

        def bootstrap(_version, **kwargs):
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                created_by=self.scheduler_user,
                assignment_source=(
                    ScheduleShiftAssignment.AssignmentSource.MANUAL
                ),
                optimizer_run=kwargs['optimizer_run'],
                is_locked=True,
            )
            return {
                'unfilled_shift_count': 0,
                'final_overlap_violations': 0,
                'final_score': 0,
            }

        with patch(
            'apps.scheduling.initial_schedule.construct_complete_fresh_fill_schedule',
            side_effect=bootstrap,
        ), patch(
            'apps.scheduling.optimizer_v2_runner.call_command',
        ) as search:
            summary = optimize_schedule_version_v2_test(
                version,
                optimizer_run=v2_run,
                source_run=None,
                created_by=self.scheduler_user,
            )

        search.assert_not_called()
        v2_run.refresh_from_db()
        self.assertEqual(v2_run.status, OptimizerRun.Status.COMPLETED)
        self.assertEqual(v2_run.final_score, 0)
        self.assertEqual(summary['stopped_reason'], 'complete_fixed_schedule')
        self.assertEqual(summary['unfilled_shift_count'], 0)
        self.assertEqual(v2_run.lineage_fresh_fill_run_number, 1)
        self.assertGreater(v2_run.lineage_cumulative_runtime_seconds, 0)
        self.assertEqual(
            v2_run.lineage_runtime_since_penalty_reduction_seconds,
            v2_run.lineage_cumulative_runtime_seconds,
        )
        self.assertEqual(v2_run.lineage_search_exhaustion_count, 0)

    def test_atlas_v2_completes_zero_score_movable_schedule_without_search(self):
        from apps.scheduling.optimizer_revisions import (
            ZERO_SCORE_STOP_V2_REVISION,
        )
        from apps.scheduling.optimizer_v2_runner import (
            optimize_schedule_version_v2_test,
        )

        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        physician = self._create_assignment_physician(
            'v2.movable.complete@example.com', 'V2 Movable Complete',
            facilities=[self.facility],
        )
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.FRESH_FILL,
            run_kind='OPTIMIZER_V2_TEST',
            optimizer_revision=ZERO_SCORE_STOP_V2_REVISION,
            max_runtime_seconds=60,
            seed=9185,
        )

        def bootstrap(_version, **kwargs):
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                created_by=self.scheduler_user,
                assignment_source=(
                    ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
                ),
                optimizer_run=kwargs['optimizer_run'],
                is_locked=False,
            )
            return {
                'unfilled_shift_count': 0,
                'final_overlap_violations': 0,
                'final_score': 0,
            }

        with patch(
            'apps.scheduling.initial_schedule.construct_complete_fresh_fill_schedule',
            side_effect=bootstrap,
        ), patch(
            'apps.scheduling.optimizer_v2_runner.call_command',
        ) as search:
            summary = optimize_schedule_version_v2_test(
                version,
                optimizer_run=v2_run,
                source_run=None,
                created_by=self.scheduler_user,
            )

        search.assert_not_called()
        v2_run.refresh_from_db()
        self.assertEqual(v2_run.status, OptimizerRun.Status.COMPLETED)
        self.assertEqual(v2_run.final_score, 0)
        self.assertEqual(summary['stopped_reason'], 'score_zero')
        self.assertEqual(summary['iterations_run'], 0)
        self.assertEqual(summary['unfilled_shift_count'], 0)

    @override_settings(ATLAS_V2_ENABLED=False)
    def test_background_atlas_v2_test_is_gated_until_workers_restart(self):
        version = self._create_build_version()
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=100,
        )

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'optimizer_engine': 'V2',
                'start_mode': 'CURRENT_SCHEDULE',
                'source_run_id': source_run.id,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertFalse(
            OptimizerRun.objects.filter(
                schedule_version=version,
                run_kind='OPTIMIZER_V2',
            ).exists()
        )

    @override_settings(ATLAS_V2_ENABLED=True)
    def test_background_worker_routes_atlas_v2_test_to_v2_runner(self):
        version = self._create_build_version()
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=100,
        )
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'optimizer_engine': 'V2',
                'start_mode': 'CURRENT_SCHEDULE',
                'source_run_id': source_run.id,
            },
            format='json',
        )
        queued_run = OptimizerRun.objects.get(id=response.json()['id'])

        def complete_v2(_version, **kwargs):
            run = kwargs['optimizer_run']
            kwargs['progress_callback'](100)
            kwargs['progress_callback'](90, force=True)
            run.status = OptimizerRun.Status.COMPLETED
            run.final_score = 90
            run.save(update_fields=['status', 'final_score'])
            return {'optimizer_run_id': run.id, 'final_score': 90}

        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'optimize_schedule_version_v2',
            side_effect=complete_v2,
        ) as optimize_v2, patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'optimize_schedule_version',
        ) as optimize_v1:
            call_command('run_optimizer_worker', '--once')

        queued_run.refresh_from_db()
        self.assertEqual(queued_run.status, OptimizerRun.Status.COMPLETED)
        self.assertGreaterEqual(len(queued_run.trajectory_telemetry), 2)
        self.assertEqual(
            queued_run.trajectory_telemetry[0]['best_verified_score'], 100.0,
        )
        self.assertEqual(
            queued_run.trajectory_telemetry[-1]['best_verified_score'], 90.0,
        )
        optimize_v2.assert_called_once()
        optimize_v1.assert_not_called()

    @override_settings(ATLAS_V2_ENABLED=True)
    def test_failed_v2_fresh_fill_retains_assignments_and_failure_evidence(self):
        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        physician = self._create_assignment_physician(
            'v2.worker.failure@example.com', 'V2 Worker Failure',
            facilities=[self.facility],
        )
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'background': True,
                'optimizer_engine': 'V2',
                'start_mode': 'FRESH_FILL',
                'seed': 7721,
            },
            format='json',
        )
        self.assertEqual(response.status_code, 202)
        queued_run = OptimizerRun.objects.get(id=response.json()['id'])

        def fail_v2(_version, **kwargs):
            run = kwargs['optimizer_run']
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                created_by=self.scheduler_user,
                assignment_source=(
                    ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
                ),
                optimizer_run=run,
            )
            run.optimizer_debug = {
                'optimizer_engine': 'V2',
                'failure_diagnostic': {
                    'best_predicted_score': 90.0,
                    'last_authoritative_checkpoint': {'score': 95.0},
                    'failure': {'kind': 'current_score_divergence'},
                },
            }
            run.save(update_fields=['optimizer_debug'])
            raise CommandError('compiled score test failure')

        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.'
            'optimize_schedule_version_v2',
            side_effect=fail_v2,
        ):
            call_command('run_optimizer_worker', '--once')

        queued_run.refresh_from_db()
        diagnostic = queued_run.optimizer_debug['failure_diagnostic']
        self.assertEqual(queued_run.status, OptimizerRun.Status.FAILED)
        self.assertTrue(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=queued_run,
                shift_instance=instance,
                physician=physician,
            ).exists()
        )
        self.assertEqual(
            diagnostic['failure']['kind'], 'current_score_divergence',
        )
        self.assertEqual(diagnostic['exception_type'], 'CommandError')
        self.assertIn('compiled score test failure', diagnostic['traceback'])
        self.assertIsNotNone(diagnostic['runtime_seconds'])
        self.assertEqual(
            diagnostic['configuration_snapshot']['schedule_version_id'],
            version.id,
        )

    def test_atlas_v2_test_runner_saves_isolated_self_contained_result(self):
        from apps.scheduling.optimizer_v2_runner import (
            optimize_schedule_version_v2_test,
        )

        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        physician = self._create_assignment_physician(
            'v2.runner@example.com', 'V2 Runner', facilities=[self.facility],
        )
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=0,
            is_active=True,
        )
        source_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=physician,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=source_run,
        )
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            started_from_run=source_run,
            run_kind='OPTIMIZER_V2_TEST',
            max_runtime_seconds=60,
        )

        def return_search(_command_name, **kwargs):
            kwargs['stdout'].write(json.dumps({
                'swaps': [],
                'wall_seconds': 0.25,
                'stopped_reason': 'local_optimum',
                'total_evaluations': 1,
                'accepted_transitions': 0,
                'predicted_final_score': 0,
            }))

        with patch(
            'apps.scheduling.optimizer_v2_runner.call_command',
            side_effect=return_search,
        ) as benchmark:
            summary = optimize_schedule_version_v2_test(
                version,
                optimizer_run=v2_run,
                source_run=source_run,
                created_by=self.scheduler_user,
            )

        source_run.refresh_from_db()
        source_assignment.refresh_from_db()
        v2_run.refresh_from_db()
        self.assertTrue(source_run.is_active)
        self.assertEqual(source_assignment.optimizer_run_id, source_run.id)
        self.assertEqual(v2_run.status, OptimizerRun.Status.COMPLETED)
        self.assertFalse(v2_run.is_active)
        self.assertEqual(summary['optimizer_engine'], 'V2')
        self.assertEqual(summary['source_run_id'], source_run.id)
        self.assertEqual(summary['source_stored_score'], 0.0)
        self.assertEqual(summary['source_rescored_score'], 0.0)
        self.assertEqual(
            summary['request_violations_summary'],
            {'violations': 0, 'rewards': 0},
        )
        self.assertEqual(v2_run.optimizer_debug, {})
        self.assertNotIn('swaps', summary['v2_search'])
        self.assertNotIn('neighborhoods', summary['v2_search'])
        self.assertEqual(benchmark.call_args.kwargs['validate_sample'], 0)
        self.assertEqual(benchmark.call_args.kwargs['checkpoint_interval'], 20)
        self.assertEqual(benchmark.call_args.kwargs['starting_score'], 0.0)
        self.assertEqual(
            list(
                ScheduleShiftAssignment.objects.filter(optimizer_run=v2_run)
                .values_list('shift_instance_id', 'physician_id')
            ),
            [(instance.id, physician.id)],
        )

    def test_atlas_v2_saves_violation_counts_from_launch_rules_after_configuration_change(self):
        from .optimizer import build_violation_report
        from .optimizer_v2_runner import optimize_schedule_version_v2

        version = self._create_build_version()
        physician = self._create_assignment_physician('snapshot@example.com', 'Snapshot User', [self.facility])
        contract = ContractUserAssignment.objects.get(physician=physician).contract
        contract.workload_settings = {
            'max_same_shifts_in_row': '1', 'max_same_shifts_in_row_penalty_weight': '1500',
        }
        contract.night_settings = {
            'max_consecutive_night_shifts': '1', 'max_consecutive_night_shifts_penalty_weight': '1200',
        }
        contract.request_settings = {'weight_high': '10000'}
        contract.save()
        request = ScheduleRequest.objects.create(
            schedule_block=self.block, physician=physician, date=self.block.start_date,
            request_type='DAY_OFF', weight='HIGH',
        )
        source = OptimizerRun.objects.create(
            schedule_version=version, run_number=1, status=OptimizerRun.Status.COMPLETED,
            final_score=0, is_active=True,
        )
        for day in (self.block.start_date, self.block.end_date):
            ScheduleShiftAssignment.objects.create(
                shift_instance=self._create_shift_instance(version, self.overnight_template, day),
                physician=physician, optimizer_run=source, assignment_source='OPTIMIZER',
            )
        before = build_violation_report(version, source)
        self.assertEqual(before['request_violations_summary']['violations'], 1)
        self.assertEqual(before['same_shift_violations_count'], 1)
        self.assertEqual(before['night_violations_count'], 1)
        run = OptimizerRun.objects.create(
            schedule_version=version, run_number=2, status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE, started_from_run=source,
            run_kind='OPTIMIZER_V2_TEST', max_runtime_seconds=60,
        )

        def change_rules_before_save(command, **options):
            # Run one real kernel pass. Only the launch settings can explain
            # the penalty after a scheduler edits the rules before the save.
            options['max_transitions'] = 0
            call_command(command, **options)
            Contract.objects.filter(pk=contract.pk).update(workload_settings={}, night_settings={})
            ScheduleRequest.objects.filter(pk=request.pk).update(request_type='DAY_ON')

        with patch('apps.scheduling.optimizer_v2_runner.call_command', side_effect=change_rules_before_save):
            optimize_schedule_version_v2(
                version, optimizer_run=run, source_run=source, created_by=self.scheduler_user,
            )
        run.refresh_from_db()
        self.assertEqual(run.status, OptimizerRun.Status.COMPLETED)
        self.assertTrue(run.score_is_stale)
        self.assertTrue(run.optimizer_summary['completed_against_launch_snapshot'])
        self.assertEqual(run.score_breakdown, before['score_breakdown'])
        self.assertEqual(run.completion_score_breakdown, before['score_breakdown'])
        self.assertEqual(run.final_score, before['total_score'])
        for key in ('request_violations_summary', 'same_shift_violations_count', 'night_violations_count'):
            self.assertEqual(run.optimizer_summary[key], before[key])
        current = build_violation_report(version, run)
        self.assertEqual(current['request_violations_summary']['violations'], 0)
        self.assertEqual(current['same_shift_violations_count'], 0)
        self.assertEqual(current['night_violations_count'], 0)

    def test_atlas_v2_search_failure_persists_replay_diagnostics(self):
        from apps.scheduling.optimizer_v2_runner import (
            optimize_schedule_version_v2_test,
        )

        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        physician = self._create_assignment_physician(
            'v2.failure@example.com', 'V2 Failure',
            facilities=[self.facility],
        )
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=100,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=physician,
            created_by=self.scheduler_user,
            assignment_source=(
                ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
            ),
            optimizer_run=source_run,
        )
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            started_from_run=source_run,
            run_kind='OPTIMIZER_V2_TEST',
            max_runtime_seconds=60,
            seed=7712,
        )

        def fail_search(_command_name, **kwargs):
            kwargs['diagnostic_state'].update({
                'best_predicted_score': 90.0,
                'last_authoritative_checkpoint': {
                    'score': 95.0,
                    'operation_count': 2,
                },
                'best_authoritative_checkpoint': {
                    'score': 95.0,
                    'operation_count': 2,
                },
                'failure': {
                    'kind': 'current_score_divergence',
                    'predicted_score': 90.0,
                    'authoritative_score': 95.0,
                    'current_operation_chain': ['1:2:3:4'],
                },
            })
            raise CommandError(
                'The compiled v2 score diverged from the authoritative checkpoint.'
            )

        with patch(
            'apps.scheduling.optimizer_v2_runner.call_command',
            side_effect=fail_search,
        ), self.assertRaisesMessage(
            CommandError, 'compiled v2 score diverged',
        ):
            optimize_schedule_version_v2_test(
                version,
                optimizer_run=v2_run,
                source_run=source_run,
                created_by=self.scheduler_user,
            )

        v2_run.refresh_from_db()
        diagnostic = v2_run.optimizer_debug['failure_diagnostic']
        self.assertEqual(v2_run.initial_score, 0)
        self.assertEqual(
            v2_run.optimizer_summary['last_verified_score'], 95.0,
        )
        self.assertEqual(
            v2_run.optimizer_summary['best_verified_score'], 95.0,
        )
        self.assertEqual(
            diagnostic['failure']['kind'], 'current_score_divergence',
        )
        self.assertEqual(
            diagnostic['configuration_snapshot']['schedule_version_id'],
            version.id,
        )
        self.assertEqual(
            diagnostic['configuration_snapshot']['shift_instances'][0]['id'],
            instance.id,
        )
        self.assertEqual(
            diagnostic['configuration_snapshot']['source_assignments'][0][
                'physician_id'
            ],
            physician.id,
        )
        self.assertEqual(
            diagnostic['source_rescore']['source_stored_score'],
            100.0,
        )
        self.assertEqual(
            diagnostic['source_rescore']['current_authoritative_score'],
            0.0,
        )

    def test_atlas_v2_test_runner_rejects_and_rolls_back_overlap_result(self):
        from apps.scheduling.optimizer_v2_runner import (
            optimize_schedule_version_v2_test,
        )

        version = self._create_build_version()
        instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        physician = self._create_assignment_physician(
            'v2.overlap@example.com', 'V2 Overlap',
            facilities=[self.facility],
        )
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            final_score=100,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=physician,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=source_run,
        )
        v2_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            started_from_run=source_run,
            run_kind='OPTIMIZER_V2_TEST',
            max_runtime_seconds=60,
        )

        def return_search(_command_name, **kwargs):
            kwargs['stdout'].write(json.dumps({
                'swaps': [],
                'wall_seconds': 0.25,
                'stopped_reason': 'local_optimum',
                'total_evaluations': 1,
                'accepted_transitions': 0,
                'predicted_final_score': 90,
            }))

        reports = [
            {'total_score': 100, 'score_breakdown': {'overlap_score': 0}},
            {'total_score': 90, 'score_breakdown': {'overlap_score': 10000}},
        ]
        with patch(
            'apps.scheduling.optimizer_v2_runner.call_command',
            side_effect=return_search,
        ), patch(
            'apps.scheduling.optimizer_v2_runner.build_violation_report',
            side_effect=reports,
        ):
            with self.assertRaisesMessage(
                ValueError, 'Atlas v2 produced a time-overlap conflict',
            ):
                optimize_schedule_version_v2_test(
                    version,
                    optimizer_run=v2_run,
                    source_run=source_run,
                    created_by=self.scheduler_user,
                )

        self.assertFalse(
            ScheduleShiftAssignment.objects.filter(optimizer_run=v2_run).exists()
        )
        v2_run.refresh_from_db()
        self.assertEqual(v2_run.status, OptimizerRun.Status.RUNNING)

    @override_settings(OPTIMIZER_ENABLE_PARALLEL_ISOLATION=True)
    def test_background_worker_enables_isolated_optimizer_execution(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 4324}, format='json',
        )

        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.optimize_schedule_version',
            return_value={'final_score': 0},
        ) as optimize:
            call_command('run_optimizer_worker', '--once')

        self.assertTrue(optimize.call_args.kwargs['isolated_run'])

    def test_isolated_optimizer_preserves_shared_and_active_source_state(self):
        version = self._create_build_version()
        shift_instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        source_physician = self._create_assignment_physician(
            'isolated.source@example.com', 'Isolated Source',
            facilities=[self.facility],
        )
        candidate = self._create_assignment_physician(
            'isolated.candidate@example.com', 'Isolated Candidate',
            facilities=[self.facility],
        )
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            seed=901,
            initial_score=0,
            final_score=0,
            is_active=True,
        )
        source_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=shift_instance,
            physician=source_physician,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=source_run,
        )
        shift_instance.status = ScheduleShiftInstance.Status.OPEN
        shift_instance.is_locked_open = True
        shift_instance.save(update_fields=['status', 'is_locked_open', 'updated_at'])
        parallel_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            seed=902,
            max_runtime_seconds=1,
        )

        result = optimize_schedule_version(
            version,
            created_by=self.scheduler_user,
            optimizer_run=parallel_run,
            seed=parallel_run.seed,
            start_mode=parallel_run.start_mode,
            source_run=source_run,
            max_runtime_seconds=1,
            isolated_run=True,
        )

        source_run.refresh_from_db()
        parallel_run.refresh_from_db()
        shift_instance.refresh_from_db()
        source_assignment.refresh_from_db()
        self.assertEqual(result['optimizer_run_id'], parallel_run.id)
        self.assertEqual(parallel_run.status, OptimizerRun.Status.COMPLETED)
        self.assertFalse(parallel_run.is_active)
        self.assertTrue(source_run.is_active)
        self.assertEqual(shift_instance.status, ScheduleShiftInstance.Status.OPEN)
        self.assertTrue(shift_instance.is_locked_open)
        self.assertEqual(source_assignment.optimizer_run_id, source_run.id)
        self.assertEqual(source_assignment.physician_id, source_physician.id)
        self.assertFalse(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=parallel_run,
                physician=candidate,
                shift_instance=shift_instance,
            ).exists()
        )

    def test_background_worker_fails_and_releases_job_after_safety_timeout(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 4322}, format='json',
        )
        run = OptimizerRun.objects.get(id=response.json()['id'])

        with patch(
            'apps.scheduling.management.commands.run_optimizer_worker.optimize_schedule_version',
            side_effect=lambda *_args, **_kwargs: time_module.sleep(1),
        ):
            call_command(
                'run_optimizer_worker', '--once',
                '--job-timeout-seconds', '0.05',
            )

        run.refresh_from_db()
        self.assertEqual(run.status, OptimizerRun.Status.FAILED)
        self.assertFalse(run.is_active)
        self.assertIn('safety limit', run.notes)
        self.assertFalse(OptimizerControl.objects.filter(optimizer_run=run).exists())

    def test_workspace_stale_cleanup_does_not_touch_worker_owned_run(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'background': True, 'seed': 4323}, format='json',
        )
        run = OptimizerRun.objects.get(id=response.json()['id'])
        OptimizerRun.objects.filter(id=run.id).update(
            created_at=timezone.now() - timedelta(hours=1),
        )

        self.assertEqual(api._cleanup_stale_optimizer_runs(version), 0)
        run.refresh_from_db()
        self.assertEqual(run.status, OptimizerRun.Status.RUNNING)

    def test_manual_edits_mark_score_stale_and_rescore_preserves_schedule_state(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        physicians = [
            self._create_assignment_physician(
                f'rescore{index}@example.com', f'Rescore {index}', facilities=[self.facility]
            )
            for index in range(3)
        ]
        optimize = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/', format='json'
        )
        self.assertEqual(optimize.status_code, 200)
        optimizer_run = OptimizerRun.objects.get(id=optimize.json()['optimizer_run_id'])
        run_count = OptimizerRun.objects.filter(schedule_version=version).count()
        day_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        day_assignments = list(
            ScheduleShiftAssignment.objects.filter(
                shift_instance=day_instance, optimizer_run=optimizer_run
            ).order_by('id')
        )
        self.assertEqual(len(day_assignments), 2)

        detail_base = (
            f'/api/schedule-blocks/{self.block.id}/build/shift-instances/'
            f'{day_instance.id}/assignments/'
        )
        for assignment, is_locked in zip(day_assignments, (True, False)):
            response = self.client.patch(
                f'{detail_base}{assignment.id}/',
                data={'physician_id': assignment.physician_id, 'is_locked': is_locked},
                format='json',
            )
            self.assertEqual(response.status_code, 200)

        overnight = ScheduleShiftInstance.objects.get(shift_template=self.overnight_template)
        opened = self.client.patch(
            f'/api/schedule-blocks/{self.block.id}/build/shift-instances/{overnight.id}/assignments/',
            data={'physician_id': None, 'is_locked_open': True},
            format='json',
        )
        self.assertEqual(opened.status_code, 200)
        optimizer_run.refresh_from_db()
        version.refresh_from_db()
        self.assertTrue(optimizer_run.score_is_stale)
        self.assertTrue(version.score_is_stale)

        assignment_snapshot = list(
            ScheduleShiftAssignment.objects.filter(shift_instance__schedule_version=version)
            .order_by('id').values_list(
                'id', 'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked', 'optimizer_run_id'
            )
        )
        rescore = self.client.post(
            f'/api/schedule-versions/{version.id}/recalculate-score/',
            data={'optimizer_run_id': optimizer_run.id},
            format='json',
        )
        self.assertEqual(rescore.status_code, 200)
        self.assertEqual(OptimizerRun.objects.filter(schedule_version=version).count(), run_count)
        self.assertEqual(
            list(ScheduleShiftAssignment.objects.filter(shift_instance__schedule_version=version)
                 .order_by('id').values_list(
                     'id', 'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked', 'optimizer_run_id'
                 )),
            assignment_snapshot,
        )
        overnight.refresh_from_db()
        self.assertTrue(overnight.is_locked_open)
        optimizer_run.refresh_from_db()
        self.assertFalse(optimizer_run.score_is_stale)
        self.assertEqual(
            float(optimizer_run.final_score),
            rescore.json()['violation_report']['total_score'],
        )

    def test_recalculate_completed_inactive_run_without_activating_it(self):
        version = self._create_build_version()
        self._create_shift_instance(version, self.day_template, self.block.start_date)
        historical_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            is_active=False,
            final_score=Decimal('999'),
            optimizer_summary={'marker': 'historical'},
            score_is_stale=True,
        )
        active_summary = {'marker': 'active'}
        active_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
            final_score=Decimal('123'),
            optimizer_summary=active_summary,
        )
        version.optimizer_summary = active_summary
        version.save(update_fields=['optimizer_summary', 'updated_at'])

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/recalculate-score/',
            data={'optimizer_run_id': historical_run.id},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        historical_run.refresh_from_db()
        active_run.refresh_from_db()
        version.refresh_from_db()
        self.assertFalse(historical_run.is_active)
        self.assertFalse(historical_run.score_is_stale)
        self.assertNotEqual(historical_run.final_score, Decimal('999'))
        self.assertTrue(active_run.is_active)
        self.assertEqual(active_run.final_score, Decimal('123'))
        self.assertEqual(version.optimizer_summary, active_summary)

    def test_run_workspace_can_defer_then_fetch_workload_feasibility(self):
        version = self._create_build_version()
        self._create_shift_instance(version, self.day_template, self.block.start_date)
        optimizer_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )

        workspace = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/',
            data={
                'version_id': version.id,
                'optimizer_run_id': optimizer_run.id,
                'include_workload_feasibility': 'false',
            },
        )
        self.assertEqual(workspace.status_code, 200)
        self.assertIsNone(workspace.json()['workload_feasibility'])
        self.assertEqual(len(workspace.json()['shift_instances']), 1)

        feasibility = self.client.get(
            f'/api/schedule-versions/{version.id}/workload-feasibility/',
            data={'optimizer_run_id': optimizer_run.id},
        )
        self.assertEqual(feasibility.status_code, 200)
        self.assertIn('status', feasibility.json())
        self.assertIn('night_feasibility', feasibility.json())

    def test_unlock_all_physician_assignments_only_unlocks_selected_physician(self):
        version = self._create_build_version()
        day_instance = self._create_shift_instance(
            version, self.day_template, self.block.start_date,
        )
        overnight_instance = self._create_shift_instance(
            version, self.overnight_template, self.block.start_date,
        )
        selected_physician = self._create_assignment_physician(
            'unlock.selected@example.com', 'Unlock Selected', facilities=[self.facility],
        )
        other_physician = self._create_assignment_physician(
            'unlock.other@example.com', 'Unlock Other', facilities=[self.facility],
        )
        selected_assignments = [
            ScheduleShiftAssignment.objects.create(
                shift_instance=shift_instance,
                physician=selected_physician,
                created_by=self.scheduler_user,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
                is_locked=True,
            )
            for shift_instance in (day_instance, overnight_instance)
        ]
        other_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=day_instance,
            physician=other_physician,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )
        ScheduleVersion.objects.filter(id=version.id).update(score_is_stale=False)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/physicians/{selected_physician.id}/unlock-assignments/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['unlocked_count'], 2)
        self.assertEqual(response.json()['physician_id'], selected_physician.id)
        self.assertFalse(
            ScheduleShiftAssignment.objects.filter(
                id__in=[assignment.id for assignment in selected_assignments],
                is_locked=True,
            ).exists()
        )
        other_assignment.refresh_from_db()
        self.assertTrue(other_assignment.is_locked)
        version.refresh_from_db()
        self.assertTrue(version.score_is_stale)

    def test_unlock_all_physician_assignments_rejects_non_active_run(self):
        version = self._create_build_version()
        physician = self._create_assignment_physician(
            'unlock.historical@example.com', 'Unlock Historical', facilities=[self.facility],
        )
        historical_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            is_active=False,
        )
        OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/physicians/{physician.id}/unlock-assignments/',
            data={'optimizer_run_id': historical_run.id},
            format='json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertIn('active run', response.json()['detail'])

    def test_save_copy_isolates_assignments_and_supports_reports_and_rescore(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        physicians = [
            self._create_assignment_physician(
                f'copy{index}@example.com', f'Copy {index}', facilities=[self.facility]
            )
            for index in range(4)
        ]
        optimized = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', format='json')
        self.assertEqual(optimized.status_code, 200)
        source = OptimizerRun.objects.get(id=optimized.json()['optimizer_run_id'])
        source.lineage_fresh_fill_run_number = source.run_number
        source.lineage_cumulative_runtime_seconds = 7200.0
        source.lineage_runtime_since_penalty_reduction_seconds = 1800.0
        source.lineage_search_exhaustion_count = 1
        source.save(update_fields=[
            'lineage_fresh_fill_run_number',
            'lineage_cumulative_runtime_seconds',
            'lineage_runtime_since_penalty_reduction_seconds',
            'lineage_search_exhaustion_count',
        ])
        day = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        source_day = list(ScheduleShiftAssignment.objects.filter(optimizer_run=source, shift_instance=day).order_by('id'))
        self.assertEqual(len(source_day), 2)
        assignment_url = f'/api/schedule-blocks/{self.block.id}/build/shift-instances/{day.id}/assignments/'
        for assignment, locked in zip(source_day, (True, False)):
            response = self.client.patch(
                f'{assignment_url}{assignment.id}/',
                data={'physician_id': assignment.physician_id, 'is_locked': locked}, format='json',
            )
            self.assertEqual(response.status_code, 200)
        overnight = ScheduleShiftInstance.objects.get(shift_template=self.overnight_template)
        self.client.patch(
            f'/api/schedule-blocks/{self.block.id}/build/shift-instances/{overnight.id}/assignments/',
            data={'physician_id': None, 'is_locked_open': True}, format='json',
        )

        source_rows = list(ScheduleShiftAssignment.objects.filter(optimizer_run=source).order_by('shift_instance_id', 'physician_id').values_list(
            'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked'
        ))
        copied_response = self.client.post(f'/api/optimizer-runs/{source.id}/save-copy/', format='json')
        self.assertEqual(copied_response.status_code, 201)
        copied = OptimizerRun.objects.get(id=copied_response.json()['id'])
        self.assertEqual(copied.run_number, source.run_number + 1)
        self.assertEqual(copied.copied_from_run, source)
        self.assertEqual(copied.run_kind, 'COPY')
        self.assertTrue(copied.is_active)
        self.assertEqual(
            copied.lineage_fresh_fill_run_number,
            source.run_number,
        )
        self.assertEqual(copied.lineage_cumulative_runtime_seconds, 7200.0)
        self.assertEqual(
            copied.lineage_runtime_since_penalty_reduction_seconds,
            1800.0,
        )
        self.assertEqual(copied.lineage_search_exhaustion_count, 1)
        source.refresh_from_db()
        self.assertFalse(source.is_active)
        self.assertIn(overnight.id, copied.locked_open_shift_instance_ids)
        copied_rows = list(ScheduleShiftAssignment.objects.filter(optimizer_run=copied).order_by('shift_instance_id', 'physician_id').values_list(
            'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked'
        ))
        self.assertEqual(copied_rows, source_rows)
        self.assertIn(True, [row[3] for row in copied_rows])
        self.assertIn(False, [row[3] for row in copied_rows])

        copied_assignment = ScheduleShiftAssignment.objects.filter(optimizer_run=copied, shift_instance=day).order_by('id').first()
        used_ids = {row[1] for row in copied_rows}
        replacement = next(physician for physician in physicians if physician.id not in used_ids)
        edited = self.client.patch(
            f'{assignment_url}{copied_assignment.id}/',
            data={'physician_id': replacement.id, 'is_locked': copied_assignment.is_locked}, format='json',
        )
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(
            list(ScheduleShiftAssignment.objects.filter(optimizer_run=source).order_by('shift_instance_id', 'physician_id').values_list(
                'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked'
            )),
            source_rows,
        )

        report = self.client.get(f'/api/optimizer-runs/{copied.id}/violations/')
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report.json()['optimizer_run']['id'], copied.id)
        rescored = self.client.post(
            f'/api/schedule-versions/{version.id}/recalculate-score/',
            data={'optimizer_run_id': copied.id}, format='json',
        )
        self.assertEqual(rescored.status_code, 200)
        self.assertEqual(rescored.json()['violation_report']['optimizer_run']['id'], copied.id)
        history = self.client.get(f'/api/schedule-versions/{version.id}/optimizer-runs/')
        self.assertEqual(history.status_code, 200)
        self.assertEqual([row['id'] for row in history.json()[:2]], [copied.id, source.id])
        self.assertEqual(history.json()[0]['created_by_name'], 'Build Scheduler')
        copied_before_optimize = list(
            ScheduleShiftAssignment.objects.filter(optimizer_run=copied).order_by('id').values_list(
                'id', 'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked'
            )
        )
        rerun = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', format='json')
        self.assertEqual(rerun.status_code, 200)
        self.assertEqual(
            list(ScheduleShiftAssignment.objects.filter(optimizer_run=copied).order_by('id').values_list(
                'id', 'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked'
            )),
            copied_before_optimize,
        )

    def test_manual_changes_can_replace_current_run_or_save_as_new_run(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        physicians = [
            self._create_assignment_physician(
                f'manualsave{index}@example.com', f'Manual Save {index}',
                facilities=[self.facility],
            )
            for index in range(4)
        ]
        optimized = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/', format='json',
        )
        self.assertEqual(optimized.status_code, 200)
        source = OptimizerRun.objects.get(id=optimized.json()['optimizer_run_id'])
        day = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        assignment_url = (
            f'/api/schedule-blocks/{self.block.id}/build/shift-instances/'
            f'{day.id}/assignments/'
        )
        original = ScheduleShiftAssignment.objects.filter(
            optimizer_run=source, shift_instance=day,
        ).order_by('id').first()
        original_physician_id = original.physician_id
        used_ids = set(ScheduleShiftAssignment.objects.filter(
            optimizer_run=source, shift_instance=day,
        ).values_list('physician_id', flat=True))
        replacement = next(row for row in physicians if row.id not in used_ids)

        edited = self.client.patch(
            f'{assignment_url}{original.id}/',
            data={'physician_id': replacement.id, 'is_locked': original.is_locked},
            format='json',
        )
        self.assertEqual(edited.status_code, 200)
        source.refresh_from_db()
        self.assertTrue(source.manual_edit_snapshot)
        history = self.client.get(
            f'/api/schedule-versions/{version.id}/optimizer-runs/'
        )
        self.assertTrue(history.json()[0]['has_pending_manual_changes'])

        saved_response = self.client.post(
            f'/api/optimizer-runs/{source.id}/save-manual-changes-as-new/',
            format='json',
        )
        self.assertEqual(saved_response.status_code, 201)
        saved = OptimizerRun.objects.get(
            id=saved_response.json()['optimizer_run']['id']
        )
        source.refresh_from_db()
        self.assertEqual(saved.run_number, source.run_number + 1)
        self.assertTrue(saved.is_active)
        self.assertFalse(source.is_active)
        self.assertFalse(source.manual_edit_snapshot)
        self.assertTrue(ScheduleShiftAssignment.objects.filter(
            optimizer_run=source,
            shift_instance=day,
            physician_id=original_physician_id,
        ).exists())
        self.assertTrue(ScheduleShiftAssignment.objects.filter(
            optimizer_run=saved,
            shift_instance=day,
            physician=replacement,
        ).exists())

        saved_assignment = ScheduleShiftAssignment.objects.filter(
            optimizer_run=saved, shift_instance=day,
        ).order_by('id').first()
        current_save_edit = self.client.patch(
            f'{assignment_url}{saved_assignment.id}/',
            data={
                'physician_id': saved_assignment.physician_id,
                'is_locked': not saved_assignment.is_locked,
            },
            format='json',
        )
        self.assertEqual(current_save_edit.status_code, 200)
        current_save = self.client.post(
            f'/api/optimizer-runs/{saved.id}/save-manual-changes/',
            format='json',
        )
        self.assertEqual(current_save.status_code, 200)
        saved.refresh_from_db()
        self.assertFalse(saved.manual_edit_snapshot)
        self.assertFalse(saved.score_is_stale)
        self.assertEqual(
            OptimizerRun.objects.filter(schedule_version=version).count(), 2,
        )

    def test_optimizer_start_modes_create_new_runs_and_preserve_viewed_source(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'startmode{index}@example.com', f'Start Mode {index}', facilities=[self.facility]
            )
        first = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', format='json')
        self.assertEqual(first.status_code, 200)
        source = OptimizerRun.objects.get(id=first.json()['optimizer_run_id'])
        day = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        day_rows = list(ScheduleShiftAssignment.objects.filter(optimizer_run=source, shift_instance=day).order_by('id'))
        assignment_url = f'/api/schedule-blocks/{self.block.id}/build/shift-instances/{day.id}/assignments/'
        for row, locked in zip(day_rows, (True, False)):
            response = self.client.patch(
                f'{assignment_url}{row.id}/',
                data={'physician_id': row.physician_id, 'is_locked': locked}, format='json',
            )
            self.assertEqual(response.status_code, 200)
        overnight = ScheduleShiftInstance.objects.get(shift_template=self.overnight_template)
        self.client.patch(
            f'/api/schedule-blocks/{self.block.id}/build/shift-instances/{overnight.id}/assignments/',
            data={'physician_id': None, 'is_locked_open': True}, format='json',
        )
        source.refresh_from_db()
        source_snapshot = list(ScheduleShiftAssignment.objects.filter(optimizer_run=source).order_by('id').values_list(
            'id', 'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked'
        ))

        current = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'currently_viewed_run_id': source.id,
                'seed': 101,
            }, format='json',
        )
        self.assertEqual(current.status_code, 200)
        current_run = OptimizerRun.objects.get(id=current.json()['optimizer_run_id'])
        self.assertEqual(current_run.start_mode, OptimizerRun.StartMode.CURRENT_SCHEDULE)
        self.assertEqual(current_run.started_from_run_id, source.id)
        self.assertEqual(current_run.started_from_run_number, source.run_number)
        self.assertEqual(current_run.initial_score, source.final_score)
        self.assertEqual(current.json()['debug']['source_optimizer_run_id'], source.id)
        self.assertEqual(current.json()['debug']['source_assignment_count'], len(source_snapshot))
        self.assertEqual(current.json()['debug']['seeded_assignment_count'], len(source_snapshot))
        self.assertTrue(ScheduleShiftAssignment.objects.filter(
            optimizer_run=current_run, shift_instance=day, is_locked=True,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
        ).exists())
        self.assertFalse(ScheduleShiftAssignment.objects.filter(
            optimizer_run=current_run,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=False,
        ).exists())
        self.assertIn(overnight.id, current_run.locked_open_shift_instance_ids)
        self.assertFalse(ScheduleShiftAssignment.objects.filter(optimizer_run=current_run, shift_instance=overnight).exists())
        self.assertGreater(
            current.json()['debug']['assignments_removed_after_final_scoring'],
            0,
        )

        fresh = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'start_mode': OptimizerRun.StartMode.FRESH_FILL,
                'currently_viewed_run_id': source.id,
                'seed': 202,
            }, format='json',
        )
        self.assertEqual(fresh.status_code, 200)
        fresh_run = OptimizerRun.objects.get(id=fresh.json()['optimizer_run_id'])
        self.assertEqual(fresh_run.start_mode, OptimizerRun.StartMode.FRESH_FILL)
        self.assertIsNone(fresh_run.started_from_run_id)
        self.assertIsNone(fresh_run.started_from_run_number)
        self.assertEqual(fresh.json()['debug']['source_optimizer_run_id'], source.id)
        self.assertLess(fresh.json()['debug']['seeded_assignment_count'], len(source_snapshot))
        self.assertTrue(ScheduleShiftAssignment.objects.filter(
            optimizer_run=fresh_run, shift_instance=day, is_locked=True,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
        ).exists())
        self.assertFalse(ScheduleShiftAssignment.objects.filter(
            optimizer_run=fresh_run,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=False,
        ).exists())
        self.assertEqual(
            list(ScheduleShiftAssignment.objects.filter(optimizer_run=source).order_by('id').values_list(
                'id', 'shift_instance_id', 'physician_id', 'assignment_source', 'is_locked'
            )),
            source_snapshot,
        )
        history = self.client.get(f'/api/schedule-versions/{version.id}/optimizer-runs/').json()
        self.assertEqual(history[0]['start_mode'], OptimizerRun.StartMode.FRESH_FILL)
        self.assertIsNone(history[0]['started_from_run_number'])
        self.assertEqual(history[1]['start_mode'], OptimizerRun.StartMode.CURRENT_SCHEDULE)
        self.assertEqual(history[1]['started_from_run'], source.id)
        self.assertEqual(history[1]['started_from_run_number'], source.run_number)
        self.assertEqual(float(history[1]['initial_score']), float(source.final_score))

    def test_current_schedule_starts_from_source_score_when_no_prefill_changes_are_needed(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'current-start-{index}@example.com',
                f'Current Start {index}',
                facilities=[self.facility],
            )
        first = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 303}, format='json',
        )
        self.assertEqual(first.status_code, 200)
        source = OptimizerRun.objects.get(id=first.json()['optimizer_run_id'])

        current = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={
                'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                'currently_viewed_run_id': source.id,
                'seed': 404,
            }, format='json',
        )

        self.assertEqual(current.status_code, 200)
        payload = current.json()
        debug = payload['debug']
        self.assertTrue(debug['assignments_same_at_start'])
        self.assertEqual(
            debug['copied_start_assignment_count'],
            debug['source_unique_assignment_count'],
        )
        self.assertEqual(debug['assignments_changed_before_first_score'], 0)
        self.assertEqual(
            debug['source_state_reported_score_before_pre_score_changes'],
            float(source.final_score),
        )
        self.assertEqual(payload['initial_score'], float(source.final_score))
        self.assertLessEqual(payload['final_score'], payload['initial_score'])

    def test_benchmark_run_visibility_uses_only_run_owned_assignments(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        physician = self._create_assignment_physician(
            'benchmark-owned@example.com',
            'Benchmark Owned',
            facilities=[self.facility],
        )
        day = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        overnight = ScheduleShiftInstance.objects.get(shift_template=self.overnight_template)
        legacy = ScheduleShiftAssignment.objects.create(
            shift_instance=day,
            physician=physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
        )
        benchmark_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='BENCHMARK',
        )
        owned = ScheduleShiftAssignment.objects.create(
            shift_instance=overnight,
            physician=physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=benchmark_run,
        )

        visible_ids = list(
            assignments_for_viewed_run(version, benchmark_run)
            .order_by('id')
            .values_list('id', flat=True)
        )

        self.assertEqual(visible_ids, [owned.id])
        self.assertNotIn(legacy.id, visible_ids)

    def test_optimizer_summary_persists_and_build_context_reloads_it(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'persist{index}@example.com',
                f'Persist {index}',
                facilities=[self.facility],
            )

        optimize_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(optimize_response.status_code, 200)
        optimize_payload = optimize_response.json()
        version.refresh_from_db()
        self.assertEqual(version.optimizer_summary['final_score'], optimize_payload['final_score'])
        self.assertIn('debug', version.optimizer_summary)

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}'
        )

        self.assertEqual(context_response.status_code, 200)
        context_payload = context_response.json()
        self.assertEqual(
            context_payload['optimizer_summary']['final_score'],
            optimize_payload['final_score'],
        )
        self.assertIn('workload_summary', context_payload['optimizer_summary'])

    def test_optimizer_skips_disabled_night_block_builder_and_keeps_night_debug(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 4)
        self.block.build_status = ScheduleBlock.BuildStatus.PRE_BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Friday', 'Saturday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physicians = [
            self._create_assignment_physician(
                f'nightblock{index}@example.com',
                f'Night Block {index}',
                facilities=[self.facility],
            )
            for index in range(3)
        ]
        for physician in physicians:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.night_settings = {
                'max_consecutive_night_shifts': '4',
                'max_consecutive_night_shifts_penalty_weight': '2000',
                'days_off_after_night_block': '2',
                'days_off_after_night_block_penalty_weight': '10000',
            }
            contract.save(update_fields=['night_settings', 'updated_at'])
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['unfilled_shift_count'], 0)
        night_instances = ScheduleShiftInstance.objects.filter(
            schedule_version=version,
            shift_template=night_template,
        )
        day_instances = ScheduleShiftInstance.objects.filter(
            schedule_version=version,
            shift_template=day_template,
        )
        night_physician_ids = set(
            ScheduleShiftAssignment.objects.filter(shift_instance__in=night_instances)
            .values_list('physician_id', flat=True)
        )
        day_physician_ids = set(
            ScheduleShiftAssignment.objects.filter(shift_instance__in=day_instances)
            .values_list('physician_id', flat=True)
        )
        self.assertGreaterEqual(len(night_physician_ids), 1)
        self.assertGreaterEqual(len(day_physician_ids), 1)
        self.assertFalse(payload['debug']['night_block_builder_enabled'])
        self.assertTrue(payload['debug']['night_block_builder_skipped'])
        self.assertEqual(
            payload['debug']['night_block_builder_disabled_reason'],
            'Disabled after runtime regression',
        )
        self.assertEqual(payload['debug']['night_block_candidates_created'], 0)
        self.assertEqual(payload['debug']['night_block_lengths_assigned'], [])
        self.assertIn('isolated_night_count', payload['debug'])
        self.assertIn('night_blocks_count', payload['debug'])
        self.assertIn('max_night_block_length', payload['debug'])
        self.assertIn('post_night_recovery_violations_count', payload['debug'])

    def test_optimizer_prioritizes_configured_night_minimum(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 3)
        self.block.build_status = ScheduleBlock.BuildStatus.PRE_BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        self.day_template.active = False
        self.overnight_template.active = False
        self.day_template.save(update_fields=['active'])
        self.overnight_template.save(update_fields=['active'])
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday', 'Friday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        physicians = [
            self._create_assignment_physician(
                f'nightmin{index}@example.com',
                f'Night Minimum {index}',
                facilities=[self.facility],
            )
            for index in range(3)
        ]
        for physician in physicians:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.night_settings = {
                'period_rules': [
                    {
                        'period_type': 'SCHEDULE_BLOCK',
                        'min_shifts': '1',
                        'min_penalty_weight': '50000',
                    }
                ],
                'max_consecutive_night_shifts': '4',
            }
            contract.save(update_fields=['night_settings', 'updated_at'])
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        night_counts = dict(
            ScheduleShiftAssignment.objects.filter(
                shift_instance__schedule_version=version,
                shift_instance__shift_template=night_template,
            )
            .values('physician_id')
            .annotate(row_count=Count('id'))
            .values_list('physician_id', 'row_count')
        )
        self.assertEqual(set(night_counts.values()), {1})
        self.assertEqual(set(night_counts.keys()), {physician.id for physician in physicians})
        self.assertEqual(payload['debug']['night_minimum_violations_count'], 0)
        self.assertEqual(payload['debug']['night_minimum_required'], 1)
        self.assertEqual(payload['debug']['night_minimum_period'], 'SCHEDULE_BLOCK')
        self.assertGreater(payload['debug']['night_block_assignment_attempts'], 0)

    def test_night_block_builder_is_disabled_by_default_after_safety_rollback(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 3))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday', 'Friday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        block_physician = self._create_assignment_physician(
            'night.builder.block@example.com',
            'Night Builder Block',
            facilities=[self.facility],
        )
        optional_physician = self._create_assignment_physician(
            'night.builder.optional@example.com',
            'Night Builder Optional',
            facilities=[self.facility],
        )
        block_contract = Contract.objects.get(user_assignments__physician=block_physician)
        block_contract.night_settings = {
            'period_rules': [
                {
                    'period_type': 'SCHEDULE_BLOCK',
                    'min_shifts': '2',
                    'min_penalty_weight': '50000',
                }
            ],
            'min_consecutive_night_shifts': '2',
            'max_consecutive_night_shifts': '3',
        }
        block_contract.save(update_fields=['night_settings', 'updated_at'])
        optional_contract = Contract.objects.get(user_assignments__physician=optional_physician)
        optional_contract.night_settings = {
            'period_rules': [
                {
                    'period_type': 'SCHEDULE_BLOCK',
                    'min_shifts': '0',
                    'min_penalty_weight': '50000',
                }
            ],
            'min_consecutive_night_shifts': '2',
            'max_consecutive_night_shifts': '3',
        }
        optional_contract.save(update_fields=['night_settings', 'updated_at'])
        for day in [1, 2, 3]:
            self._create_shift_instance(version, night_template, date(2026, 7, day))

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 606},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload['debug']['night_block_builder_enabled'])
        self.assertTrue(payload['debug']['night_block_builder_skipped'])
        self.assertEqual(
            payload['debug']['night_block_builder_disabled_reason'],
            'Disabled after runtime regression',
        )
        self.assertEqual(payload['debug']['night_shift_instances_considered'], 3)
        self.assertEqual(payload['debug']['night_block_candidates_created'], 0)
        self.assertGreater(payload['debug']['night_block_assignment_successes'], 0)
        self.assertEqual(payload['debug']['night_block_lengths_assigned'], [])
        block_night_dates = set(
            ScheduleShiftAssignment.objects.filter(
                shift_instance__schedule_version=version,
                shift_instance__shift_template=night_template,
                physician=block_physician,
            ).values_list('shift_instance__date', flat=True)
        )
        self.assertTrue({date(2026, 7, 1), date(2026, 7, 2)}.issubset(block_night_dates) or {
            date(2026, 7, 2),
            date(2026, 7, 3),
        }.issubset(block_night_dates))
        optional_night_count = ScheduleShiftAssignment.objects.filter(
            shift_instance__schedule_version=version,
            shift_instance__shift_template=night_template,
            physician=optional_physician,
        ).count()
        self.assertLessEqual(optional_night_count, 1)
        self.assertEqual(payload['debug']['score_audit']['warnings'], [])

    def test_night_block_builder_respects_max_consecutive_and_facility_eligibility(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 4))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday', 'Friday', 'Saturday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        first = self._create_assignment_physician(
            'night.builder.max.first@example.com',
            'Night Builder Max First',
            facilities=[self.facility],
        )
        second = self._create_assignment_physician(
            'night.builder.max.second@example.com',
            'Night Builder Max Second',
            facilities=[self.facility],
        )
        ineligible = self._create_assignment_physician(
            'night.builder.max.ineligible@example.com',
            'Night Builder Max Ineligible',
            facilities=[],
        )
        for physician in [first, second, ineligible]:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.night_settings = {
                'period_rules': [
                    {
                        'period_type': 'SCHEDULE_BLOCK',
                        'min_shifts': '2' if physician != ineligible else '0',
                        'min_penalty_weight': '50000',
                    }
                ],
                'min_consecutive_night_shifts': '2',
                'max_consecutive_night_shifts': '2',
                'max_consecutive_night_shifts_penalty_weight': '50000',
            }
            contract.save(update_fields=['night_settings', 'updated_at'])
        for day in [1, 2, 3, 4]:
            self._create_shift_instance(version, night_template, date(2026, 7, day))

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 707},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['unfilled_shift_count'], 0)
        for physician in [first, second]:
            night_dates = list(
                ScheduleShiftAssignment.objects.filter(
                    shift_instance__schedule_version=version,
                    shift_instance__shift_template=night_template,
                    physician=physician,
                )
                .order_by('shift_instance__date')
                .values_list('shift_instance__date', flat=True)
            )
            self.assertEqual(len(night_dates), 2)
            self.assertEqual(night_dates[1], night_dates[0] + timedelta(days=1))
        self.assertFalse(
            ScheduleShiftAssignment.objects.filter(
                shift_instance__schedule_version=version,
                shift_instance__shift_template=night_template,
                physician=ineligible,
            ).exists()
        )
        self.assertEqual(payload['debug']['max_consecutive_night_violations'], [])
        self.assertEqual(payload['debug']['night_block_assignment_rejections_by_reason'], {})

    def test_fresh_fill_block_priority_does_not_overload_minimum_one_contract(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 20))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=[],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        minimum_one = self._create_assignment_physician(
            'night.minimum.one@example.com',
            'Night Minimum One',
            facilities=[self.facility],
        )
        block_physicians = [
            self._create_assignment_physician(
                f'night.minimum.two.{index}@example.com',
                f'Night Minimum Two {index}',
                facilities=[self.facility],
            )
            for index in range(4)
        ]
        for physician in [minimum_one, *block_physicians]:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.night_settings = {
                'min_consecutive_night_shifts': (
                    '1' if physician == minimum_one else '2'
                ),
                'max_consecutive_night_shifts': (
                    '2' if physician == minimum_one else '4'
                ),
            }
            contract.save(update_fields=['night_settings', 'updated_at'])
        for day in range(1, 21):
            self._create_shift_instance(version, night_template, date(2026, 7, day))

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 919},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        initial_blocks = response.json()['debug']['night_block_debug_initial'][
            'night_blocks_assigned'
        ]
        initial_counts = {
            row['physician_id']: sum(block['length'] for block in row['blocks'])
            for row in initial_blocks
        }
        self.assertLessEqual(initial_counts.get(minimum_one.id, 0), 5)
        self.assertTrue(all(
            initial_counts.get(physician.id, 0) >= 3
            for physician in block_physicians
        ))

    def test_fresh_fill_reserves_scarce_eligible_capacity_for_workload_minimum(self):
        version = self._create_build_version(date(2027, 1, 1), date(2027, 1, 2))
        other_facility = Facility.objects.create(
            name='Other Hospital', short_name='Other', timezone='UTC',
        )
        shared_template = ShiftTemplate.objects.create(
            facility=self.facility, start_time=time(7, 0), end_time=time(16, 0),
            active_days_of_week=[], weekend_days=[], night_shift=False,
            default_staffing_count=1, active=True,
        )
        flexible_template = ShiftTemplate.objects.create(
            facility=other_facility, start_time=time(7, 0), end_time=time(16, 0),
            active_days_of_week=[], weekend_days=[], night_shift=False,
            default_staffing_count=1, active=True,
        )
        restricted = self._create_assignment_physician(
            'restricted@example.com', 'Restricted Physician', facilities=[self.facility],
        )
        flexible = self._create_assignment_physician(
            'flexible@example.com', 'Flexible Physician',
            facilities=[self.facility, other_facility],
        )
        for physician in (restricted, flexible):
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.workload_settings = {'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'units': 'SHIFTS',
                'min_value': '1', 'max_value': '1',
                'min_penalty_weight': '10000', 'max_penalty_weight': '10000',
            }]}
            contract.save(update_fields=['workload_settings', 'updated_at'])
        shared = self._create_shift_instance(version, shared_template, date(2027, 1, 1))
        flexible_only = self._create_shift_instance(version, flexible_template, date(2027, 1, 2))

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 919}, format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['initial_score'], 0)
        self.assertEqual(
            set(ScheduleShiftAssignment.objects.filter(
                shift_instance__schedule_version=version,
            ).values_list('shift_instance_id', 'physician_id')),
            {(shared.id, restricted.id), (flexible_only.id, flexible.id)},
        )

    def test_fresh_fill_builds_admin_designated_weekend_shift_blocks(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 9))
        weekend_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=[],
            weekend_days=['Wednesday', 'Thursday'],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physicians = [
            self._create_assignment_physician(
                f'configured.weekend.{index}@example.com',
                f'Configured Weekend {index}',
                facilities=[self.facility],
            )
            for index in range(2)
        ]
        for physician in physicians:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.weekend_settings = {
                'min_consecutive_weekend_shifts': '2',
                'min_consecutive_weekend_shifts_penalty_weight': '5000',
            }
            contract.save(update_fields=['weekend_settings', 'updated_at'])
        for shift_date in (
            date(2026, 7, 1), date(2026, 7, 2),
            date(2026, 7, 8), date(2026, 7, 9),
        ):
            self._create_shift_instance(version, weekend_template, shift_date)

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 929},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()['debug']['initial_score_breakdown']['weekend_score'],
            0.0,
        )

    def test_weekend_scoring_loads_adjacent_published_schedule_context(self):
        weekend_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=['Saturday', 'Sunday'],
            weekend_days=['Saturday', 'Sunday'],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'published.boundary@example.com',
            'Published Boundary',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.weekend_settings = {
            'min_consecutive_weekend_shifts': 2,
            'min_consecutive_weekend_shifts_penalty_weight': 10000,
            'max_consecutive_weekends': 3,
            'max_consecutive_weekends_penalty_weight': 10000,
        }
        contract.save(update_fields=['weekend_settings', 'updated_at'])

        previous_block = ScheduleBlock.objects.create(
            domain=self.domain,
            start_date=date(2026, 9, 1),
            end_date=date(2026, 10, 31),
            request_open_datetime=timezone.make_aware(datetime(2026, 7, 1, 12, 0)),
            request_close_datetime=timezone.make_aware(datetime(2026, 7, 15, 12, 0)),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )
        previous_version = ScheduleVersion.objects.create(
            schedule_block=previous_block,
            domain=self.domain,
            version_number=1,
            name='Published',
            status=ScheduleVersion.Status.ARCHIVED,
        )
        prior_instance = ScheduleShiftInstance.objects.create(
            schedule_block=previous_block,
            schedule_version=previous_version,
            shift_template=weekend_template,
            facility=self.facility,
            date=date(2026, 10, 31),
            start_datetime=timezone.make_aware(datetime(2026, 10, 31, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 10, 31, 19, 0)),
            required_staffing=1,
        )
        prior_run = OptimizerRun.objects.create(
            schedule_version=previous_version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=prior_instance,
            physician=physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=prior_run,
        )

        current_version = self._create_build_version(
            date(2026, 11, 1), date(2026, 11, 1),
        )
        current_instance = self._create_shift_instance(
            current_version, weekend_template, date(2026, 11, 1),
        )
        contracts = {physician.id: contract}

        context = _attach_published_weekend_context(
            current_version,
            [current_instance],
            contracts,
        )
        report = _weekend_volume_report(
            [current_instance],
            [physician],
            {current_instance.id: [physician.id]},
            contracts,
            details=True,
        )

        self.assertEqual(
            [instance.id for instance in context[physician.id]],
            [prior_instance.id],
        )
        self.assertEqual(report, {'score': 0, 'violations': []})

    def test_weekend_scoring_ignores_unknown_first_sunday_boundary(self):
        weekend_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=['Saturday', 'Sunday'],
            weekend_days=['Saturday', 'Sunday'],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'first.sunday.boundary@example.com',
            'First Sunday Boundary',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.weekend_settings = {
            'min_consecutive_weekend_shifts': 2,
            'min_consecutive_weekend_shifts_penalty_weight': 10000,
        }
        contract.save(update_fields=['weekend_settings', 'updated_at'])

        current_version = self._create_build_version(
            date(2026, 11, 1), date(2026, 11, 30),
        )
        current_instance = self._create_shift_instance(
            current_version, weekend_template, date(2026, 11, 1),
        )
        contracts = {physician.id: contract}

        context = _attach_published_weekend_context(
            current_version,
            [current_instance],
            contracts,
        )
        report = _weekend_volume_report(
            [current_instance],
            [physician],
            {current_instance.id: [physician.id]},
            contracts,
            details=True,
        )

        self.assertEqual(context, {})
        self.assertEqual(report, {'score': 0, 'violations': []})

    def test_weekend_boundary_context_is_isolated_by_domain(self):
        other_region = Region.objects.create(
            organization=self.domain.region.organization,
            name='Other Region',
        )
        other_domain = Domain.objects.create(
            region=other_region,
            name='Physician',
            active=True,
        )
        ScheduleBlock.objects.create(
            domain=other_domain,
            start_date=date(2026, 10, 1),
            end_date=date(2026, 10, 31),
            request_open_datetime=timezone.make_aware(
                datetime(2026, 8, 1, 12, 0)
            ),
            request_close_datetime=timezone.make_aware(
                datetime(2026, 8, 15, 12, 0)
            ),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )
        weekend_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=['Sunday'],
            weekend_days=['Sunday'],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'domain.boundary@example.com',
            'Domain Boundary',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.weekend_settings = {
            'min_consecutive_weekend_shifts': 2,
            'min_consecutive_weekend_shifts_penalty_weight': 10000,
        }
        contract.save(update_fields=['weekend_settings', 'updated_at'])
        current_version = self._create_build_version(
            date(2026, 11, 1), date(2026, 11, 30),
        )
        current_instance = self._create_shift_instance(
            current_version, weekend_template, date(2026, 11, 1),
        )
        contracts = {physician.id: contract}

        context = _attach_published_weekend_context(
            current_version,
            [current_instance],
            contracts,
        )
        report = _weekend_volume_report(
            [current_instance],
            [physician],
            {current_instance.id: [physician.id]},
            contracts,
            details=True,
        )

        self.assertEqual(context, {})
        self.assertIsNone(
            getattr(current_instance, '_published_boundary_date_range')
        )
        self.assertEqual(report, {'score': 0, 'violations': []})

    def test_chronological_fresh_fill_respects_configured_max_days_in_row(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 6))
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=[],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physicians = [
            self._create_assignment_physician(
                f'max.days.constructor.{index}@example.com',
                f'Max Days Constructor {index}',
                facilities=[self.facility],
            )
            for index in range(2)
        ]
        for physician in physicians:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.workload_settings = {
                'max_days_in_row': '2',
                'max_days_in_row_penalty_weight': '10000',
            }
            contract.save(update_fields=['workload_settings', 'updated_at'])
        for day in range(1, 7):
            self._create_shift_instance(version, day_template, date(2026, 7, day))

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 939},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()['debug']['initial_score_breakdown'][
                'consecutive_days_score'
            ],
            0.0,
        )

    def test_night_block_builder_preserves_manual_night_assignment(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 3))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday', 'Friday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        manual = self._create_assignment_physician(
            'night.builder.manual@example.com',
            'Night Builder Manual',
            facilities=[self.facility],
        )
        backup = self._create_assignment_physician(
            'night.builder.backup@example.com',
            'Night Builder Backup',
            facilities=[self.facility],
        )
        for physician in [manual, backup]:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.night_settings = {
                'period_rules': [
                    {
                        'period_type': 'SCHEDULE_BLOCK',
                        'min_shifts': '2',
                        'min_penalty_weight': '50000',
                    }
                ],
                'min_consecutive_night_shifts': '2',
                'max_consecutive_night_shifts': '3',
            }
            contract.save(update_fields=['night_settings', 'updated_at'])
        first_night = self._create_shift_instance(version, night_template, date(2026, 7, 1))
        for day in [2, 3]:
            self._create_shift_instance(version, night_template, date(2026, 7, day))
        manual_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=first_night,
            physician=manual,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 808},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        manual_assignment.refresh_from_db()
        self.assertEqual(manual_assignment.shift_instance_id, first_night.id)
        self.assertEqual(manual_assignment.physician_id, manual.id)
        manual_night_count = ScheduleShiftAssignment.objects.filter(
            shift_instance__schedule_version=version,
            shift_instance__shift_template=night_template,
            physician=manual,
        ).count()
        self.assertGreaterEqual(manual_night_count, 1)

    def test_optimizer_reruns_create_history_and_active_view_does_not_overstaff(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'idempotent{index}@example.com',
                f'Idempotent {index}',
                facilities=[self.facility],
            )

        first_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )
        first_run = OptimizerRun.objects.get(schedule_version=version, run_number=1)
        first_assignment_count = ScheduleShiftAssignment.objects.filter(
            shift_instance__schedule_version=version,
            optimizer_run=first_run,
        ).count()
        second_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(OptimizerRun.objects.filter(schedule_version=version).count(), 2)
        second_run = OptimizerRun.objects.get(schedule_version=version, run_number=2)
        self.assertFalse(OptimizerRun.objects.get(id=first_run.id).is_active)
        self.assertTrue(second_run.is_active)
        self.assertEqual(second_response.json()['assignments_made'], first_assignment_count)
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(
                shift_instance__schedule_version=version,
                optimizer_run=first_run,
            ).count(),
            first_assignment_count,
        )
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(
                shift_instance__schedule_version=version,
                optimizer_run=second_run,
            ).count(),
            first_assignment_count,
        )
        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}'
        )
        self.assertEqual(context_response.status_code, 200)
        for instance in context_response.json()['shift_instances']:
            self.assertLessEqual(instance['assigned_count'], instance['required_staffing'])
            self.assertEqual(instance['assigned_count'], instance['required_staffing'])

    def test_optimizer_seed_is_stored_and_returned_in_summary_debug(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'seeded{index}@example.com',
                f'Seeded {index}',
                facilities=[self.facility],
            )

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 12345},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        optimizer_run = OptimizerRun.objects.get(id=payload['optimizer_run_id'])
        self.assertEqual(payload['seed'], 12345)
        self.assertEqual(payload['debug']['seed'], 12345)
        self.assertEqual(optimizer_run.seed, 12345)
        self.assertEqual(optimizer_run.optimizer_summary['seed'], 12345)
        self.assertEqual(optimizer_run.optimizer_debug['seed'], 12345)

    def test_optimizer_same_seed_reproduces_assignment_signature(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(5):
            self._create_assignment_physician(
                f'replay{index}@example.com',
                f'Replay {index}',
                facilities=[self.facility],
            )

        first_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 20260709},
            format='json',
        )
        second_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 20260709},
            format='json',
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        first_run = OptimizerRun.objects.get(id=first_response.json()['optimizer_run_id'])
        second_run = OptimizerRun.objects.get(id=second_response.json()['optimizer_run_id'])
        self.assertEqual(
            self._optimizer_run_signature(first_run),
            self._optimizer_run_signature(second_run),
        )

    def test_optimizer_different_seeds_produce_different_assignment_signature(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(7):
            self._create_assignment_physician(
                f'diverse{index}@example.com',
                f'Diverse {index}',
                facilities=[self.facility],
            )

        first_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 101},
            format='json',
        )
        second_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 202},
            format='json',
        )

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        first_run = OptimizerRun.objects.get(id=first_response.json()['optimizer_run_id'])
        second_run = OptimizerRun.objects.get(id=second_response.json()['optimizer_run_id'])
        self.assertNotEqual(
            self._optimizer_run_signature(first_run),
            self._optimizer_run_signature(second_run),
        )

    def test_optimizer_generated_seeds_are_distinct_for_repeated_runs(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(5):
            self._create_assignment_physician(
                f'generatedseed{index}@example.com',
                f'Generated Seed {index}',
                facilities=[self.facility],
            )

        first_response = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', format='json')
        second_response = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', format='json')
        third_response = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', format='json')

        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        self.assertEqual(third_response.status_code, 200)
        seeds = {
            first_response.json()['seed'],
            second_response.json()['seed'],
            third_response.json()['seed'],
        }
        self.assertEqual(len(seeds), 3)

    def test_activating_prior_optimizer_run_switches_active_summary(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'activate{index}@example.com',
                f'Activate {index}',
                facilities=[self.facility],
            )

        first_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            format='json',
        )
        second_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            format='json',
        )
        self.assertEqual(first_response.status_code, 200)
        self.assertEqual(second_response.status_code, 200)
        run_one = OptimizerRun.objects.get(schedule_version=version, run_number=1)
        run_two = OptimizerRun.objects.get(schedule_version=version, run_number=2)

        activate_response = self.client.post(f'/api/optimizer-runs/{run_one.id}/activate/')

        self.assertEqual(activate_response.status_code, 200)
        run_one.refresh_from_db()
        run_two.refresh_from_db()
        self.assertTrue(run_one.is_active)
        self.assertFalse(run_two.is_active)
        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}'
        )
        self.assertEqual(context_response.status_code, 200)
        context_payload = context_response.json()
        self.assertEqual(context_payload['selected_optimizer_run']['id'], run_one.id)
        self.assertEqual(context_payload['optimizer_summary']['optimizer_run_id'], run_one.id)

    def test_optimizer_run_violation_report_uses_selected_or_active_run(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(3):
            self._create_assignment_physician(
                f'runreport{index}@example.com',
                f'Run Report {index}',
                facilities=[self.facility],
            )
        self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', format='json')
        self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', format='json')
        active_run = OptimizerRun.objects.get(schedule_version=version, is_active=True)
        run_one = OptimizerRun.objects.get(schedule_version=version, run_number=1)

        active_response = self.client.get(f'/api/schedule-versions/{version.id}/violation-report/')
        selected_response = self.client.get(f'/api/optimizer-runs/{run_one.id}/violations/')

        self.assertEqual(active_response.status_code, 200)
        self.assertEqual(selected_response.status_code, 200)
        self.assertEqual(active_response.json()['optimizer_run']['id'], active_run.id)
        self.assertEqual(selected_response.json()['optimizer_run']['id'], run_one.id)
        self.assertEqual(selected_response.json()['schedule_version']['id'], version.id)

    def test_build_context_with_optimizer_run_id_loads_exact_run_without_activating(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(6):
            self._create_assignment_physician(
                f'viewrun{index}@example.com',
                f'View Run {index}',
                facilities=[self.facility],
            )
        first_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 101},
            format='json',
        )
        second_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 202},
            format='json',
        )
        run_one = OptimizerRun.objects.get(id=first_response.json()['optimizer_run_id'])
        run_two = OptimizerRun.objects.get(id=second_response.json()['optimizer_run_id'])
        self.assertTrue(run_two.is_active)

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?optimizer_run_id={run_one.id}'
        )

        self.assertEqual(context_response.status_code, 200)
        payload = context_response.json()
        self.assertEqual(payload['selected_optimizer_run']['id'], run_one.id)
        self.assertEqual(payload['run_state']['viewed_run_id'], run_one.id)
        self.assertEqual(payload['run_state']['active_run_id'], run_two.id)
        self.assertFalse(payload['run_state']['viewed_run_is_editable'])
        self.assertTrue(payload['run_state']['viewed_run_can_activate'])
        self.assertTrue(payload['run_state']['viewed_run_can_copy'])
        self.assertTrue(payload['run_state']['viewed_run_can_be_optimizer_source'])
        self.assertEqual(payload['optimizer_summary']['optimizer_run_id'], run_one.id)
        self.assertEqual(
            {
                (assignment['shift_instance'], assignment['physician'])
                for instance in payload['shift_instances']
                for assignment in instance['assignments']
            },
            set(self._optimizer_run_signature(run_one)),
        )
        run_one.refresh_from_db()
        run_two.refresh_from_db()
        self.assertFalse(run_one.is_active)
        self.assertTrue(run_two.is_active)

    def test_build_context_without_optimizer_run_id_loads_active_run(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(5):
            self._create_assignment_physician(
                f'activerun{index}@example.com',
                f'Active Run {index}',
                facilities=[self.facility],
            )
        self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', data={'seed': 11}, format='json')
        second_response = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', data={'seed': 22}, format='json')
        active_run = OptimizerRun.objects.get(id=second_response.json()['optimizer_run_id'])

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/'
        )

        self.assertEqual(context_response.status_code, 200)
        self.assertEqual(context_response.json()['selected_optimizer_run']['id'], active_run.id)
        self.assertEqual(context_response.json()['run_state']['viewed_run_id'], active_run.id)
        self.assertEqual(context_response.json()['run_state']['active_run_id'], active_run.id)
        self.assertTrue(context_response.json()['run_state']['viewed_run_is_editable'])

    def test_delete_inactive_optimizer_run_removes_only_that_run_assignments(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(5):
            self._create_assignment_physician(
                f'deleterun{index}@example.com',
                f'Delete Run {index}',
                facilities=[self.facility],
            )
        first_response = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', data={'seed': 301}, format='json')
        second_response = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', data={'seed': 302}, format='json')
        run_one = OptimizerRun.objects.get(id=first_response.json()['optimizer_run_id'])
        run_two = OptimizerRun.objects.get(id=second_response.json()['optimizer_run_id'])
        self.assertTrue(run_two.is_active)
        run_one_assignment_count = ScheduleShiftAssignment.objects.filter(optimizer_run=run_one).count()
        run_two_assignment_count = ScheduleShiftAssignment.objects.filter(optimizer_run=run_two).count()

        delete_response = self.client.delete(f'/api/optimizer-runs/{run_one.id}/')

        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(OptimizerRun.objects.filter(id=run_one.id).exists())
        self.assertFalse(ScheduleShiftAssignment.objects.filter(optimizer_run=run_one).exists())
        self.assertEqual(ScheduleShiftAssignment.objects.filter(optimizer_run=run_two).count(), run_two_assignment_count)
        self.assertEqual(delete_response.json()['assignments_deleted'], run_one_assignment_count)
        self.assertEqual(delete_response.json()['deleted_run_ids'], [run_one.id])
        self.assertEqual(delete_response.json()['skipped_run_ids'], [])
        run_two.refresh_from_db()
        self.assertTrue(run_two.is_active)

    def test_scheduler_comment_can_only_be_edited_on_active_completed_run(self):
        version = self._create_build_version()
        inactive_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
        )
        active_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )

        response = self.client.patch(
            f'/api/optimizer-runs/{active_run.id}/',
            data={'scheduler_comment': 'Raised the Berkeley night maximum penalty.'},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        active_run.refresh_from_db()
        self.assertEqual(
            active_run.scheduler_comment,
            'Raised the Berkeley night maximum penalty.',
        )
        self.assertEqual(active_run.scheduler_comment_updated_by, self.scheduler_user)
        self.assertIsNotNone(active_run.scheduler_comment_updated_at)
        self.assertEqual(
            response.json()['scheduler_comment_updated_by_name'],
            'Build Scheduler',
        )

        inactive_response = self.client.patch(
            f'/api/optimizer-runs/{inactive_run.id}/',
            data={'scheduler_comment': 'This should not save.'},
            format='json',
        )
        self.assertEqual(inactive_response.status_code, 400)
        inactive_run.refresh_from_db()
        self.assertEqual(inactive_run.scheduler_comment, '')

    def test_delete_active_optimizer_run_fails(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'active-delete{index}@example.com',
                f'Active Delete {index}',
                facilities=[self.facility],
            )
        response = self.client.post(f'/api/schedule-versions/{version.id}/run-optimizer/', data={'seed': 401}, format='json')
        active_run = OptimizerRun.objects.get(id=response.json()['optimizer_run_id'])

        delete_response = self.client.delete(f'/api/optimizer-runs/{active_run.id}/')

        self.assertEqual(delete_response.status_code, 400)
        self.assertEqual(
            delete_response.json()['detail'],
            'Cannot delete active optimizer run. Activate another run first.',
        )
        self.assertTrue(OptimizerRun.objects.filter(id=active_run.id).exists())

    def test_delete_currently_viewed_inactive_run_is_blocked_with_reason(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        viewed_run = OptimizerRun.objects.create(
            schedule_version=version, run_number=1,
            status=OptimizerRun.Status.COMPLETED, final_score=100,
        )
        active_run = OptimizerRun.objects.create(
            schedule_version=version, run_number=2,
            status=OptimizerRun.Status.COMPLETED, final_score=50, is_active=True,
        )

        response = self.client.delete(
            f'/api/optimizer-runs/{viewed_run.id}/?viewed_run_id={viewed_run.id}',
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['skipped_run_ids'], [
            {'id': viewed_run.id, 'reason': 'viewed_run'},
        ])
        self.assertEqual(response.json()['next_viewed_run_id'], viewed_run.id)
        self.assertTrue(OptimizerRun.objects.filter(id=viewed_run.id).exists())
        self.assertTrue(OptimizerRun.objects.filter(id=active_run.id).exists())

    def test_delete_optimizer_source_run_is_blocked_until_child_finishes(self):
        version = self._create_build_version()
        source_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.COMPLETED,
            seed=1401,
        )
        child_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=2,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            seed=1402,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            started_from_run=source_run,
            started_from_run_number=source_run.run_number,
        )
        OptimizerControl.objects.create(
            token='00000000-0000-0000-0000-000000001402',
            schedule_version=version,
            created_by=self.scheduler_user,
            optimizer_run=child_run,
            source_run=source_run,
        )

        response = self.client.delete(f'/api/optimizer-runs/{source_run.id}/')

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['skipped_run_ids'], [
            {'id': source_run.id, 'reason': 'optimizer_source'},
        ])
        self.assertTrue(OptimizerRun.objects.filter(id=source_run.id).exists())

    def test_bulk_delete_removes_eligible_runs_and_skips_protected_runs(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id}, format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        shift_instance = ScheduleShiftInstance.objects.filter(
            schedule_version=version,
        ).first()
        physician = self._create_assignment_physician(
            'bulk-delete@example.com', 'Bulk Delete', facilities=[self.facility],
        )
        active_run = OptimizerRun.objects.create(
            schedule_version=version, run_number=1,
            status=OptimizerRun.Status.COMPLETED, final_score=10, is_active=True,
        )
        viewed_run = OptimizerRun.objects.create(
            schedule_version=version, run_number=2,
            status=OptimizerRun.Status.COMPLETED, final_score=20,
        )
        completed_run = OptimizerRun.objects.create(
            schedule_version=version, run_number=3,
            status=OptimizerRun.Status.COMPLETED, final_score=30,
        )
        failed_run = OptimizerRun.objects.create(
            schedule_version=version, run_number=4,
            status=OptimizerRun.Status.FAILED,
        )
        running_run = OptimizerRun.objects.create(
            schedule_version=version, run_number=5,
            status=OptimizerRun.Status.RUNNING,
        )
        for run in (active_run, viewed_run, completed_run, failed_run, running_run):
            ScheduleShiftAssignment.objects.create(
                shift_instance=shift_instance, physician=physician,
                optimizer_run=run,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            )

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/optimizer-runs/bulk-delete/',
            data={
                'run_ids': [
                    active_run.id, viewed_run.id, completed_run.id,
                    failed_run.id, running_run.id,
                ],
                'viewed_run_id': viewed_run.id,
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(
            set(payload['deleted_run_ids']), {completed_run.id, failed_run.id},
        )
        self.assertEqual(payload['next_viewed_run_id'], viewed_run.id)
        self.assertEqual(
            {row['id']: row['reason'] for row in payload['skipped_run_ids']},
            {
                active_run.id: 'active_run',
                viewed_run.id: 'viewed_run',
                running_run.id: 'running',
            },
        )
        self.assertFalse(OptimizerRun.objects.filter(
            id__in=[completed_run.id, failed_run.id],
        ).exists())
        self.assertFalse(ScheduleShiftAssignment.objects.filter(
            optimizer_run_id__in=[completed_run.id, failed_run.id],
        ).exists())
        self.assertEqual(OptimizerRun.objects.filter(
            id__in=[active_run.id, viewed_run.id, running_run.id],
        ).count(), 3)
        self.assertEqual(ScheduleVersion.objects.filter(id=version.id).count(), 1)
        self.assertTrue(ScheduleShiftInstance.objects.filter(id=shift_instance.id).exists())

    def test_delete_failed_optimizer_run_succeeds_without_touching_active_run(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'failed-delete{index}@example.com',
                f'Failed Delete {index}',
                facilities=[self.facility],
            )
        completed_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 451},
            format='json',
        )
        active_run = OptimizerRun.objects.get(id=completed_response.json()['optimizer_run_id'])
        active_assignment_count = ScheduleShiftAssignment.objects.filter(optimizer_run=active_run).count()
        failed_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=active_run.run_number + 1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.FAILED,
            seed=452,
        )
        failed_assignment = ScheduleShiftAssignment.objects.filter(optimizer_run=active_run).first()
        if failed_assignment is not None:
            failed_assignment.id = None
            failed_assignment.optimizer_run = failed_run
            failed_assignment.assignment_source = ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
            failed_assignment.save()

        delete_response = self.client.delete(f'/api/optimizer-runs/{failed_run.id}/')

        self.assertEqual(delete_response.status_code, 200)
        self.assertFalse(OptimizerRun.objects.filter(id=failed_run.id).exists())
        active_run.refresh_from_db()
        self.assertTrue(active_run.is_active)
        self.assertEqual(ScheduleShiftAssignment.objects.filter(optimizer_run=active_run).count(), active_assignment_count)

    def test_delete_fresh_running_optimizer_run_is_blocked(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        running_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            seed=453,
        )

        delete_response = self.client.delete(f'/api/optimizer-runs/{running_run.id}/')

        self.assertEqual(delete_response.status_code, 400)
        self.assertTrue(OptimizerRun.objects.filter(id=running_run.id).exists())

    def test_build_context_ignores_failed_latest_optimizer_run(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'failed-latest{index}@example.com',
                f'Failed Latest {index}',
                facilities=[self.facility],
            )
        completed_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 501},
            format='json',
        )
        active_run = OptimizerRun.objects.get(id=completed_response.json()['optimizer_run_id'])
        failed_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=active_run.run_number + 1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.FAILED,
            seed=999,
        )

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?optimizer_run_id={failed_run.id}'
        )

        self.assertEqual(context_response.status_code, 200)
        payload = context_response.json()
        self.assertEqual(payload['selected_optimizer_run']['id'], active_run.id)
        self.assertNotEqual(payload['selected_optimizer_run']['id'], failed_run.id)
        active_run.refresh_from_db()
        self.assertTrue(active_run.is_active)

    def test_stale_running_optimizer_run_is_marked_failed_and_ignored(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        stale_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            seed=111,
        )
        OptimizerRun.objects.filter(id=stale_run.id).update(
            created_at=timezone.now() - timedelta(minutes=11)
        )

        context_response = self.client.get(f'/api/schedule-blocks/{self.block.id}/build/')

        self.assertEqual(context_response.status_code, 200)
        stale_run.refresh_from_db()
        self.assertEqual(stale_run.status, OptimizerRun.Status.FAILED)
        self.assertFalse(stale_run.is_active)
        self.assertIsNone(context_response.json()['selected_optimizer_run'])

    def test_concurrent_optimizer_run_is_blocked(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        running_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            created_by=self.scheduler_user,
            status=OptimizerRun.Status.RUNNING,
            seed=222,
        )

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            format='json',
        )

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['optimizer_run_id'], running_run.id)
        running_run.refresh_from_db()
        self.assertEqual(running_run.status, OptimizerRun.Status.RUNNING)

    def test_optimizer_timeout_is_completed_and_does_not_replace_previous_active_run(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(4):
            self._create_assignment_physician(
                f'timeout-safe{index}@example.com',
                f'Timeout Safe {index}',
                facilities=[self.facility],
            )
        completed_response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 601},
            format='json',
        )
        active_run = OptimizerRun.objects.get(id=completed_response.json()['optimizer_run_id'])

        with patch('apps.scheduling.optimizer.MAX_RUNTIME_SECONDS', 0):
            timeout_response = self.client.post(
                f'/api/schedule-versions/{version.id}/run-optimizer/',
                data={'seed': 602},
                format='json',
            )

        self.assertEqual(timeout_response.status_code, 200)
        timeout_payload = timeout_response.json()
        self.assertTrue(timeout_payload['timed_out'])
        self.assertEqual(
            timeout_payload['message'],
            'Optimizer completed at the search limit without finding a better schedule. '
            'This run was saved for comparison; the previous active run was preserved.',
        )
        self.assertFalse(timeout_payload['debug']['night_block_builder_enabled'])
        self.assertTrue(timeout_payload['debug']['night_block_builder_skipped'])
        self.assertEqual(
            timeout_payload['debug']['night_block_builder_disabled_reason'],
            'Disabled after runtime regression',
        )
        self.assertEqual(timeout_payload['debug']['pairwise_rescan_rounds'], 0)
        self.assertEqual(timeout_payload['debug']['pairwise_candidates_considered'], 0)
        timeout_run = OptimizerRun.objects.get(id=timeout_payload['optimizer_run_id'])
        self.assertEqual(timeout_run.status, OptimizerRun.Status.COMPLETED)
        self.assertFalse(timeout_run.is_active)
        self.assertEqual(
            timeout_run.notes,
            'Search limit reached without improvement; run saved for comparison. '
            'Previous active run preserved.',
        )
        active_run.refresh_from_db()
        self.assertTrue(active_run.is_active)

    def test_optimizer_balances_unbalanced_workload_scoring(self):
        self.day_template.default_staffing_count = 1
        self.day_template.save(update_fields=['default_staffing_count'])
        self.overnight_template.active = False
        self.overnight_template.save(update_fields=['active'])
        ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Tuesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        first = self._create_assignment_physician(
            'able.improvement@example.com',
            'Able Improvement',
            facilities=[self.facility],
        )
        second = self._create_assignment_physician(
            'baker.improvement@example.com',
            'Baker Improvement',
            facilities=[self.facility],
        )
        for physician in [first, second]:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.workload_settings = {
                'period_rules': [
                    {
                        'units': 'HOURS',
                        'min_value': '9',
                        'max_value': '9',
                    }
                ]
            }
            contract.save(update_fields=['workload_settings', 'updated_at'])

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['final_rest_violations'], 0)
        self.assertEqual(payload['final_overlap_violations'], 0)
        self.assertEqual(payload['final_duplicate_violations'], 0)
        self.assertEqual(payload['final_overstaffed_violations'], 0)
        self.assertIn('workload_score', payload['score_breakdown'])
        self.assertIn('consecutive_days_score', payload['score_breakdown'])
        self.assertIn('same_shift_score', payload['score_breakdown'])
        self.assertIn('night_score', payload['score_breakdown'])
        self.assertIn('weekend_score', payload['score_breakdown'])
        self.assertIn('facility_distribution_score', payload['score_breakdown'])
        self.assertIn('same_shift_violations_count', payload)
        self.assertIn('same_shift_violations_initial', payload['debug'])
        self.assertIn('same_shift_violations_final', payload['debug'])
        self.assertIn('same_shift_fix_attempts', payload['debug'])
        self.assertIn('same_shift_fix_valid_alternatives', payload['debug'])
        self.assertIn('same_shift_fix_improvements', payload['debug'])
        self.assertIn('same_shift_violations', payload['debug'])
        self.assertIn('night_violations_count', payload)
        self.assertIn('total_night_shifts', payload)
        self.assertIn('max_nights_assigned_to_one_physician', payload)
        self.assertIn('night_fix_improvements', payload)
        self.assertIn('night_score_initial', payload['debug'])
        self.assertIn('night_score_final', payload['debug'])
        self.assertIn('night_fix_attempts', payload['debug'])
        self.assertIn('night_fix_valid_alternatives', payload['debug'])
        self.assertIn('night_violations', payload['debug'])
        self.assertIn('night_blocks_by_physician', payload['debug'])
        self.assertIn('isolated_night_count', payload['debug'])
        self.assertIn('night_blocks_count', payload['debug'])
        self.assertIn('average_night_block_length', payload['debug'])
        self.assertIn('max_night_block_length', payload['debug'])
        self.assertIn('post_night_recovery_violations_count', payload['debug'])
        self.assertIn('next_night_block_recovery_violations_count', payload['debug'])
        self.assertIn('night_block_assignment_attempts', payload['debug'])
        self.assertIn('night_block_assignment_successes', payload['debug'])
        self.assertIn('nonnight_assignments_blocked_by_recovery', payload['debug'])
        self.assertIn('nonnight_assignments_allowed_despite_recovery', payload['debug'])
        self.assertLessEqual(payload['final_score'], payload['initial_score'])
        self.assertIn('phase_order', payload['debug'])
        self.assertIn('phase_passes_run', payload['debug'])
        self.assertIn('phase_attempts', payload['debug'])
        self.assertIn('phase_improvements', payload['debug'])
        self.assertIn('request_repair_attempts', payload['debug'])
        self.assertIn('request_repair_improvements', payload['debug'])
        self.assertIn('night_minimum_repair_attempts', payload['debug'])
        self.assertIn('night_minimum_repair_improvements', payload['debug'])
        self.assertIn('post_night_recovery_repair_attempts', payload['debug'])
        self.assertIn('post_night_recovery_repair_improvements', payload['debug'])
        self.assertIn('workload_repair_attempts', payload['debug'])
        self.assertIn('workload_repair_improvements', payload['debug'])
        self.assertIn('workload_over_range_count_initial', payload['debug'])
        self.assertIn('workload_under_range_count_initial', payload['debug'])
        self.assertIn('workload_over_range_count_final', payload['debug'])
        self.assertIn('workload_under_range_count_final', payload['debug'])
        self.assertIn('workload_candidate_moves_considered', payload['debug'])
        self.assertIn('workload_candidate_swaps_considered', payload['debug'])
        self.assertIn('workload_moves_accepted', payload['debug'])
        self.assertIn('workload_swaps_accepted', payload['debug'])
        self.assertIn('workload_minimum_repair', payload['debug']['phase_order'])
        self.assertIn('workload_minimum_repair_physicians_considered', payload['debug'])
        self.assertIn('workload_minimum_repair_candidates_considered', payload['debug'])
        self.assertIn('workload_minimum_repair_accepts', payload['debug'])
        self.assertIn('workload_minimum_repair_best_delta', payload['debug'])
        self.assertIn('workload_minimum_repair_rejected_reasons', payload['debug'])
        self.assertIn('workload_minimum_repair_turner_summary', payload['debug'])
        self.assertIn('workload_score_initial', payload['debug'])
        self.assertIn('workload_score_final', payload['debug'])
        self.assertIn('final_plateau_repair', payload['debug']['phase_order'])
        self.assertIn('final_plateau_repair_attempts', payload['debug'])
        self.assertIn('final_plateau_repair_accepts', payload['debug'])
        self.assertIn('workload_micro_repairs_attempted', payload['debug'])
        self.assertIn('workload_micro_repairs_accepted', payload['debug'])
        self.assertIn('workload_micro_repair_best_delta', payload['debug'])
        self.assertIn('workload_micro_repair_best_rejected_reason', payload['debug'])
        self.assertIn('workload_micro_repair_accepted_details', payload['debug'])
        self.assertIn('over_max_physicians_considered', payload['debug'])
        self.assertIn('night_recovery_repairs_attempted', payload['debug'])
        self.assertIn('night_recovery_repairs_accepted', payload['debug'])
        self.assertIn('pairwise_swaps_attempted', payload['debug'])
        self.assertIn('pairwise_swaps_accepted', payload['debug'])
        self.assertIn('best_pairwise_swap_delta', payload['debug'])
        self.assertIn('accepted_pairwise_swap_details', payload['debug'])
        self.assertIn('score_before_final_plateau_repair', payload['debug'])
        self.assertIn('score_after_final_plateau_repair', payload['debug'])
        self.assertIn('final_plateau_repair_reason', payload['debug'])
        self.assertLessEqual(
            payload['debug']['score_after_final_plateau_repair'],
            payload['debug']['score_before_final_plateau_repair'],
        )
        if payload['debug']['final_plateau_repair_accepts']:
            self.assertLess(
                payload['debug']['score_after_final_plateau_repair'],
                payload['debug']['score_before_final_plateau_repair'],
            )
        self.assertIn('general_swap_attempts', payload['debug'])
        self.assertIn('general_swap_improvements', payload['debug'])
        self.assertIn('stopped_reason', payload['debug'])
        self.assertIn('runtime_seconds', payload['debug'])
        self.assertEqual(payload['score_breakdown']['workload_score'], 0)
        if payload['debug']['workload_over_range_count_initial'] > 0:
            self.assertGreater(payload['iterations_run'], 0)
            self.assertGreater(payload['debug']['workload_repair_attempts'], 0)
        if payload['debug']['phase_attempts']['general_hill_climb_swaps'] > 0:
            self.assertGreater(payload['debug']['general_swap_attempts'], 0)
        if payload['score_breakdown']['same_shift_score'] > 0:
            self.assertGreater(payload['debug']['same_shift_fix_attempts'], 0)
        if payload['iterations_run'] > 0:
            self.assertGreater(payload['debug']['reassignment_moves_attempted'], 0)
        assigned_counts = dict(
            ScheduleShiftAssignment.objects.filter(shift_instance__schedule_version=version)
            .values('physician_id')
            .annotate(row_count=Count('id'))
            .values_list('physician_id', 'row_count')
        )
        self.assertEqual(assigned_counts[first.id], 1)
        self.assertEqual(assigned_counts[second.id], 1)

    def test_workload_minimum_repair_transfers_from_in_range_owner(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 6))
        ten_hour = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(17, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            default_staffing_count=1,
            active=True,
        )
        turner = self._create_assignment_physician(
            'minimum.turner@example.com', 'Turner', facilities=[self.facility],
        )
        donor = self._create_assignment_physician(
            'minimum.donor@example.com', 'Minimum Donor', facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=turner)
        contract.workload_settings = {'period_rules': [{
            'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
            'min_value': '20', 'max_value': '30',
            'min_penalty_weight': '10000', 'max_penalty_weight': '10000',
        }]}
        contract.save(update_fields=['workload_settings', 'updated_at'])
        contract = Contract.objects.get(user_assignments__physician=donor)
        contract.workload_settings = {'period_rules': [{
            'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
            'min_value': '40', 'max_value': '50',
            'min_penalty_weight': '10000', 'max_penalty_weight': '10000',
        }]}
        contract.save(update_fields=['workload_settings', 'updated_at'])
        instances = [
            self._create_shift_instance(version, ten_hour, date(2026, 7, day))
            for day in range(1, 7)
        ]
        source = OptimizerRun.objects.create(
            schedule_version=version, run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('100000'), is_active=True,
        )
        for index, instance in enumerate(instances):
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=turner if index == 0 else donor,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
                optimizer_run=source,
            )

        with patch('apps.scheduling.optimizer.SAFE_BASELINE_PHASE_PASSES', 0):
            response = self.client.post(
                f'/api/schedule-versions/{version.id}/run-optimizer/',
                data={
                    'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                    'currently_viewed_run_id': source.id,
                    'seed': 709,
                },
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        debug = payload['debug']
        self.assertGreater(debug['workload_minimum_repair_accepts'], 0)
        self.assertLess(debug['workload_minimum_repair_best_delta'], 0)
        self.assertTrue(debug['workload_minimum_repair_turner_summary']['accepts'])
        candidate_run = OptimizerRun.objects.get(id=payload['optimizer_run_id'])
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=candidate_run, physician=turner,
            ).count(),
            2,
        )
        self.assertEqual(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=source, physician=turner,
            ).count(),
            1,
        )

    def test_workload_minimum_repair_rejects_equal_tradeoff_and_preserves_lock(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 3))
        ten_hour = ShiftTemplate.objects.create(
            facility=self.facility, start_time=time(7, 0), end_time=time(17, 0),
            active_days_of_week=['Wednesday'], weekend_days=[],
            default_staffing_count=1, active=True,
        )
        turner = self._create_assignment_physician(
            'locked.turner@example.com', 'Turner Locked', facilities=[self.facility],
        )
        donor = self._create_assignment_physician(
            'locked.donor@example.com', 'Locked Donor', facilities=[self.facility],
        )
        for physician in (turner, donor):
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.workload_settings = {'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                'min_value': '20', 'max_value': '30',
                'min_penalty_weight': '10000', 'max_penalty_weight': '10000',
            }]}
            contract.save(update_fields=['workload_settings', 'updated_at'])
        instances = [
            self._create_shift_instance(version, ten_hour, date(2026, 7, day))
            for day in range(1, 4)
        ]
        source = OptimizerRun.objects.create(
            schedule_version=version, run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('100000'), is_active=True,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instances[0], physician=turner,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=source,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instances[1], physician=donor,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=source, is_locked=True,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instances[2], physician=donor,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=source,
        )

        with patch('apps.scheduling.optimizer.SAFE_BASELINE_PHASE_PASSES', 0):
            response = self.client.post(
                f'/api/schedule-versions/{version.id}/run-optimizer/',
                data={
                    'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                    'currently_viewed_run_id': source.id,
                    'seed': 711,
                },
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        debug = payload['debug']
        self.assertEqual(debug['workload_minimum_repair_accepts'], 0)
        self.assertGreater(
            debug['workload_minimum_repair_rejected_reasons'].get(
                'donor_workload_tradeoff', 0,
            ),
            0,
        )
        candidate_run = OptimizerRun.objects.get(id=payload['optimizer_run_id'])
        self.assertTrue(ScheduleShiftAssignment.objects.filter(
            optimizer_run=candidate_run, shift_instance=instances[1],
            physician=donor, is_locked=True,
        ).exists())
        self.assertTrue(ScheduleShiftAssignment.objects.filter(
            optimizer_run=source, shift_instance=instances[2], physician=donor,
        ).exists())

    def test_final_plateau_workload_micro_repair_reduces_one_hour_overage(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 12))
        nine_hour = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            default_staffing_count=1,
            active=True,
        )
        two_hour = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(17, 0),
            end_time=time(19, 0),
            active_days_of_week=['Tuesday'],
            weekend_days=[],
            default_staffing_count=1,
            active=True,
        )
        donor = self._create_assignment_physician(
            'plateau.workload.donor@example.com', 'Plateau Donor', facilities=[self.facility],
        )
        receiver = self._create_assignment_physician(
            'plateau.workload.receiver@example.com', 'Plateau Receiver', facilities=[self.facility],
        )
        for physician in (donor, receiver):
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.workload_settings = {
                'period_rules': [{
                    'period_type': 'SCHEDULE_BLOCK',
                    'units': 'HOURS',
                    'min_value': '45',
                    'max_value': '55',
                    'min_penalty_weight': '10000',
                    'max_penalty_weight': '10000',
                }],
            }
            contract.save(update_fields=['workload_settings', 'updated_at'])
        instances = [
            self._create_shift_instance(version, nine_hour, date(2026, 7, day))
            for day in range(1, 12)
        ]
        instances.append(self._create_shift_instance(version, two_hour, date(2026, 7, 12)))
        source = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('10000'),
            is_active=True,
        )
        for instance in [*instances[:6], instances[-1]]:
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=donor,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
                optimizer_run=source,
            )
        for instance in instances[6:11]:
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=receiver,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
                optimizer_run=source,
            )

        with patch('apps.scheduling.optimizer.SAFE_BASELINE_PHASE_PASSES', 0):
            response = self.client.post(
                f'/api/schedule-versions/{version.id}/run-optimizer/',
                data={
                    'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                    'currently_viewed_run_id': source.id,
                    'seed': 701,
                },
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        debug = response.json()['debug']
        self.assertGreater(debug['workload_micro_repairs_accepted'], 0)
        self.assertLess(
            debug['score_after_final_plateau_repair'],
            debug['score_before_final_plateau_repair'],
        )

    def test_final_plateau_workload_micro_repair_uses_duration_swap(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 10))
        templates = {
            hours: ShiftTemplate.objects.create(
                facility=self.facility,
                start_time=time(6, 0),
                end_time=time(6 + hours, 0),
                active_days_of_week=['Wednesday'],
                weekend_days=[],
                default_staffing_count=1,
                active=True,
            )
            for hours in (7, 8, 12)
        }
        donor = self._create_assignment_physician(
            'plateau.swap.donor@example.com', 'Plateau Swap Donor',
            facilities=[self.facility],
        )
        receiver = self._create_assignment_physician(
            'plateau.swap.receiver@example.com', 'Plateau Swap Receiver',
            facilities=[self.facility],
        )
        for physician in (donor, receiver):
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.workload_settings = {'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                'min_value': '45', 'max_value': '55',
                'min_penalty_weight': '10000', 'max_penalty_weight': '10000',
            }]}
            contract.save(update_fields=['workload_settings', 'updated_at'])
        donor_hours = [12, 12, 12, 12, 8]
        receiver_hours = [12, 12, 12, 7, 8]
        source = OptimizerRun.objects.create(
            schedule_version=version, run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('10000'), is_active=True,
        )
        locked_pair = None
        for offset, (physician, hours) in enumerate(
            [(donor, value) for value in donor_hours]
            + [(receiver, value) for value in receiver_hours]
        ):
            instance = self._create_shift_instance(
                version, templates[hours], date(2026, 7, 1 + offset),
            )
            is_locked = physician == donor and hours == 8
            assignment = ScheduleShiftAssignment.objects.create(
                shift_instance=instance, physician=physician,
                assignment_source=(
                    ScheduleShiftAssignment.AssignmentSource.MANUAL
                    if is_locked else ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
                ),
                optimizer_run=source, is_locked=is_locked,
            )
            if is_locked:
                locked_pair = (assignment.shift_instance_id, assignment.physician_id)

        with patch('apps.scheduling.optimizer.SAFE_BASELINE_PHASE_PASSES', 0):
            response = self.client.post(
                f'/api/schedule-versions/{version.id}/run-optimizer/',
                data={
                    'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                    'currently_viewed_run_id': source.id,
                    'seed': 703,
                },
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        debug = response.json()['debug']
        self.assertGreater(debug['workload_candidate_swaps_considered'], 0)
        self.assertGreater(debug['workload_micro_repairs_accepted'], 0)
        self.assertTrue(any(
            row['action'] == 'swap'
            for row in debug['workload_micro_repair_accepted_details']
        ))
        self.assertLess(debug['score_after_final_plateau_repair'],
                        debug['score_before_final_plateau_repair'])
        candidate_run = OptimizerRun.objects.get(id=response.json()['optimizer_run_id'])
        self.assertTrue(ScheduleShiftAssignment.objects.filter(
            optimizer_run=candidate_run,
            shift_instance_id=locked_pair[0], physician_id=locked_pair[1], is_locked=True,
        ).exists())
        self.assertEqual(
            Contract.objects.get(user_assignments__physician=donor)
            .workload_settings['period_rules'][0]['max_value'],
            '55',
        )

    def test_final_plateau_night_recovery_reassigns_conflicting_shift(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 5))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(8, 0),
            end_time=time(16, 0),
            active_days_of_week=['Thursday'],
            weekend_days=[],
            default_staffing_count=1,
            active=True,
        )
        strict = self._create_assignment_physician(
            'plateau.night.strict@example.com', 'Plateau Strict', facilities=[self.facility],
        )
        receiver = self._create_assignment_physician(
            'plateau.night.receiver@example.com', 'Plateau Receiver', facilities=[self.facility],
        )
        strict_contract = Contract.objects.get(user_assignments__physician=strict)
        strict_contract.night_settings = {
            'days_off_after_night_block': '2',
            'days_off_after_night_block_penalty_weight': '5000',
            'days_off_before_next_night_shift': '5',
            'days_off_before_next_night_shift_penalty_weight': '5000',
        }
        strict_contract.save(update_fields=['night_settings', 'updated_at'])
        receiver_contract = Contract.objects.get(user_assignments__physician=receiver)
        receiver_contract.night_settings = {
            'days_off_before_next_night_shift': '5',
            'days_off_before_next_night_shift_penalty_weight': '5000',
        }
        receiver_contract.save(update_fields=['night_settings', 'updated_at'])
        night = self._create_shift_instance(version, night_template, date(2026, 7, 1))
        day = self._create_shift_instance(version, day_template, date(2026, 7, 3))
        next_night = self._create_shift_instance(version, night_template, date(2026, 7, 4))
        source = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('10000'),
            is_active=True,
        )
        for instance, physician, assignment_source, is_locked in (
            (night, strict, ScheduleShiftAssignment.AssignmentSource.OPTIMIZER, False),
            (day, strict, ScheduleShiftAssignment.AssignmentSource.MANUAL, True),
            (next_night, receiver, ScheduleShiftAssignment.AssignmentSource.OPTIMIZER, False),
        ):
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                assignment_source=assignment_source,
                optimizer_run=source,
                is_locked=is_locked,
            )
        initial_state = defaultdict(list)
        initial_state[night.id].append(strict.id)
        initial_state[day.id].append(strict.id)
        initial_state[next_night.id].append(receiver.id)
        initial_recovery_types = {
            row['violation_type']
            for row in _night_violation_report(
                [night, day, next_night],
                [strict, receiver],
                initial_state,
                {
                    strict.id: strict_contract,
                    receiver.id: receiver_contract,
                },
            )['night_violations']
        }
        self.assertIn(
            'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT', initial_recovery_types,
        )
        locked_snapshot = set(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run=source, is_locked=True,
            ).values_list('shift_instance_id', 'physician_id')
        )

        with patch('apps.scheduling.optimizer.SAFE_BASELINE_PHASE_PASSES', 0):
            response = self.client.post(
                f'/api/schedule-versions/{version.id}/run-optimizer/',
                data={
                    'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                    'currently_viewed_run_id': source.id,
                    'seed': 702,
                },
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        debug = response.json()['debug']
        self.assertEqual(debug['pairwise_swaps_accepted'], 1)
        self.assertLess(debug['best_pairwise_swap_delta'], 0)
        self.assertTrue(debug['accepted_pairwise_swap_details'])
        self.assertGreaterEqual(debug['pairwise_rescan_rounds'], 1)
        self.assertGreater(debug['pairwise_candidates_considered'], 0)
        self.assertEqual(debug['pairwise_candidates_skipped_by_cap'], 0)
        self.assertIsNone(debug['pairwise_best_missed_candidate_if_any'])
        self.assertLess(
            debug['score_after_final_plateau_repair'],
            debug['score_before_final_plateau_repair'],
        )
        candidate_run = OptimizerRun.objects.get(id=response.json()['optimizer_run_id'])
        self.assertEqual(
            set(ScheduleShiftAssignment.objects.filter(
                optimizer_run=candidate_run, is_locked=True,
            ).values_list('shift_instance_id', 'physician_id')),
            locked_snapshot,
        )

    def test_final_plateau_rescans_and_accepts_second_night_recovery_swap(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 12))
        groups = []
        for index, offset in enumerate((0, 6), start=1):
            facility = Facility.objects.create(
                name=f'Rescan Hospital {index}', short_name=f'Rescan{index}',
                timezone='UTC',
            )
            night_template = ShiftTemplate.objects.create(
                facility=facility, start_time=time(19), end_time=time(7),
                active_days_of_week=['Wednesday'], weekend_days=[], night_shift=True,
                default_staffing_count=1, active=True,
            )
            day_template = ShiftTemplate.objects.create(
                facility=facility, start_time=time(8), end_time=time(16),
                active_days_of_week=['Friday'], weekend_days=[], night_shift=False,
                default_staffing_count=1, active=True,
            )
            strict = self._create_assignment_physician(
                f'plateau.rescan.strict{index}@example.com',
                f'Plateau Rescan Strict {index}', facilities=[facility],
            )
            receiver = self._create_assignment_physician(
                f'plateau.rescan.receiver{index}@example.com',
                f'Plateau Rescan Receiver {index}', facilities=[facility],
            )
            strict_contract = Contract.objects.get(user_assignments__physician=strict)
            strict_contract.night_settings = {
                'days_off_after_night_block': '2',
                'days_off_after_night_block_penalty_weight': '5000',
            }
            strict_contract.save(update_fields=['night_settings', 'updated_at'])
            night = self._create_shift_instance(
                version, night_template, date(2026, 7, 1) + timedelta(days=offset),
            )
            day = self._create_shift_instance(
                version, day_template, date(2026, 7, 3) + timedelta(days=offset),
            )
            replacement_night = self._create_shift_instance(
                version, night_template, date(2026, 7, 5) + timedelta(days=offset),
            )
            groups.append((strict, receiver, night, day, replacement_night))

        source = OptimizerRun.objects.create(
            schedule_version=version, run_number=1,
            status=OptimizerRun.Status.COMPLETED, final_score=Decimal('10000'),
            is_active=True,
        )
        for strict, receiver, night, day, replacement_night in groups:
            for instance, physician, assignment_source, is_locked in (
                (night, strict, ScheduleShiftAssignment.AssignmentSource.OPTIMIZER, False),
                (day, strict, ScheduleShiftAssignment.AssignmentSource.MANUAL, True),
                (replacement_night, receiver,
                 ScheduleShiftAssignment.AssignmentSource.OPTIMIZER, False),
            ):
                ScheduleShiftAssignment.objects.create(
                    shift_instance=instance, physician=physician,
                    assignment_source=assignment_source, optimizer_run=source,
                    is_locked=is_locked,
                )

        with (
            patch('apps.scheduling.optimizer.SAFE_BASELINE_PHASE_PASSES', 0),
            patch('apps.scheduling.optimizer.SAFE_BASELINE_CANDIDATES_PER_REPAIR', 1),
            patch('apps.scheduling.optimizer._can_assign_in_state', return_value=False),
        ):
            response = self.client.post(
                f'/api/schedule-versions/{version.id}/run-optimizer/',
                data={
                    'start_mode': OptimizerRun.StartMode.CURRENT_SCHEDULE,
                    'currently_viewed_run_id': source.id,
                    'seed': 703,
                },
                format='json',
            )

        self.assertEqual(response.status_code, 200)
        debug = response.json()['debug']
        self.assertGreaterEqual(debug['pairwise_swaps_accepted'], 2, debug)
        self.assertGreaterEqual(debug['pairwise_rescan_rounds'], 2)
        self.assertGreaterEqual(debug['pairwise_accepts_after_rescan'], 1)
        self.assertGreater(debug['pairwise_candidates_considered'], 2)
        accepted_scores = [
            detail['score_after'] for detail in debug['accepted_pairwise_swap_details']
        ]
        self.assertEqual(accepted_scores, sorted(accepted_scores, reverse=True))

    def test_workload_min_max_range_scores_only_outside_range(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 18)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday', 'Monday', 'Tuesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physicians = [
            self._create_assignment_physician(
                f'workload.range{index}@example.com',
                f'Workload Range {index}',
                facilities=[self.facility],
            )
            for index in range(3)
        ]
        instances = [
            ScheduleShiftInstance.objects.create(
                schedule_block=self.block,
                schedule_version=version,
                shift_template=template,
                facility=self.facility,
                date=date(2026, 7, 1) + timedelta(days=index),
                start_datetime=timezone.make_aware(datetime(2026, 7, 1, 7, 0) + timedelta(days=index)),
                end_datetime=timezone.make_aware(datetime(2026, 7, 1, 16, 0) + timedelta(days=index)),
                required_staffing=1,
            )
            for index in range(18)
        ]
        state = defaultdict(list)
        for instance in instances[:5]:
            state[instance.id].append(physicians[0].id)
        for instance in instances[5:11]:
            state[instance.id].append(physicians[1].id)
        for instance in instances[11:18]:
            state[instance.id].append(physicians[2].id)
        workload_rule = {
            'period_type': 'SCHEDULE_BLOCK',
            'units': 'HOURS',
            'min_value': Decimal('45'),
            'max_value': Decimal('55'),
            'min_penalty_weight': Decimal('10000'),
            'max_penalty_weight': Decimal('10000'),
        }
        targets = {
            physician.id: {
                'units': 'HOURS',
                'target': Decimal('50'),
                'rules': [workload_rule],
            }
            for physician in physicians
        }
        contract_by_physician = {
            assignment.physician_id: assignment.contract
            for assignment in ContractUserAssignment.objects.filter(
                physician__in=physicians,
            ).select_related('contract')
        }
        eligible_facilities_by_physician = {
            physician.id: {self.facility.id}
            for physician in physicians
        }
        minimum_rest_by_physician = {
            physician.id: Decimal('0')
            for physician in physicians
        }

        scoring = _score_schedule(
            instances,
            physicians,
            state,
            targets,
            contract_by_physician,
            defaultdict(list),
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
        )

        workload_rows = {
            row['physician_id']: row
            for row in scoring['workload_score_rows']
        }
        self.assertEqual(workload_rows[physicians[0].id]['assigned_hours'], 45.0)
        self.assertEqual(workload_rows[physicians[0].id]['score_contribution'], 0.0)
        self.assertEqual(workload_rows[physicians[1].id]['assigned_hours'], 54.0)
        self.assertEqual(workload_rows[physicians[1].id]['score_contribution'], 0.0)
        self.assertEqual(workload_rows[physicians[2].id]['assigned_hours'], 63.0)
        self.assertEqual(workload_rows[physicians[2].id]['deviation_direction'], 'above_maximum')
        self.assertEqual(workload_rows[physicians[2].id]['deviation'], 8.0)
        self.assertEqual(workload_rows[physicians[2].id]['score_contribution'], 80000.0)
        self.assertEqual(float(scoring['breakdown']['workload_score']), 80000.0)

        trial_state = defaultdict(list, {
            instance_id: list(physician_ids)
            for instance_id, physician_ids in state.items()
        })
        moved_instance = instances[11]
        trial_state[moved_instance.id] = [physicians[0].id]
        trial_scoring = _score_schedule(
            instances,
            physicians,
            trial_state,
            targets,
            contract_by_physician,
            defaultdict(list),
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
        )
        selected_delta = _selected_physician_score_delta(
            instances,
            physicians,
            state,
            trial_state,
            {physicians[0].id, physicians[2].id},
            targets,
            contract_by_physician,
            defaultdict(list),
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
        )
        self.assertEqual(
            selected_delta,
            trial_scoring['score'] - scoring['score'],
        )

    def test_lower_workload_contract_limits_initial_allocation(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 6))
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday', 'Monday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        low = self._create_assignment_physician(
            'lower.contract@example.com',
            'Lower Contract',
            facilities=[self.facility],
        )
        full_one = self._create_assignment_physician(
            'full.contract.one@example.com',
            'Full Contract One',
            facilities=[self.facility],
        )
        full_two = self._create_assignment_physician(
            'full.contract.two@example.com',
            'Full Contract Two',
            facilities=[self.facility],
        )
        low_contract = Contract.objects.get(user_assignments__physician=low)
        low_contract.workload_settings = {
            'period_rules': [
                {
                    'period_type': 'SCHEDULE_BLOCK',
                    'units': 'SHIFTS',
                    'min_value': '0',
                    'max_value': '1',
                    'max_penalty_weight': '50000',
                }
            ]
        }
        low_contract.save(update_fields=['workload_settings', 'updated_at'])
        for physician in [full_one, full_two]:
            contract = Contract.objects.get(user_assignments__physician=physician)
            contract.workload_settings = {
                'period_rules': [
                    {
                        'period_type': 'SCHEDULE_BLOCK',
                        'units': 'SHIFTS',
                        'min_value': '2',
                        'max_value': '6',
                        'max_penalty_weight': '50000',
                    }
                ]
            }
            contract.save(update_fields=['workload_settings', 'updated_at'])
        for day in range(1, 7):
            self._create_shift_instance(version, day_template, date(2026, 7, day))

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 901},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        counts = dict(
            ScheduleShiftAssignment.objects.filter(
                optimizer_run_id=response.json()['optimizer_run_id'],
            )
            .values('physician_id')
            .annotate(row_count=Count('id'))
            .values_list('physician_id', 'row_count')
        )
        self.assertLessEqual(counts.get(low.id, 0), 1)
        self.assertGreaterEqual(counts.get(full_one.id, 0) + counts.get(full_two.id, 0), 5)
        summary = {
            row['physician_id']: row
            for row in response.json()['workload_summary']
        }
        self.assertEqual(summary[low.id]['contract_name'], 'Lower Contract Contract')
        self.assertEqual(summary[low.id]['effective_workload_range']['max_value'], 1.0)

    def test_month_workload_rule_is_prorated_for_partial_schedule_block(self):
        version = self._create_build_version(date(2026, 11, 1), date(2026, 11, 14))
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'month.prorated@example.com',
            'Month Prorated',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.workload_settings = {
            'period_rules': [
                {
                    'period_type': 'MONTH',
                    'units': 'SHIFTS',
                    'min_value': '20',
                    'max_value': '35',
                },
                {
                    'period_type': 'SCHEDULE_BLOCK',
                    'units': 'SHIFTS',
                    'min_value': '1',
                    'max_value': '14',
                },
            ]
        }
        contract.save(update_fields=['workload_settings', 'updated_at'])
        for day in range(1, 11):
            self._create_shift_instance(version, day_template, date(2026, 11, day))

        response = self.client.post(
            f'/api/schedule-versions/{version.id}/run-optimizer/',
            data={'seed': 902},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        row = response.json()['debug']['workload_score_rows'][0]
        month_rule = next(item for item in row['rule_rows'] if item['period_type'] == 'MONTH')
        block_rule = next(item for item in row['rule_rows'] if item['period_type'] == 'SCHEDULE_BLOCK')
        self.assertEqual(month_rule['raw_min_value'], 20.0)
        self.assertEqual(month_rule['raw_max_value'], 35.0)
        self.assertEqual(month_rule['effective_min_value'], 9.0)
        self.assertEqual(month_rule['effective_max_value'], 17.0)
        self.assertIsNotNone(month_rule['proration'])
        self.assertEqual(block_rule['effective_min_value'], 1.0)
        self.assertEqual(block_rule['effective_max_value'], 14.0)
        self.assertEqual(block_rule['raw_min_value'], block_rule['effective_min_value'])
        self.assertEqual(block_rule['raw_max_value'], block_rule['effective_max_value'])
        summary_row = response.json()['workload_summary'][0]
        self.assertEqual(summary_row['contract_name'], 'Month Prorated Contract')
        self.assertEqual(summary_row['effective_workload_range']['period_type'], 'MONTH')
        self.assertEqual(summary_row['effective_workload_range']['raw_min_value'], 20.0)
        self.assertEqual(summary_row['effective_workload_range']['raw_max_value'], 35.0)
        self.assertEqual(summary_row['effective_workload_range']['min_value'], 9.0)
        self.assertEqual(row['contract_name'], 'Month Prorated Contract')
        self.assertEqual(row['period_type'], 'MONTH')
        self.assertEqual(row['raw_allowed_min'], 20.0)
        self.assertEqual(row['raw_allowed_max'], 35.0)
        self.assertEqual(row['allowed_min'], 9.0)
        self.assertEqual(row['allowed_max'], 17.0)

    def test_night_days_off_after_scores_next_assignment_once(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 7)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Friday', 'Saturday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'night.boundary@example.com',
            'Night Boundary',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.night_settings = {
            'max_consecutive_night_shifts': '4',
            'days_off_after_night_block': '2',
            'days_off_after_night_block_penalty_weight': '1000',
        }
        contract.save(update_fields=['night_settings', 'updated_at'])

        night_one = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 1),
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 2, 7, 0)),
            required_staffing=1,
        )
        night_two = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 2),
            start_datetime=timezone.make_aware(datetime(2026, 7, 2, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 3, 7, 0)),
            required_staffing=1,
        )
        day_one = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=day_template,
            facility=self.facility,
            date=date(2026, 7, 3),
            start_datetime=timezone.make_aware(datetime(2026, 7, 3, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 3, 16, 0)),
            required_staffing=1,
        )
        day_two = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=day_template,
            facility=self.facility,
            date=date(2026, 7, 4),
            start_datetime=timezone.make_aware(datetime(2026, 7, 4, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 4, 16, 0)),
            required_staffing=1,
        )
        instances = [night_one, night_two, day_one, day_two]
        state = defaultdict(list)
        for instance in instances:
            state[instance.id].append(physician.id)

        report = _night_violation_report(
            instances,
            [physician],
            state,
            {physician.id: contract},
        )

        after_violations = [
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT'
        ]
        self.assertEqual(len(after_violations), 1)
        self.assertEqual(after_violations[0]['night_block_dates'], ['2026-07-01', '2026-07-02'])
        self.assertEqual(after_violations[0]['next_assignment']['shift_instance_id'], day_one.id)
        self.assertEqual(after_violations[0]['actual_value'], 0)
        self.assertEqual(after_violations[0]['severity_shortfall'], 2)
        self.assertEqual(after_violations[0]['penalty'], 2000.0)
        self.assertNotIn(day_two.id, after_violations[0]['shift_instance_ids'])

    def test_night_rules_are_evaluated_per_physician_contract(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 7))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        zero_min = self._create_assignment_physician(
            'night.zero.min@example.com',
            'Night Zero',
            facilities=[self.facility],
        )
        two_min = self._create_assignment_physician(
            'night.two.min@example.com',
            'Night Two',
            facilities=[self.facility],
        )
        zero_contract = Contract.objects.get(user_assignments__physician=zero_min)
        zero_contract.name = 'Zero Night Contract'
        zero_contract.night_settings = {
            'period_rules': [
                {
                    'period_type': 'SCHEDULE_BLOCK',
                    'min_shifts': '0',
                    'min_penalty_weight': '9000',
                }
            ]
        }
        zero_contract.save(update_fields=['name', 'night_settings', 'updated_at'])
        two_contract = Contract.objects.get(user_assignments__physician=two_min)
        two_contract.name = 'Two Night Contract'
        two_contract.night_settings = {
            'period_rules': [
                {
                    'period_type': 'SCHEDULE_BLOCK',
                    'min_shifts': '2',
                    'min_penalty_weight': '9000',
                }
            ],
            'min_consecutive_night_shifts': '2',
            'min_consecutive_night_shifts_penalty_weight': '700',
        }
        two_contract.save(update_fields=['name', 'night_settings', 'updated_at'])
        night = self._create_shift_instance(version, night_template, date(2026, 7, 1))
        state = defaultdict(list)
        state[night.id].append(two_min.id)

        report = _night_violation_report(
            [night],
            [zero_min, two_min],
            state,
            {
                zero_min.id: zero_contract,
                two_min.id: two_contract,
            },
        )

        zero_rows = [
            violation for violation in report['night_violations']
            if violation['physician_id'] == zero_min.id
        ]
        two_under_rows = [
            violation for violation in report['night_violations']
            if violation['physician_id'] == two_min.id
            and violation['violation_type'] == 'NIGHT_UNDER_MINIMUM'
        ]
        two_min_consecutive_rows = [
            violation for violation in report['night_violations']
            if violation['physician_id'] == two_min.id
            and violation['violation_type'] == 'MIN_CONSECUTIVE_NIGHTS'
        ]
        self.assertEqual(zero_rows, [])
        self.assertEqual(len(two_under_rows), 1)
        self.assertEqual(two_under_rows[0]['contract_name'], 'Two Night Contract')
        self.assertEqual(two_under_rows[0]['configured_limit'], 2)
        self.assertEqual(two_under_rows[0]['actual_value'], 1)
        self.assertEqual(len(two_min_consecutive_rows), 1)
        self.assertEqual(two_min_consecutive_rows[0]['configured_limit'], 2)
        self.assertEqual(two_min_consecutive_rows[0]['actual_value'], 1)
        self.assertEqual(
            report['night_minimum_violations_by_contract'][0]['contract_name'],
            'Two Night Contract',
        )
        self.assertIn('Two Night Contract', {
            item['contract_name'] for item in report['night_rules_by_contract']
        })

    def test_max_consecutive_nights_uses_physician_contract(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 4))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday', 'Friday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'night.max.contract@example.com',
            'Night Max Contract',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.night_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK',
                'max_shifts': '2',
                'max_penalty_weight': '5000',
            }],
            'max_consecutive_night_shifts': '2',
            'max_consecutive_night_shifts_penalty_weight': '1200',
        }
        contract.save(update_fields=['night_settings', 'updated_at'])
        nights = [
            self._create_shift_instance(version, night_template, date(2026, 7, day))
            for day in [1, 2, 3]
        ]
        state = defaultdict(list)
        for night in nights:
            state[night.id].append(physician.id)

        report = _night_violation_report(
            nights,
            [physician],
            state,
            {physician.id: contract},
        )

        max_rows = [
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'MAX_CONSECUTIVE_NIGHTS'
        ]
        self.assertEqual(len(max_rows), 1)
        self.assertEqual(max_rows[0]['configured_limit'], 2)
        self.assertEqual(max_rows[0]['actual_value'], 3)
        self.assertEqual(max_rows[0]['penalty'], 1200.0)
        self.assertEqual(len(report['max_consecutive_night_violations']), 1)
        volume_row = next(
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'NIGHT_OVER_MAXIMUM'
        )
        self.assertEqual(volume_row['shift_instance_ids'], [night.id for night in nights])

        contract_assignment = ContractUserAssignment.objects.get(
            physician=physician,
        )
        contract_assignment.rule_overrides = {
            'night_settings.max_consecutive_night_shifts': '6',
        }
        from .contract_overrides import effective_contract_for_assignment
        effective_contract = effective_contract_for_assignment(
            contract_assignment,
        )
        overridden_report = _night_violation_report(
            nights,
            [physician],
            state,
            {physician.id: effective_contract},
        )
        self.assertFalse(any(
            violation['violation_type'] == 'MAX_CONSECUTIVE_NIGHTS'
            for violation in overridden_report['night_violations']
        ))
        self.assertEqual(
            effective_contract.night_settings[
                'max_consecutive_night_shifts'
            ],
            '6',
        )
        self.assertEqual(
            contract.night_settings['max_consecutive_night_shifts'],
            '2',
        )

    def test_post_night_recovery_uses_each_physician_contract(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 4))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Thursday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        strict = self._create_assignment_physician(
            'night.strict.recovery@example.com',
            'Strict Recovery',
            facilities=[self.facility],
        )
        relaxed = self._create_assignment_physician(
            'night.relaxed.recovery@example.com',
            'Relaxed Recovery',
            facilities=[self.facility],
        )
        strict_contract = Contract.objects.get(user_assignments__physician=strict)
        strict_contract.name = 'Strict Recovery Contract'
        strict_contract.night_settings = {
            'days_off_after_night_block': '2',
            'days_off_after_night_block_penalty_weight': '1500',
        }
        strict_contract.save(update_fields=['name', 'night_settings', 'updated_at'])
        relaxed_contract = Contract.objects.get(user_assignments__physician=relaxed)
        relaxed_contract.name = 'Relaxed Recovery Contract'
        relaxed_contract.night_settings = {}
        relaxed_contract.save(update_fields=['name', 'night_settings', 'updated_at'])
        night = self._create_shift_instance(version, night_template, date(2026, 7, 1))
        day = self._create_shift_instance(version, day_template, date(2026, 7, 2))
        instances = [night, day]
        state = defaultdict(list)
        state[night.id].extend([strict.id, relaxed.id])
        state[day.id].extend([strict.id, relaxed.id])

        report = _night_violation_report(
            instances,
            [strict, relaxed],
            state,
            {
                strict.id: strict_contract,
                relaxed.id: relaxed_contract,
            },
        )

        recovery_rows = [
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT'
        ]
        self.assertEqual(len(recovery_rows), 1)
        self.assertEqual(recovery_rows[0]['physician_id'], strict.id)
        self.assertEqual(recovery_rows[0]['contract_name'], 'Strict Recovery Contract')
        self.assertEqual(recovery_rows[0]['severity_shortfall'], 2)
        self.assertEqual(recovery_rows[0]['penalty'], 3000.0)
        self.assertEqual(len(report['post_night_to_non_night_recovery_violations']), 1)

    def test_next_night_block_recovery_uses_physician_contract(self):
        version = self._create_build_version(date(2026, 7, 1), date(2026, 7, 7))
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Saturday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'night.next.contract@example.com',
            'Next Night Contract',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.name = 'Next Block Recovery Contract'
        contract.night_settings = {
            'days_off_before_next_night_shift': '5',
            'days_off_before_next_night_shift_penalty_weight': '1000',
        }
        contract.save(update_fields=['name', 'night_settings', 'updated_at'])
        first_night = self._create_shift_instance(version, night_template, date(2026, 7, 1))
        second_night = self._create_shift_instance(version, night_template, date(2026, 7, 4))
        state = defaultdict(list)
        state[first_night.id].append(physician.id)
        state[second_night.id].append(physician.id)

        report = _night_violation_report(
            [first_night, second_night],
            [physician],
            state,
            {physician.id: contract},
        )

        recovery_rows = [
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK'
        ]
        self.assertEqual(len(recovery_rows), 1)
        self.assertEqual(recovery_rows[0]['contract_name'], 'Next Block Recovery Contract')
        self.assertEqual(recovery_rows[0]['actual_value'], 2)
        self.assertEqual(recovery_rows[0]['severity_shortfall'], 3)
        self.assertEqual(recovery_rows[0]['penalty'], 3000.0)
        self.assertEqual(len(report['post_night_to_next_night_block_recovery_violations']), 1)

    def test_night_recovery_does_not_penalize_non_night_before_night_block(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 4)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Thursday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'night.prior.day@example.com',
            'Night Prior Day',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.night_settings = {
            'days_off_after_night_block': '2',
            'days_off_after_night_block_penalty_weight': '1000',
            'days_off_before_next_night_shift': '5',
            'days_off_before_next_night_shift_penalty_weight': '1000',
        }
        contract.save(update_fields=['night_settings', 'updated_at'])
        prior_day = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=day_template,
            facility=self.facility,
            date=date(2026, 7, 1),
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 1, 16, 0)),
            required_staffing=1,
        )
        night = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 2),
            start_datetime=timezone.make_aware(datetime(2026, 7, 2, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 3, 7, 0)),
            required_staffing=1,
        )
        state = defaultdict(list)
        state[prior_day.id].append(physician.id)
        state[night.id].append(physician.id)

        report = _night_violation_report(
            [prior_day, night],
            [physician],
            state,
            {physician.id: contract},
        )

        self.assertEqual(report['night_violations'], [])
        self.assertEqual(float(report['score']), 0.0)

    def test_night_block_to_next_night_block_recovery_scores_separate_blocks(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 10)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Saturday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'night.next.block@example.com',
            'Night Next Block',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.night_settings = {
            'max_consecutive_night_shifts': '4',
            'days_off_before_next_night_shift': '5',
            'days_off_before_next_night_shift_penalty_weight': '1000',
        }
        contract.save(update_fields=['night_settings', 'updated_at'])
        first_night = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 1),
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 2, 7, 0)),
            required_staffing=1,
        )
        second_block_night = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 4),
            start_datetime=timezone.make_aware(datetime(2026, 7, 4, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 5, 7, 0)),
            required_staffing=1,
        )
        state = defaultdict(list)
        state[first_night.id].append(physician.id)
        state[second_block_night.id].append(physician.id)

        report = _night_violation_report(
            [first_night, second_block_night],
            [physician],
            state,
            {physician.id: contract},
        )

        violations = [
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK'
        ]
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]['prior_night_block_dates'], ['2026-07-01'])
        self.assertEqual(violations[0]['next_night_block_dates'], ['2026-07-04'])
        self.assertEqual(violations[0]['actual_value'], 2)
        self.assertEqual(violations[0]['severity_shortfall'], 3)
        self.assertEqual(violations[0]['penalty'], 3000.0)

    def test_consecutive_nights_do_not_trigger_next_night_block_recovery(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 3)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'night.consecutive.valid@example.com',
            'Night Consecutive',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.night_settings = {
            'max_consecutive_night_shifts': '4',
            'days_off_before_next_night_shift': '5',
            'days_off_before_next_night_shift_penalty_weight': '1000',
        }
        contract.save(update_fields=['night_settings', 'updated_at'])
        first_night = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 1),
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 2, 7, 0)),
            required_staffing=1,
        )
        second_night = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 2),
            start_datetime=timezone.make_aware(datetime(2026, 7, 2, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 3, 7, 0)),
            required_staffing=1,
        )
        state = defaultdict(list)
        state[first_night.id].append(physician.id)
        state[second_night.id].append(physician.id)

        report = _night_violation_report(
            [first_night, second_night],
            [physician],
            state,
            {physician.id: contract},
        )

        self.assertEqual(report['night_violations'], [])
        self.assertEqual(float(report['score']), 0.0)

    def test_night_under_minimum_duplicate_rules_emit_one_violation(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 3)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 1),
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 2, 7, 0)),
            required_staffing=1,
        )
        physician = self._create_assignment_physician(
            'night.under.minimum@example.com',
            'Night Under',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        duplicate_rule = {
            'period_type': 'SCHEDULE_BLOCK',
            'min_shifts': '1',
            'min_penalty_weight': '2500',
        }
        contract.night_settings = {'period_rules': [duplicate_rule, duplicate_rule.copy()]}
        contract.save(update_fields=['night_settings', 'updated_at'])
        state = defaultdict(list)

        report = _night_violation_report(
            list(ScheduleShiftInstance.objects.filter(schedule_version=version)),
            [physician],
            state,
            {physician.id: contract},
        )

        under_violations = [
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'NIGHT_UNDER_MINIMUM'
        ]
        self.assertEqual(len(under_violations), 1)
        self.assertEqual(under_violations[0]['period_type'], 'SCHEDULE_BLOCK')
        self.assertEqual(under_violations[0]['configured_limit'], 1)
        self.assertEqual(under_violations[0]['actual_value'], 0)
        self.assertEqual(under_violations[0]['penalty'], 2500.0)

    def test_equivalent_month_and_schedule_block_night_minimum_penalizes_once(self):
        self.block.start_date = date(2026, 11, 1)
        self.block.end_date = date(2026, 11, 14)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Sunday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        day_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Saturday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        night_instance = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 11, 1),
            start_datetime=timezone.make_aware(datetime(2026, 11, 1, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 11, 2, 7, 0)),
            required_staffing=1,
        )
        range_end_instance = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=day_template,
            facility=self.facility,
            date=date(2026, 11, 14),
            start_datetime=timezone.make_aware(datetime(2026, 11, 14, 7, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 11, 14, 16, 0)),
            required_staffing=1,
        )
        physician = self._create_assignment_physician(
            'night.duplicate.month@example.com',
            'Night Duplicate Month',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.night_settings = {
            'period_rules': [
                {
                    'period_type': 'SCHEDULE_BLOCK',
                    'min_shifts': '1',
                    'min_penalty_weight': '10000',
                },
                {
                    'period_type': 'MONTH',
                    'min_shifts': '1',
                    'min_penalty_weight': '10000',
                },
            ],
        }
        contract.save(update_fields=['night_settings', 'updated_at'])
        state = defaultdict(list)

        report = _night_violation_report(
            [night_instance, range_end_instance],
            [physician],
            state,
            {physician.id: contract},
        )

        under_violations = [
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'NIGHT_UNDER_MINIMUM'
        ]
        self.assertEqual(len(under_violations), 1)
        self.assertEqual(under_violations[0]['period_type'], 'SCHEDULE_BLOCK')
        self.assertEqual(under_violations[0]['penalty'], 10000.0)
        self.assertEqual(float(report['score']), 10000.0)
        self.assertEqual(report['night_minimum_rules_applied'][0]['period_type'], 'SCHEDULE_BLOCK')
        self.assertEqual(len(report['night_minimum_rules_suppressed_as_duplicates']), 1)
        self.assertEqual(
            report['night_minimum_rules_suppressed_as_duplicates'][0]['suppressed_period_type'],
            'MONTH',
        )
        self.assertEqual(
            report['night_minimum_rules_suppressed_as_duplicates'][0]['kept_period_type'],
            'SCHEDULE_BLOCK',
        )

    def test_distinct_month_and_schedule_block_night_minimum_rules_both_apply(self):
        self.block.start_date = date(2026, 11, 1)
        self.block.end_date = date(2027, 1, 31)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Sunday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        instances = [
            ScheduleShiftInstance.objects.create(
                schedule_block=self.block,
                schedule_version=version,
                shift_template=night_template,
                facility=self.facility,
                date=instance_date,
                start_datetime=timezone.make_aware(datetime(instance_date.year, instance_date.month, instance_date.day, 19, 0)),
                end_datetime=timezone.make_aware(datetime(instance_date.year, instance_date.month, instance_date.day, 7, 0)) + timedelta(days=1),
                required_staffing=1,
            )
            for instance_date in [date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 31)]
        ]
        physician = self._create_assignment_physician(
            'night.distinct.periods@example.com',
            'Night Distinct Periods',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.night_settings = {
            'period_rules': [
                {
                    'period_type': 'SCHEDULE_BLOCK',
                    'min_shifts': '4',
                    'min_penalty_weight': '10000',
                },
                {
                    'period_type': 'MONTH',
                    'min_shifts': '1',
                    'min_penalty_weight': '10000',
                },
            ],
        }
        contract.save(update_fields=['night_settings', 'updated_at'])
        state = defaultdict(list)

        report = _night_violation_report(
            instances,
            [physician],
            state,
            {physician.id: contract},
        )

        under_violations = [
            violation for violation in report['night_violations']
            if violation['violation_type'] == 'NIGHT_UNDER_MINIMUM'
        ]
        self.assertEqual(len(under_violations), 4)
        self.assertEqual(
            [violation['period_type'] for violation in under_violations].count('SCHEDULE_BLOCK'),
            1,
        )
        self.assertEqual(
            [violation['period_type'] for violation in under_violations].count('MONTH'),
            3,
        )
        self.assertEqual(float(report['score']), 70000.0)
        self.assertEqual(report['night_minimum_rules_suppressed_as_duplicates'], [])

    def test_stale_night_violation_rows_are_dropped(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 2)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        night_instance = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 1),
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 2, 7, 0)),
            required_staffing=1,
        )
        assigned = self._create_assignment_physician(
            'assigned.night.validation@example.com',
            'Assigned Night',
            facilities=[self.facility],
        )
        stale = self._create_assignment_physician(
            'stale.night.validation@example.com',
            'Stale Night',
            facilities=[self.facility],
        )
        assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=night_instance,
            physician=assigned,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
        )
        stale_report = {
            'score': Decimal('5000'),
            'total_night_shifts': 1,
            'night_shifts_by_physician': [],
            'night_violations_count': 1,
            'night_violations': [
                {
                    'physician_id': stale.id,
                    'physician': 'Stale Night',
                    'violation_type': 'MAX_CONSECUTIVE_NIGHTS',
                    'dates_involved': ['2026-07-01'],
                    'night_block_dates': ['2026-07-01'],
                    'night_block_assignments': [
                        {
                            'shift_instance_id': night_instance.id,
                            'date': '2026-07-01',
                            'facility': self.facility.short_name,
                            'shift_template': night_template.name,
                            'night_shift': True,
                        }
                    ],
                    'shift_instance_ids': [night_instance.id],
                    'configured_limit': 0,
                    'actual_value': 1,
                    'penalty_weight': 5000,
                    'penalty': 5000,
                }
            ],
            'night_unresolved_reasons': [],
            'max_nights_assigned_to_one_physician': 1,
        }

        filtered = _validated_night_report_for_current_assignments(
            stale_report,
            version,
            [assignment],
        )

        self.assertEqual(filtered['night_violations'], [])
        self.assertEqual(filtered['night_violations_count'], 0)
        self.assertEqual(filtered['stale_violation_rows_dropped'], 1)
        self.assertIn('not assigned to this physician', filtered['violation_assignment_validation_errors'][0]['message'])

    def test_isolated_night_search_heuristic_is_not_hidden_final_score(self):
        self.block.start_date = date(2026, 7, 1)
        self.block.end_date = date(2026, 7, 2)
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['start_date', 'end_date', 'build_status', 'updated_at'])
        version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Build 1',
            status=ScheduleVersion.Status.BUILD,
        )
        night_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Wednesday', 'Thursday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        first_night = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 1),
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 2, 7, 0)),
            required_staffing=1,
        )
        second_night = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=version,
            shift_template=night_template,
            facility=self.facility,
            date=date(2026, 7, 2),
            start_datetime=timezone.make_aware(datetime(2026, 7, 2, 19, 0)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 3, 7, 0)),
            required_staffing=1,
        )
        first = self._create_assignment_physician(
            'isolated.first@example.com',
            'Isolated First',
            facilities=[self.facility],
        )
        second = self._create_assignment_physician(
            'isolated.second@example.com',
            'Isolated Second',
            facilities=[self.facility],
        )
        instances = [first_night, second_night]
        state = defaultdict(list)
        state[first_night.id].append(first.id)
        state[second_night.id].append(second.id)
        contract_by_physician = {
            assignment.physician_id: assignment.contract
            for assignment in ContractUserAssignment.objects.filter(
                physician__in=[first, second],
            ).select_related('contract')
        }

        report = _night_violation_report(
            instances,
            [first, second],
            state,
            contract_by_physician,
        )

        self.assertEqual(float(report['score']), 0.0)
        self.assertEqual(report['night_violations'], [])

    def test_optimizer_score_includes_simple_distribution_penalties(self):
        second_facility = Facility.objects.create(
            name='Albany Hospital',
            short_name='Albany',
            timezone='UTC',
        )
        clustered_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(16, 0),
            active_days_of_week=['Friday', 'Saturday', 'Sunday', 'Monday', 'Tuesday', 'Wednesday'],
            weekend_days=['Friday', 'Saturday', 'Sunday'],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        self.block.start_date = date(2026, 7, 3)
        self.block.end_date = date(2026, 7, 8)
        self.block.save(update_fields=['start_date', 'end_date', 'updated_at'])
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        clustered = self._create_assignment_physician(
            'clustered.distribution@example.com',
            'Clustered Distribution',
            facilities=[self.facility, second_facility],
        )
        alternate = self._create_assignment_physician(
            'alternate.distribution@example.com',
            'Alternate Distribution',
            facilities=[self.facility, second_facility],
        )
        instances = list(
            ScheduleShiftInstance.objects.filter(
                schedule_version=version,
                shift_template=clustered_template,
            ).order_by('date')
        )
        state = defaultdict(list)
        for instance in instances:
            state[instance.id].append(clustered.id)
        physicians = [clustered, alternate]
        contract_by_physician = {
            assignment.physician_id: assignment.contract
            for assignment in ContractUserAssignment.objects.filter(
                physician__in=physicians,
            ).select_related('contract')
        }
        targets = {
            physician.id: {'units': 'HOURS', 'target': Decimal('27')}
            for physician in physicians
        }
        eligible_facilities_by_physician = {
            physician.id: {self.facility.id, second_facility.id}
            for physician in physicians
        }
        minimum_rest_by_physician = {
            physician.id: Decimal('0')
            for physician in physicians
        }

        scoring = _score_schedule(
            instances,
            physicians,
            state,
            targets,
            contract_by_physician,
            defaultdict(list),
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
        )

        breakdown = scoring['breakdown']
        self.assertEqual(float(breakdown['consecutive_days_score']), 0.0)
        self.assertEqual(float(breakdown['same_shift_score']), 0.0)
        self.assertEqual(float(breakdown['night_score']), 0.0)
        self.assertEqual(float(breakdown['weekend_score']), 0.0)
        self.assertEqual(float(breakdown['facility_distribution_score']), 0.0)
        self.assertEqual(
            breakdown['total_score'],
            sum(
                value
                for key, value in breakdown.items()
                if key != 'total_score'
            ),
        )

        redistributed_state = defaultdict(list, {
            instance_id: list(physician_ids)
            for instance_id, physician_ids in state.items()
        })
        redistributed_state[instances[-1].id] = [alternate.id]
        redistributed_scoring = _score_schedule(
            instances,
            physicians,
            redistributed_state,
            targets,
            contract_by_physician,
            defaultdict(list),
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
        )
        redistributed_delta = _selected_physician_score_delta(
            instances,
            physicians,
            state,
            redistributed_state,
            {clustered.id, alternate.id},
            targets,
            contract_by_physician,
            defaultdict(list),
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
        )
        self.assertEqual(
            redistributed_delta,
            redistributed_scoring['score'] - scoring['score'],
        )

    def test_default_proportionality_uses_supply_remaining_after_manual_only_assignments(self):
        regulars = [
            SimpleNamespace(id=1, display_name='Regular 1'),
            SimpleNamespace(id=2, display_name='Regular 2'),
        ]
        contracts = {
            1: SimpleNamespace(
                id=1, name='Regular 1', manual_assignment_only=False,
                workload_settings={}, shift_settings={}, night_settings={},
                weekend_settings={},
            ),
            2: SimpleNamespace(
                id=2, name='Regular 2', manual_assignment_only=False,
                workload_settings={}, shift_settings={}, night_settings={},
                weekend_settings={},
            ),
            3: SimpleNamespace(
                id=3, name='Nocturnist', manual_assignment_only=True,
                workload_settings={}, shift_settings={}, night_settings={},
                weekend_settings={},
            ),
        }
        templates = {
            10: SimpleNamespace(
                id=1, start_time=time(14, 0), night_shift=False,
                weekend_days=[],
            ),
            20: SimpleNamespace(
                id=2, start_time=time(14, 0), night_shift=False,
                weekend_days=[],
            ),
        }
        instances = []
        state = defaultdict(list)
        # Six facility-10 slots and four facility-20 slots exist. The
        # manual-only clinician occupies two facility-20 slots, leaving a
        # regular optimizer pool of 6:2, or 3:1 per regular physician.
        for index, facility_id in enumerate([10] * 6 + [20] * 4, start=1):
            template = templates[facility_id]
            start = timezone.make_aware(datetime(2026, 7, index, 14, 0))
            instance = SimpleNamespace(
                id=index,
                date=start.date(),
                start_datetime=start,
                end_datetime=start + timedelta(hours=8),
                required_staffing=1,
                facility_id=facility_id,
                shift_template_id=template.id,
                shift_template=template,
                is_locked_open=False,
            )
            instances.append(instance)
        state[9] = [3]
        state[10] = [3]
        for instance_id in (1, 2, 3, 7):
            state[instance_id] = [1]
        for instance_id in (4, 5, 6, 8):
            state[instance_id] = [2]

        result = _distribution_score(
            instances,
            regulars,
            state,
            contracts,
            {1: {10, 20}, 2: {10, 20}, 3: set()},
        )

        self.assertEqual(result['facility_distribution_score'], Decimal('0'))
        self.assertEqual(result['time_distribution_score'], Decimal('0'))

    def test_facility_proportionality_targets_are_jointly_feasible_with_exclusions(self):
        physicians = [
            SimpleNamespace(id=1, display_name='Flexible'),
            SimpleNamespace(id=2, display_name='Facility A only'),
        ]
        contracts = {
            physician.id: SimpleNamespace(
                id=physician.id,
                name=physician.display_name,
                manual_assignment_only=False,
                workload_settings={}, shift_settings={}, night_settings={},
                weekend_settings={},
            )
            for physician in physicians
        }
        templates = {
            10: SimpleNamespace(
                id=10, start_time=time(7, 0), night_shift=False,
                weekend_days=[],
            ),
            20: SimpleNamespace(
                id=20, start_time=time(7, 0), night_shift=False,
                weekend_days=[],
            ),
        }
        instances = []
        for index, facility_id in enumerate((10, 20), start=1):
            start = timezone.make_aware(datetime(2026, 7, index, 7, 0))
            instances.append(SimpleNamespace(
                id=index,
                date=start.date(),
                start_datetime=start,
                end_datetime=start + timedelta(hours=8),
                required_staffing=1,
                facility_id=facility_id,
                shift_template_id=templates[facility_id].id,
                shift_template=templates[facility_id],
            ))

        result = _distribution_score(
            instances,
            physicians,
            defaultdict(list, {1: [2], 2: [1]}),
            contracts,
            {1: {10, 20}, 2: {10}},
        )

        # The only jointly feasible allocation is physician 2 at facility 10
        # and physician 1 at facility 20. Independent per-user normalization
        # incorrectly penalized physician 1 for not splitting one shift 50/50.
        self.assertEqual(result['facility_distribution_score'], Decimal('0.0'))

    def test_distribution_scores_are_assignment_weighted_percentages(self):
        physicians = [
            SimpleNamespace(id=1, display_name='One'),
            SimpleNamespace(id=2, display_name='Two'),
        ]
        contracts = {
            physician.id: SimpleNamespace(
                id=physician.id,
                name=physician.display_name,
                manual_assignment_only=False,
                workload_settings={}, shift_settings={}, night_settings={},
                weekend_settings={},
            )
            for physician in physicians
        }
        templates = {
            10: SimpleNamespace(
                id=10, start_time=time(7, 0), night_shift=False,
                weekend_days=[],
            ),
            20: SimpleNamespace(
                id=20, start_time=time(14, 0), night_shift=False,
                weekend_days=[],
            ),
        }
        instances = []
        for index, facility_id in enumerate((10, 10, 20, 20), start=1):
            template = templates[facility_id]
            start = timezone.make_aware(datetime.combine(
                date(2026, 7, index), template.start_time,
            ))
            instances.append(SimpleNamespace(
                id=index,
                date=start.date(),
                start_datetime=start,
                end_datetime=start + timedelta(hours=8),
                required_staffing=1,
                facility_id=facility_id,
                shift_template_id=template.id,
                shift_template=template,
            ))
        clustered = defaultdict(list, {
            1: [1], 2: [1], 3: [2], 4: [2],
        })

        result = _distribution_score(
            instances,
            physicians,
            clustered,
            contracts,
            {1: {10, 20}, 2: {10, 20}},
        )

        # Two of four assignments must trade categories to reach the feasible
        # one-at-each-facility target for both physicians.
        self.assertAlmostEqual(
            float(result['facility_distribution_score']), 50.0,
        )
        self.assertAlmostEqual(
            float(result['time_distribution_score']), 50.0,
        )

    def test_explicit_shift_rules_remove_templates_from_default_proportionality(self):
        physician = SimpleNamespace(id=1, display_name='Rule Guided')
        early_template = SimpleNamespace(
            id=91, start_time=time(7, 0), night_shift=False,
            weekend_days=[],
        )
        late_template = SimpleNamespace(
            id=92, start_time=time(14, 0), night_shift=False,
            weekend_days=[],
        )
        early_start = timezone.make_aware(datetime(2026, 7, 1, 7, 0))
        late_start = timezone.make_aware(datetime(2026, 7, 2, 14, 0))
        early_instance = SimpleNamespace(
            id=1,
            date=early_start.date(),
            start_datetime=early_start,
            end_datetime=early_start + timedelta(hours=8),
            required_staffing=1,
            facility_id=10,
            shift_template_id=early_template.id,
            shift_template=early_template,
        )
        late_instance = SimpleNamespace(
            id=2,
            date=late_start.date(),
            start_datetime=late_start,
            end_datetime=late_start + timedelta(hours=8),
            required_staffing=1,
            facility_id=20,
            shift_template_id=late_template.id,
            shift_template=late_template,
        )
        contract = SimpleNamespace(
            id=1,
            name='Rule guided',
            manual_assignment_only=False,
            workload_settings={},
            night_settings={},
            weekend_settings={},
            shift_settings={'rules': [{
                'shift_template_ids': [early_template.id, late_template.id],
                'period_rules': [{
                    'period_type': 'SCHEDULE_BLOCK',
                    'units': 'SHIFTS',
                    'min_value': 1,
                }],
            }]},
        )

        result = _distribution_score(
            [early_instance, late_instance],
            [physician],
            defaultdict(list, {early_instance.id: [physician.id]}),
            {physician.id: contract},
            {physician.id: {10, 20}},
        )

        self.assertEqual(result['facility_distribution_score'], Decimal('0'))
        self.assertEqual(result['time_distribution_score'], Decimal('0'))

    def test_proportionality_breaks_ties_without_changing_official_score(self):
        physicians = [
            SimpleNamespace(id=1, active=True, display_name='Regular 1'),
            SimpleNamespace(id=2, active=True, display_name='Regular 2'),
        ]
        contracts = {
            physician.id: SimpleNamespace(
                id=physician.id,
                name=f'Regular {physician.id}',
                manual_assignment_only=False,
                workload_settings={},
                shift_settings={},
                night_settings={},
                weekend_settings={},
            )
            for physician in physicians
        }
        templates = {
            (10, 'early'): SimpleNamespace(
                id=101, start_time=time(7, 0), night_shift=False,
                weekend_days=[],
            ),
            (10, 'late'): SimpleNamespace(
                id=102, start_time=time(14, 0), night_shift=False,
                weekend_days=[],
            ),
            (20, 'early'): SimpleNamespace(
                id=201, start_time=time(7, 0), night_shift=False,
                weekend_days=[],
            ),
            (20, 'late'): SimpleNamespace(
                id=202, start_time=time(14, 0), night_shift=False,
                weekend_days=[],
            ),
        }
        categories = [
            (10, 'early'), (10, 'early'), (10, 'early'),
            (10, 'late'), (10, 'late'), (10, 'late'),
            (20, 'early'), (20, 'late'),
        ]
        instances = []
        for index, category in enumerate(categories, start=1):
            template = templates[category]
            start = timezone.make_aware(datetime.combine(
                date(2026, 7, index), template.start_time,
            ))
            instances.append(SimpleNamespace(
                id=index,
                date=start.date(),
                start_datetime=start,
                end_datetime=start + timedelta(hours=8),
                required_staffing=1,
                facility_id=category[0],
                shift_template_id=template.id,
                shift_template=template,
                is_locked_open=False,
            ))
        balanced = defaultdict(list, {
            1: [1], 2: [1], 4: [1], 8: [1],
            3: [2], 5: [2], 6: [2], 7: [2],
        })
        clustered = defaultdict(list, {
            1: [1], 2: [1], 3: [1], 7: [1],
            4: [2], 5: [2], 6: [2], 8: [2],
        })
        targets = {
            physician.id: {
                'units': 'HOURS',
                'target': Decimal('32'),
                'rules': [],
            }
            for physician in physicians
        }
        scoring_args = (
            targets,
            contracts,
            defaultdict(list),
            {1: {10, 20}, 2: {10, 20}},
            {1: Decimal('0'), 2: Decimal('0')},
        )

        balanced_scoring = _score_schedule(
            instances, physicians, balanced, *scoring_args,
        )
        clustered_scoring = _score_schedule(
            instances, physicians, clustered, *scoring_args,
        )

        self.assertEqual(balanced_scoring['score'], clustered_scoring['score'])
        self.assertEqual(
            balanced_scoring['breakdown']['facility_distribution_score'],
            Decimal('0'),
        )
        self.assertLess(
            balanced_scoring['proportionality_score'],
            clustered_scoring['proportionality_score'],
        )
        self.assertLess(
            balanced_scoring['proportionality_priority_score'],
            clustered_scoring['proportionality_priority_score'],
        )

        repaired_state, repaired_scoring, debug = (
            _repair_proportional_distribution_swaps(
                instances=instances,
                physicians=physicians,
                state=clustered,
                manual_pairs=set(),
                targets=targets,
                contract_by_physician=contracts,
                requests_by_physician_date=defaultdict(list),
                eligible_facilities_by_physician={1: {10, 20}, 2: {10, 20}},
                minimum_rest_by_physician={
                    1: Decimal('0'), 2: Decimal('0'),
                },
                candidate_limit=100,
            )
        )

        self.assertTrue(debug['accepts'])
        self.assertEqual(repaired_scoring['score'], clustered_scoring['score'])
        self.assertLess(
            repaired_scoring['proportionality_score'],
            clustered_scoring['proportionality_score'],
        )
        self.assertLess(
            repaired_scoring['proportionality_priority_score'],
            clustered_scoring['proportionality_priority_score'],
        )
        self.assertEqual(
            sum(len(physician_ids) for physician_ids in repaired_state.values()),
            8,
        )

    def test_schedule_version_violation_report_lists_all_users(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        for index in range(3):
            self._create_assignment_physician(
                f'report{index}@example.com',
                f'Report User {index}',
                facilities=[self.facility],
            )
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        response = self.client.get(f'/api/schedule-versions/{version.id}/violation-report/')

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload['schedule_version']['id'], version.id)
        self.assertEqual(payload['schedule_block']['id'], self.block.id)
        self.assertIn('total_score', payload)
        self.assertIn('score_breakdown', payload)
        self.assertFalse(payload['proportionality']['is_penalty'])
        self.assertEqual(payload['proportionality']['unit'], 'PERCENT')
        self.assertNotIn('targets', payload['proportionality'])
        self.assertNotIn('shift_deviation_assessment', payload['proportionality'])
        self.assertTrue(payload['debug']['violations_recomputed_from_final_assignments'])
        self.assertIn('stale_violation_rows_dropped', payload['debug'])
        self.assertIn('violation_assignment_validation_errors', payload['debug'])
        self.assertIn('night_block_assignment_ids_by_physician', payload['debug'])
        self.assertIn('workload_score_rows', payload['debug'])
        self.assertAlmostEqual(
            sum(row['score_contribution'] for row in payload['debug']['workload_score_rows']),
            payload['score_breakdown']['workload_score'],
        )
        self.assertEqual(payload['score_audit']['warnings'], [])
        self.assertTrue(payload['rule_summary'])
        self.assertAlmostEqual(
            sum(row['total_penalty'] for row in payload['rule_summary']),
            payload['total_score'],
        )
        self.assertAlmostEqual(
            payload['score_audit']['rule_summary_total'],
            payload['total_score'],
        )
        self.assertEqual(
            [user['display_name'] for user in payload['users']],
            sorted(user['display_name'] for user in payload['users']),
        )
        self.assertEqual(len(payload['users']), 3)
        for user in payload['users']:
            self.assertIn('contract_name', user)
            self.assertEqual(user['contract_name'], f"{user['display_name']} Contract")
            self.assertIn('night_shifts', user)
            self.assertIn('violations', user)
            self.assertIn('workload_score', user)
            self.assertAlmostEqual(
                user['total_score'],
                (
                    sum(violation['penalty_amount'] for violation in user['violations'])
                    + user['workload_score']['score_contribution']
                ),
            )
            penalties = [violation['penalty_amount'] for violation in user['violations']]
            self.assertEqual(penalties, sorted(penalties, reverse=True))

    def test_schedule_version_violation_report_includes_selected_physician_requests(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        physician = self._create_assignment_physician(
            'calendar.requests@example.com',
            'Calendar Requests',
            facilities=[self.facility],
        )
        other_physician = self._create_assignment_physician(
            'other.calendar.requests@example.com',
            'Other Calendar Requests',
            facilities=[self.facility],
        )
        request_date = self.block.start_date
        for request_scope, request_type, weight in [
            (ScheduleRequest.RequestScope.USER, ScheduleRequest.RequestType.DAY_OFF, ScheduleRequest.Weight.HIGH),
            (ScheduleRequest.RequestScope.ADMIN, ScheduleRequest.RequestType.SHIFT_ON, ScheduleRequest.Weight.FIXED),
        ]:
            schedule_request = ScheduleRequest.objects.create(
                schedule_block=self.block,
                physician=physician,
                date=request_date,
                request_scope=request_scope,
                request_type=request_type,
                weight=weight,
                created_by=self.scheduler_user,
            )
            if request_type == ScheduleRequest.RequestType.SHIFT_ON:
                schedule_request.shift_templates.add(self.day_template)
        ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=other_physician,
            date=request_date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.MEDIUM,
            created_by=self.scheduler_user,
        )

        response = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/?physician_id={physician.id}'
        )

        self.assertEqual(response.status_code, 200)
        requests = response.json()['requests']
        self.assertEqual(len(requests), 2)
        self.assertEqual({item['physician'] for item in requests}, {physician.id})
        self.assertEqual({item['request_scope'] for item in requests}, {'USER', 'ADMIN'})
        shift_on = next(item for item in requests if item['request_type'] == 'SHIFT_ON')
        self.assertEqual(shift_on['shift_template_ids'], [self.day_template.id])

    def test_schedule_version_violation_report_rejects_invalid_request_physician_id(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)

        response = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/?physician_id=invalid'
        )

        self.assertEqual(response.status_code, 400)

    def test_violation_report_lists_request_penalties_and_audits_scores(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        shift_instance = ScheduleShiftInstance.objects.get(shift_template=self.day_template)
        physician = self._create_assignment_physician(
            'request.report@example.com',
            'Request Report',
            facilities=[self.facility],
        )
        ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=physician,
            date=shift_instance.date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.DAY_OFF,
            weight=ScheduleRequest.Weight.FIXED,
            created_by=self.scheduler_user,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=shift_instance,
            physician=physician,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
        )

        response = self.client.get(f'/api/schedule-versions/{version.id}/violation-report/')

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        request_rows = [
            violation
            for user in payload['users']
            for violation in user['violations']
            if violation['violation_type'].startswith('REQUEST_')
        ]
        self.assertEqual(len(request_rows), 1)
        self.assertEqual(request_rows[0]['violation_type'], 'REQUEST_DAY_OFF_VIOLATION')
        self.assertEqual(request_rows[0]['score_component'], 'request_score')
        self.assertEqual(request_rows[0]['penalty_amount'], payload['score_breakdown']['request_score'])
        self.assertEqual(
            payload['request_violations_summary'],
            {'violations': 1, 'rewards': 0},
        )
        request_summary = [
            row for row in payload['rule_summary']
            if row['score_component'] == 'request_score'
            and row['rule_name'] == 'Request Day Off Violation'
        ]
        self.assertEqual(len(request_summary), 1)
        self.assertEqual(
            request_summary[0]['total_penalty'],
            payload['score_breakdown']['request_score'],
        )
        self.assertEqual(payload['score_audit']['warnings'], [])

    def test_violation_report_summarizes_request_outcomes_by_priority(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        shift_instance = ScheduleShiftInstance.objects.get(
            schedule_version=version,
            shift_template=self.day_template,
        )
        high_physician = self._create_assignment_physician(
            'high.requests@example.com', 'High Requests', facilities=[self.facility],
        )
        medium_physician = self._create_assignment_physician(
            'medium.requests@example.com', 'Medium Requests', facilities=[self.facility],
        )
        low_physician = self._create_assignment_physician(
            'low.requests@example.com', 'Low Requests', facilities=[self.facility],
        )
        for physician in (high_physician, medium_physician):
            ScheduleShiftAssignment.objects.create(
                shift_instance=shift_instance,
                physician=physician,
                created_by=self.scheduler_user,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            )
        for physician, request_type, weight in (
            (high_physician, ScheduleRequest.RequestType.DAY_OFF, ScheduleRequest.Weight.HIGH),
            (medium_physician, ScheduleRequest.RequestType.DAY_ON, ScheduleRequest.Weight.MEDIUM),
            (low_physician, ScheduleRequest.RequestType.DAY_ON, ScheduleRequest.Weight.LOW),
        ):
            ScheduleRequest.objects.create(
                schedule_block=self.block,
                physician=physician,
                date=shift_instance.date,
                request_scope=ScheduleRequest.RequestScope.USER,
                request_type=request_type,
                weight=weight,
                created_by=self.scheduler_user,
            )

        response = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/'
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['request_priority_summary'], {
            'HIGH': {'made': 1, 'granted': 0, 'denied': 1},
            'MEDIUM': {'made': 1, 'granted': 1, 'denied': 0},
            'LOW': {'made': 1, 'granted': 0, 'denied': 1},
        })

    def test_violation_report_lists_consecutive_day_penalties_by_physician(self):
        version = self._create_build_version(
            date(2026, 7, 6),
            date(2026, 7, 8),
        )
        physician = self._create_assignment_physician(
            'consecutive.report@example.com',
            'Consecutive Report',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.workload_settings = {
            'max_days_in_row': '1',
            'max_days_in_row_penalty_weight': '5000',
        }
        contract.save(update_fields=['workload_settings', 'updated_at'])

        instances = [
            self._create_shift_instance(version, self.day_template, target_date)
            for target_date in (
                date(2026, 7, 6),
                date(2026, 7, 7),
                date(2026, 7, 8),
            )
        ]
        for instance in instances:
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                created_by=self.scheduler_user,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            )

        response = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/'
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        user = next(
            row for row in payload['users']
            if row['user_id'] == physician.id
        )
        violations = [
            row for row in user['violations']
            if row['violation_type'] == 'MAX_CONSECUTIVE_DAYS'
        ]
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]['score_component'], 'consecutive_days_score')
        self.assertEqual(violations[0]['configured_limit'], 1)
        self.assertEqual(violations[0]['actual_value'], 3)
        self.assertEqual(violations[0]['penalty_weight'], 5000.0)
        self.assertEqual(violations[0]['penalty_amount'], 5000.0)
        self.assertEqual(
            violations[0]['dates_involved'],
            ['2026-07-06', '2026-07-07', '2026-07-08'],
        )
        self.assertEqual(
            payload['score_audit']['consecutive_days_rows_total'],
            payload['score_breakdown']['consecutive_days_score'],
        )
        self.assertEqual(payload['score_audit']['warnings'], [])

    def test_violation_report_lists_rest_penalty_with_physician_and_shifts(self):
        version = self._create_build_version(
            date(2026, 7, 6),
            date(2026, 7, 6),
        )
        evening_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(18, 0),
            end_time=time(23, 0),
            active_days_of_week=[],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        physician = self._create_assignment_physician(
            'rest.report@example.com',
            'Rest Report',
            facilities=[self.facility],
        )
        instances = [
            self._create_shift_instance(
                version, template, date(2026, 7, 6),
            )
            for template in (self.day_template, evening_template)
        ]
        for instance in instances:
            ScheduleShiftAssignment.objects.create(
                shift_instance=instance,
                physician=physician,
                created_by=self.scheduler_user,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            )

        response = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/'
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        user = next(
            row for row in payload['users']
            if row['user_id'] == physician.id
        )
        violations = [
            row for row in user['violations']
            if row['score_component'] == 'rest_score'
        ]
        self.assertEqual(len(violations), 1)
        self.assertEqual(violations[0]['violation_type'], 'INSUFFICIENT_REST')
        self.assertEqual(violations[0]['dates_involved'], ['2026-07-06'])
        self.assertEqual(len(violations[0]['assignment_details']), 2)
        self.assertEqual(violations[0]['configured_limit'], 10.0)
        self.assertEqual(violations[0]['actual_value'], 2.0)
        self.assertEqual(violations[0]['severity_shortfall'], 8.0)
        self.assertEqual(violations[0]['penalty_amount'], 80000.0)
        self.assertEqual(
            payload['score_audit']['rest_rows_total'],
            payload['score_breakdown']['rest_score'],
        )
        self.assertEqual(payload['score_audit']['warnings'], [])

    def test_violation_report_lists_invalid_assignment_by_physician_and_date(self):
        version = self._create_build_version(
            date(2026, 7, 6),
            date(2026, 7, 6),
        )
        physician = self._create_assignment_physician(
            'ineligible.report@example.com',
            'Ineligible Report',
            facilities=[],
        )
        instance = self._create_shift_instance(
            version, self.day_template, date(2026, 7, 6),
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=physician,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
        )

        response = self.client.get(
            f'/api/schedule-versions/{version.id}/violation-report/'
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        user = next(
            row for row in payload['users']
            if row['user_id'] == physician.id
        )
        violations = [
            row for row in user['violations']
            if row['score_component'] == 'invalid_assignment_score'
        ]
        self.assertEqual(len(violations), 1)
        self.assertEqual(
            violations[0]['violation_type'],
            'FACILITY_INELIGIBLE_ASSIGNMENT',
        )
        self.assertEqual(violations[0]['dates_involved'], ['2026-07-06'])
        self.assertEqual(len(violations[0]['assignment_details']), 1)
        self.assertEqual(
            violations[0]['penalty_amount'],
            payload['score_breakdown']['invalid_assignment_score'],
        )
        self.assertEqual(
            payload['score_audit']['invalid_assignment_rows_total'],
            payload['score_breakdown']['invalid_assignment_score'],
        )
        self.assertEqual(payload['score_audit']['warnings'], [])

    def test_optimizer_and_context_ignore_out_of_range_shift_instances(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        out_of_range_date = self.block.end_date + timedelta(days=30)
        out_of_range_instance = ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=self.block,
            date=out_of_range_date,
            shift_template=self.day_template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime.combine(out_of_range_date, time(7, 0))),
            end_datetime=timezone.make_aware(datetime.combine(out_of_range_date, time(16, 0))),
            required_staffing=1,
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        stale_physician = self._create_assignment_physician(
            'stale.outofrange@example.com',
            'Stale Outrange',
            facilities=[self.facility],
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=out_of_range_instance,
            physician=stale_physician,
            created_by=self.scheduler_user,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
        )
        for index in range(4):
            self._create_assignment_physician(
                f'scoped.optimizer{index}@example.com',
                f'Scoped Optimizer {index}',
                facilities=[self.facility],
            )

        context_response = self.client.get(
            f'/api/schedule-blocks/{self.block.id}/build/?version_id={version.id}'
        )
        optimize_response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(context_response.status_code, 200)
        context_payload = context_response.json()
        self.assertEqual(context_payload['selected_version']['shift_instance_count'], 2)
        self.assertNotIn(
            out_of_range_instance.id,
            [instance['id'] for instance in context_payload['shift_instances']],
        )
        self.assertEqual(optimize_response.status_code, 200)
        payload = optimize_response.json()
        self.assertEqual(payload['debug']['shift_instances_considered'], 2)
        self.assertEqual(payload['debug']['assignment_rows_before'], 0)
        self.assertEqual(payload['debug']['optimizer_assignments_deleted'], 0)
        self.assertEqual(payload['assignments_made'], 3)
        self.assertEqual(payload['unfilled_shift_count'], 0)
        self.assertTrue(out_of_range_instance.assignments.exists())
        self.assertFalse(
            out_of_range_instance.assignments.filter(
                optimizer_run_id=payload['optimizer_run_id'],
            ).exists()
        )
        self.assertEqual(
            sum(item['assigned_shifts'] for item in payload['workload_summary']),
            3,
        )

    def test_optimizer_respects_active_domain_and_facility_eligibility(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        eligible = self._create_assignment_physician(
            'eligible.optimizer@example.com',
            'Eligible Optimizer',
            facilities=[self.facility],
        )
        self._create_assignment_physician(
            'wrong.facility.optimizer@example.com',
            'Wrong Facility',
        )
        self._create_assignment_physician(
            'inactive.optimizer@example.com',
            'Inactive Optimizer',
            facilities=[self.facility],
            active=False,
        )
        other_domain = Domain.objects.create(name='Other Optimizer Domain', active=True)
        other_user = get_user_model().objects.create_user(
            username='other.optimizer@example.com',
            email='other.optimizer@example.com',
            first_name='Other',
            last_name='Domain',
        )
        other_physician = Physician.objects.create(user=other_user, active=True)
        other_contract = Contract.objects.create(
            domain=other_domain,
            name='Other Optimizer Contract',
            active=True,
        )
        other_contract.facilities.set([self.facility])
        ContractUserAssignment.objects.create(
            contract=other_contract,
            domain=other_domain,
            physician=other_physician,
        )

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        assigned_physician_ids = set(
            ScheduleShiftAssignment.objects.filter(shift_instance__schedule_version=version)
            .values_list('physician_id', flat=True)
        )
        self.assertEqual(assigned_physician_ids, {eligible.id})
        self.assertGreater(response.json()['unfilled_shift_count'], 0)

    def test_optimizer_scores_default_minimum_rest_for_back_to_back_shifts(self):
        day_12_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7, 0),
            end_time=time(19, 0),
            active_days_of_week=['Tuesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        night_12_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(19, 0),
            end_time=time(7, 0),
            active_days_of_week=['Tuesday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=True,
        )
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        first = self._create_assignment_physician(
            'rest.first@example.com',
            'Rest First',
            facilities=[self.facility],
        )
        second = self._create_assignment_physician(
            'rest.second@example.com',
            'Rest Second',
            facilities=[self.facility],
        )
        third = self._create_assignment_physician(
            'rest.third@example.com',
            'Rest Third',
            facilities=[self.facility],
        )
        fourth = self._create_assignment_physician(
            'rest.fourth@example.com',
            'Rest Fourth',
            facilities=[self.facility],
        )

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['rest_violations_blocked'], 0)
        day_12 = ScheduleShiftInstance.objects.get(shift_template=day_12_template)
        night_12 = ScheduleShiftInstance.objects.get(shift_template=night_12_template)
        day_physician_id = day_12.assignments.get().physician_id
        night_physician_id = night_12.assignments.get().physician_id
        self.assertNotEqual(day_physician_id, night_physician_id)
        self.assertTrue(
            {day_physician_id, night_physician_id}.issubset(
                {first.id, second.id, third.id, fourth.id}
            )
        )

    def test_optimizer_scores_end_time_rest_rule_after_overnight(self):
        self.day_template.active = False
        self.day_template.save(update_fields=['active'])
        afternoon_template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(12, 0),
            end_time=time(20, 0),
            active_days_of_week=['Tuesday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        physician = self._create_assignment_physician(
            'rest.contract@example.com',
            'Rest Contract',
            facilities=[self.facility],
        )
        contract = Contract.objects.get(user_assignments__physician=physician)
        contract.workload_settings = {
            'min_time_off_hours': '4',
            'min_time_off_penalty_weight': '10000',
            'end_time_rest_rules': [{
                'start_time': '00:00',
                'end_time': '08:00',
                'minimum_hours': '8',
            }],
        }
        contract.save(update_fields=['workload_settings', 'updated_at'])

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        overnight_instance = ScheduleShiftInstance.objects.get(
            shift_template=self.overnight_template
        )
        afternoon_instance = ScheduleShiftInstance.objects.get(
            shift_template=afternoon_template
        )
        self.assertTrue(overnight_instance.assignments.exists())
        self.assertTrue(afternoon_instance.assignments.exists())
        self.assertEqual(
            overnight_instance.assignments.get().physician_id,
            afternoon_instance.assignments.get().physician_id,
        )
        self.assertEqual(response.json()['rest_violations_blocked'], 0)
        self.assertEqual(response.json()['final_rest_violations'], 1)
        self.assertEqual(response.json()['score_breakdown']['rest_score'], 30000.0)

    def test_optimizer_rejects_non_build_version(self):
        self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/generate/',
            data={'domain_id': self.domain.id},
            format='json',
        )
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        version.status = ScheduleVersion.Status.PREVIEW
        version.save(update_fields=['status', 'updated_at'])

        response = self.client.post(
            f'/api/schedule-blocks/{self.block.id}/build/versions/{version.id}/optimize/',
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('BUILD Schedule Version', response.json()['detail'])


class ContractApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = get_user_model().objects.create_user(username='contract-admin', password='password123')
        self.client.force_authenticate(user=self.user)

        self.domain = Domain.objects.create(name='Emergency Medicine', active=True)
        self.facility = Facility.objects.create(name='North Hospital', short_name='North')
        scheduler_role = RoleTemplate.objects.create(
            region=self.domain.region,
            name='Contract Test Scheduler',
            permissions=sorted(SCHEDULER_DEFAULTS),
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=self.user,
            role=DomainMembership.Role.SCHEDULER,
            role_template=scheduler_role,
            clinically_active=False,
        )

        physician_user = get_user_model().objects.create_user(
            username='physician.contract@example.com',
            email='physician.contract@example.com',
            first_name='Casey',
            last_name='Ng',
            password='password123',
        )
        self.physician = Physician.objects.create(user=physician_user, display_name='Casey Ng')
        clinical_role = RoleTemplate.objects.create(
            region=self.domain.region,
            name='Contract Test Clinician',
            permissions=sorted(CLINICAL_DEFAULTS),
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=physician_user,
            role=DomainMembership.Role.STAFF_PHYSICIAN,
            role_template=clinical_role,
            clinically_active=True,
        )

    def _build_payload(self):
        return {
            'domain': self.domain.id,
            'name': 'Full Time 120 Hours',
            'active': True,
            'manual_assignment_only': False,
            'facility_ids': [self.facility.id],
            'assigned_user_ids': [self.physician.id],
            'facility_settings': {
                'rules': [{
                    'facility_id': self.facility.id,
                    'period_rules': [{
                        'period_type': 'MONTH',
                        'units': 'SHIFTS',
                        'min_value': '4',
                        'max_value': '6',
                        'min_penalty_weight': '10',
                        'max_penalty_weight': '20',
                        'spread_violations': False,
                    }],
                }],
            },
            'workload_settings': {
                'period_rules': [
                    {
                        'period_type': 'SCHEDULE_BLOCK',
                        'units': 'HOURS',
                        'min_value': '415',
                        'max_value': '425',
                        'penalty_weight': '100',
                        'hard_soft': 'SOFT',
                        'spread_violations': False,
                    },
                    {
                        'period_type': 'MONTH',
                        'units': 'HOURS',
                        'min_value': '130',
                        'max_value': '150',
                        'penalty_weight': '50',
                        'hard_soft': 'SOFT',
                        'spread_violations': True,
                    },
                    {
                        'period_type': 'WEEK',
                        'units': 'HOURS',
                        'min_value': '20',
                        'max_value': '40',
                        'penalty_weight': '25',
                        'hard_soft': 'SOFT',
                        'spread_violations': False,
                    },
                ],
                'min_time_off_hours': '12',
                'min_time_off_penalty_weight': '30',
                'min_time_off_hard_soft': 'SOFT',
                'end_time_rest_rules': [{
                    'start_time': '22:00',
                    'end_time': '03:00',
                    'minimum_hours': '14',
                }],
                'circadian_enabled': True,
                'circadian_penalty_weight': '40',
                'min_days_in_row': '2',
                'max_days_in_row': '6',
                'min_same_shifts_in_row': '1',
                'max_same_shifts_in_row': '4',
            },
            'shift_settings': {
                'rules': [],
            },
            'night_settings': {
                'period_rules': [],
            },
            'weekend_settings': {
                'period_rules': [],
            },
            'request_settings': {
                'allow_day_off': True,
                'allow_shift_off': True,
                'allow_day_on': True,
                'allow_shift_on': True,
                'high_request_limit': '5',
                'medium_request_limit': '7',
                'low_request_limit': '',
                'low_request_unlimited': True,
                'weekend_request_limit': '2',
                'weight_low': '10',
                'weight_medium': '20',
                'weight_high': '30',
                'weight_fixed': '1000',
            },
        }

    def test_baseline_shared_rules_update_multiple_contracts_atomically(self):
        first = Contract.objects.create(
            domain=self.domain, name='First Contract',
            workload_settings={'period_rules': []},
            request_settings={'high_request_limit': '3'},
        )
        second = Contract.objects.create(
            domain=self.domain, name='Second Contract',
            workload_settings={'period_rules': []},
            request_settings={'high_request_limit': '4'},
        )
        first.facilities.add(self.facility)
        second.facilities.add(self.facility)

        response = self.client.patch(
            '/api/contract-baseline-rules/',
            data={
                'domain': self.domain.id,
                'contracts': [
                    {'id': first.id, 'request_settings': {'high_request_limit': '7'}},
                    {'id': second.id, 'request_settings': {'high_request_limit': '8'}},
                ],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.request_settings['high_request_limit'], '7')
        self.assertEqual(second.request_settings['high_request_limit'], '8')

        rejected = self.client.patch(
            '/api/contract-baseline-rules/',
            data={
                'domain': self.domain.id,
                'contracts': [
                    {'id': first.id, 'request_settings': {'high_request_limit': '9'}},
                    {'id': second.id, 'facility_ids': [999999]},
                ],
            },
            format='json',
        )
        self.assertEqual(rejected.status_code, 400)
        first.refresh_from_db()
        self.assertEqual(first.request_settings['high_request_limit'], '7')

    def test_baseline_shared_rules_update_facility_period_limits(self):
        contract = Contract.objects.create(
            domain=self.domain,
            name='Facility Target Contract',
            workload_settings={'period_rules': []},
            facility_settings={'rules': []},
        )
        contract.facilities.add(self.facility)

        response = self.client.patch(
            '/api/contract-baseline-rules/',
            data={
                'domain': self.domain.id,
                'contracts': [{
                    'id': contract.id,
                    'facility_ids': [self.facility.id],
                    'facility_settings': {'rules': [{
                        'facility_id': self.facility.id,
                        'period_rules': [{
                            'period_type': 'SCHEDULE_BLOCK',
                            'units': 'SHIFTS',
                            'min_value': '7',
                            'max_value': '8',
                            'min_penalty_weight': '10000',
                            'max_penalty_weight': '12000',
                            'spread_violations': True,
                        }],
                    }]},
                }],
            },
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        contract.refresh_from_db()
        rule = contract.facility_settings['rules'][0]['period_rules'][0]
        self.assertEqual(rule['min_value'], '7')
        self.assertEqual(rule['max_value'], '8')
        self.assertEqual(rule['min_penalty_weight'], '10000')
        self.assertEqual(rule['max_penalty_weight'], '12000')
        self.assertTrue(rule['spread_violations'])

    def test_baseline_requests_can_unlink_and_edit_shared_penalty(self):
        contract = Contract.objects.create(
            domain=self.domain, name='Linked Request Contract',
            workload_settings={'period_rules': []},
            request_settings={'weight_high': '7000'},
        )
        contract.facilities.add(self.facility)
        linked = self.client.put('/api/contract-request-penalties/', data={
            'domain': self.domain.id,
            'penalties': {
                'weight_fixed': '', 'weight_high': '25000',
                'weight_medium': '', 'weight_low': '',
            },
            'contracts': [
                {'id': contract.id, 'shared_fields': ['weight_high']},
            ],
        }, format='json')
        self.assertEqual(linked.status_code, 200)

        response = self.client.patch('/api/contract-baseline-rules/', data={
            'domain': self.domain.id,
            'contracts': [{
                'id': contract.id,
                'request_settings': {'weight_high': '26000'},
                'request_penalty_shared_fields': [],
            }],
        }, format='json')

        self.assertEqual(response.status_code, 200)
        contract.refresh_from_db()
        self.assertEqual(contract.request_settings['weight_high'], '26000')
        self.assertEqual(contract.request_penalty_shared_fields, [])

    def test_create_contract_persists_multiple_period_rules(self):
        response = self.client.post('/api/contracts/', data=self._build_payload(), format='json')

        self.assertEqual(response.status_code, 201)
        payload = response.json()
        self.assertEqual(payload['name'], 'Full Time 120 Hours')
        self.assertEqual(payload['domain'], self.domain.id)
        self.assertEqual(len(payload['workload_settings']['period_rules']), 3)
        self.assertEqual(
            [rule['period_type'] for rule in payload['workload_settings']['period_rules']],
            ['SCHEDULE_BLOCK', 'MONTH', 'WEEK'],
        )
        self.assertEqual(payload['assigned_users_count'], 1)
        self.assertEqual(
            payload['workload_settings']['end_time_rest_rules'],
            [{
                'start_time': '22:00',
                'end_time': '03:00',
                'minimum_hours': '14',
            }],
        )
        self.assertEqual(
            payload['facility_settings']['rules'][0]['period_rules'][0]['min_value'],
            '4',
        )
        self.assertNotIn(
            'min_same_shifts_in_row', payload['workload_settings'],
        )
        self.assertNotIn(
            'min_same_shifts_in_row_penalty_weight',
            payload['workload_settings'],
        )

    def test_contract_rejects_invalid_end_time_rest_window(self):
        payload = self._build_payload()
        payload['workload_settings']['end_time_rest_rules'][0][
            'end_time'
        ] = '22:00'

        response = self.client.post('/api/contracts/', data=payload, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertIn('must be different', str(response.json()))

    def test_create_contract_persists_shift_group_in_a_row_rule(self):
        payload = self._build_payload()
        payload['shift_settings'] = {
            'rules': [{
                'label': 'Day shift streak',
                'shift_template_ids': [101],
                'period_rules': [],
                'max_same_shifts_in_row': '4.0',
                'max_same_shifts_in_row_penalty_weight': '1000.0',
                'spread_violations': True,
            }],
        }

        response = self.client.post('/api/contracts/', data=payload, format='json')

        self.assertEqual(response.status_code, 201)
        stored = response.json()['shift_settings']['rules'][0]
        self.assertEqual(stored['max_same_shifts_in_row'], '4')
        self.assertEqual(
            stored['max_same_shifts_in_row_penalty_weight'], '1000',
        )
        self.assertTrue(stored['spread_violations'])
        self.assertEqual(stored['period_rules'], [])

    def test_facility_period_rule_scores_each_users_assignments(self):
        response = self.client.post(
            '/api/contracts/', data=self._build_payload(), format='json',
        )
        contract = Contract.objects.get(id=response.json()['id'])
        assigned_instances = [
            SimpleNamespace(
                id=index,
                facility_id=self.facility.id,
                shift_template_id=index,
                date=date(2026, 10, 5 + index),
            )
            for index in (1, 2)
        ]
        instances = [
            SimpleNamespace(
                id=3, facility_id=self.facility.id,
                shift_template_id=3, date=date(2026, 10, 1),
            ),
            *assigned_instances,
            SimpleNamespace(
                id=4, facility_id=self.facility.id,
                shift_template_id=4, date=date(2026, 10, 31),
            ),
        ]

        report = _shift_period_report(
            instances,
            [self.physician],
            {instance.id: (self.physician.id,) for instance in assigned_instances},
            {self.physician.id: contract},
            details=True,
        )

        self.assertEqual(report['score'], Decimal('20'))
        self.assertEqual(len(report['violations']), 1)
        self.assertEqual(
            report['violations'][0]['violation_type'],
            'FACILITY_RULE_UNDER_MINIMUM',
        )
        self.assertEqual(report['violations'][0]['shift_rule_label'], self.facility.name)

    def test_user_rule_override_inherits_unmodified_parent_rules(self):
        create_response = self.client.post(
            '/api/contracts/', data=self._build_payload(), format='json',
        )
        contract_payload = create_response.json()
        assignment_id = contract_payload['assigned_users'][0]['assignment_id']

        response = self.client.patch(
            f'/api/contract-user-overrides/{assignment_id}/',
            data={'overrides': {
                'workload_settings.period_rules.0.max_value': '450.5',
                'request_settings.high_request_limit': '8',
                'facility_settings.rules.0.period_rules.0.min_value': '5',
            }},
            format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()['facilities'],
            [{'id': self.facility.id, 'name': self.facility.name}],
        )
        rules = {row['path']: row for row in response.json()['rules']}
        self.assertEqual(
            rules['workload_settings.period_rules.0.max_value'][
                'effective_value'
            ],
            '450.5',
        )
        self.assertEqual(
            rules['workload_settings.period_rules.0.min_value'][
                'effective_value'
            ],
            '415',
        )
        self.assertEqual(
            rules['facility_settings.rules.0.period_rules.0.min_value']['effective_value'],
            '5',
        )
        self.assertIn(
            self.facility.name,
            rules['facility_settings.rules.0.period_rules.0.min_value']['label'],
        )
        contract = Contract.objects.get(id=contract_payload['id'])
        self.assertEqual(
            contract.workload_settings['period_rules'][0]['max_value'],
            '425',
        )
        assignment = ContractUserAssignment.objects.get(id=assignment_id)
        self.assertEqual(assignment.overrides_updated_by, self.user)
        self.assertIsNotNone(assignment.overrides_updated_at)

        policy = api._get_request_policy(
            self.physician, domain=self.domain,
        )
        self.assertEqual(policy['limits']['HIGH'], 8)
        self.assertEqual(policy['limits']['MEDIUM'], 7)

    def test_user_overrides_list_flags_only_effective_differences(self):
        create_response = self.client.post(
            '/api/contracts/', data=self._build_payload(), format='json',
        )
        assignment_id = create_response.json()['assigned_users'][0][
            'assignment_id'
        ]
        self.client.patch(
            f'/api/contract-user-overrides/{assignment_id}/',
            data={'overrides': {
                'workload_settings.period_rules.0.max_value': '450',
            }},
            format='json',
        )

        list_response = self.client.get(
            f'/api/contract-user-overrides/?domain={self.domain.id}',
        )
        self.assertEqual(list_response.status_code, 200)
        self.assertEqual(
            [(row['user_name'], row['override_count'])
             for row in list_response.json()],
            [('Casey Ng', 1)],
        )
        contracts_response = self.client.get(
            f'/api/contracts/?domain={self.domain.id}',
        )
        assigned_user = contracts_response.json()[0]['assigned_users'][0]
        self.assertTrue(assigned_user['has_overrides'])
        self.assertEqual(assigned_user['override_count'], 1)

        restore_response = self.client.delete(
            f'/api/contract-user-overrides/{assignment_id}/',
        )
        self.assertEqual(restore_response.status_code, 200)
        self.assertEqual(restore_response.json()['override_count'], 0)
        self.assertEqual(
            self.client.get('/api/contract-user-overrides/').json(), [],
        )

    def test_user_override_rejects_structural_or_unknown_rule_paths(self):
        create_response = self.client.post(
            '/api/contracts/', data=self._build_payload(), format='json',
        )
        assignment_id = create_response.json()['assigned_users'][0][
            'assignment_id'
        ]

        response = self.client.patch(
            f'/api/contract-user-overrides/{assignment_id}/',
            data={'overrides': {
                'workload_settings.period_rules.0.period_type': 'MONTH',
            }},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('Unknown or structural rule', response.json()['overrides'])
        detail = self.client.get(
            f'/api/contract-user-overrides/{assignment_id}/',
        ).json()
        self.assertNotIn(
            'workload_settings.period_rules.0.hard_soft',
            {rule['path'] for rule in detail['rules']},
        )
        self.assertNotIn(
            'workload_settings.period_rules.0.spread_violations',
            {rule['path'] for rule in detail['rules']},
        )
        self.assertNotIn(
            'workload_settings.min_same_shifts_in_row',
            {rule['path'] for rule in detail['rules']},
        )
        self.assertNotIn(
            'workload_settings.min_same_shifts_in_row_penalty_weight',
            {rule['path'] for rule in detail['rules']},
        )

    def test_contract_assignment_uses_role_in_contract_domain_only(self):
        membership = DomainMembership.objects.get(
            domain=self.domain,
            user=self.physician.user,
        )
        membership.role = DomainMembership.Role.APP
        membership.save(update_fields=['role'])
        other_domain = Domain.objects.create(name='Other Contract Domain', active=True)
        DomainMembership.objects.create(
            domain=other_domain,
            user=self.physician.user,
            role=DomainMembership.Role.VIEW_ONLY,
        )

        response = self.client.post('/api/contracts/', data=self._build_payload(), format='json')

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['assigned_users_count'], 1)

    def test_create_contract_can_enable_manual_assignment_only(self):
        payload = self._build_payload()
        payload['manual_assignment_only'] = True

        response = self.client.post('/api/contracts/', data=payload, format='json')

        self.assertEqual(response.status_code, 201)
        self.assertTrue(response.json()['manual_assignment_only'])
        self.assertTrue(Contract.objects.get(id=response.json()['id']).manual_assignment_only)

    def test_edit_contract_updates_name_and_assignments(self):
        create_response = self.client.post('/api/contracts/', data=self._build_payload(), format='json')
        contract_id = create_response.json()['id']

        patch_response = self.client.patch(
            f'/api/contracts/{contract_id}/',
            data={
                'name': 'Nocturnist 12 Shifts',
                'assigned_user_ids': [],
            },
            format='json',
        )

        self.assertEqual(patch_response.status_code, 200)
        patch_payload = patch_response.json()
        self.assertEqual(patch_payload['name'], 'Nocturnist 12 Shifts')
        self.assertEqual(patch_payload['assigned_users_count'], 0)

    def test_edit_contract_marks_existing_schedule_scores_stale(self):
        create_response = self.client.post('/api/contracts/', data=self._build_payload(), format='json')
        contract_id = create_response.json()['id']
        now = timezone.now()
        block = ScheduleBlock.objects.create(
            start_date=date(2026, 12, 1),
            end_date=date(2027, 1, 31),
            request_open_datetime=now,
            request_close_datetime=now + timedelta(days=1),
        )
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=self.domain,
            name='Build 1',
        )
        optimizer_run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            final_score=Decimal('5000'),
        )

        patch_response = self.client.patch(
            f'/api/contracts/{contract_id}/',
            data={'night_settings': {'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK',
                'min_shifts': '2',
                'max_shifts': '6',
                'min_penalty_weight': '10000',
                'max_penalty_weight': '10000',
            }]}},
            format='json',
        )

        self.assertEqual(patch_response.status_code, 200)
        version.refresh_from_db()
        optimizer_run.refresh_from_db()
        self.assertTrue(version.score_is_stale)
        self.assertTrue(optimizer_run.score_is_stale)

    def test_deactivate_then_reactivate_contract(self):
        create_response = self.client.post('/api/contracts/', data=self._build_payload(), format='json')
        contract_id = create_response.json()['id']

        deactivate_response = self.client.post(f'/api/contracts/{contract_id}/deactivate/', data={}, format='json')
        self.assertEqual(deactivate_response.status_code, 200)
        self.assertFalse(deactivate_response.json()['active'])

        reactivate_response = self.client.post(f'/api/contracts/{contract_id}/reactivate/', data={}, format='json')
        self.assertEqual(reactivate_response.status_code, 200)
        self.assertTrue(reactivate_response.json()['active'])

    def test_duplicate_contract_creates_active_copy(self):
        payload = self._build_payload()
        payload['manual_assignment_only'] = True
        create_response = self.client.post('/api/contracts/', data=payload, format='json')
        contract_id = create_response.json()['id']

        duplicate_response = self.client.post(f'/api/contracts/{contract_id}/duplicate/', data={}, format='json')

        self.assertEqual(duplicate_response.status_code, 201)
        duplicate_payload = duplicate_response.json()
        self.assertTrue(duplicate_payload['active'])
        self.assertTrue(duplicate_payload['manual_assignment_only'])
        self.assertIn('(Copy)', duplicate_payload['name'])
        self.assertEqual(duplicate_payload['domain'], self.domain.id)

    def test_delete_contract_without_assigned_users(self):
        payload = self._build_payload()
        payload['assigned_user_ids'] = []
        create_response = self.client.post('/api/contracts/', data=payload, format='json')
        contract_id = create_response.json()['id']

        delete_response = self.client.delete(f'/api/contracts/{contract_id}/')

        self.assertEqual(delete_response.status_code, 204)
        self.assertFalse(Contract.objects.filter(id=contract_id).exists())

    def test_delete_contract_with_assigned_users_is_rejected(self):
        create_response = self.client.post('/api/contracts/', data=self._build_payload(), format='json')
        contract_id = create_response.json()['id']

        delete_response = self.client.delete(f'/api/contracts/{contract_id}/')

        self.assertEqual(delete_response.status_code, 400)
        self.assertEqual(
            delete_response.json()['detail'],
            'Remove all assigned users before deleting this Contract.',
        )
        self.assertTrue(Contract.objects.filter(id=contract_id).exists())

    def test_inactive_contract_cannot_be_assigned(self):
        payload = self._build_payload()
        payload['active'] = False

        response = self.client.post('/api/contracts/', data=payload, format='json')

        self.assertEqual(response.status_code, 400)
        self.assertIn('assigned_user_ids', response.json())

    def test_request_penalties_apply_only_to_selected_contract_priorities(self):
        first_payload = self._build_payload()
        first_payload['request_settings'] = {
            'weight_fixed': '9000', 'weight_high': '7000',
            'weight_medium': '3000', 'weight_low': '1000',
        }
        first = self.client.post('/api/contracts/', data=first_payload, format='json').json()
        second_payload = self._build_payload()
        second_payload['name'] = 'Part Time'
        second_payload['assigned_user_ids'] = []
        second_payload['request_settings'] = {
            'weight_fixed': '8000', 'weight_high': '6000',
            'weight_medium': '2000', 'weight_low': '500',
        }
        second = self.client.post('/api/contracts/', data=second_payload, format='json').json()

        response = self.client.put('/api/contract-request-penalties/', data={
            'domain': self.domain.id,
            'penalties': {
                'weight_fixed': '50000', 'weight_high': '25000',
                'weight_medium': '10000', 'weight_low': '2500',
            },
            'contracts': [
                {'id': first['id'], 'shared_fields': ['weight_fixed', 'weight_high', 'weight_medium', 'weight_low']},
                {'id': second['id'], 'shared_fields': ['weight_fixed', 'weight_high']},
            ],
        }, format='json')

        self.assertEqual(response.status_code, 200)
        first_contract = Contract.objects.get(id=first['id'])
        second_contract = Contract.objects.get(id=second['id'])
        self.assertEqual(first_contract.request_settings['weight_medium'], '10000')
        self.assertEqual(second_contract.request_settings['weight_high'], '25000')
        self.assertEqual(second_contract.request_settings['weight_medium'], '2000')
        self.assertEqual(
            second_contract.request_penalty_shared_fields,
            ['weight_fixed', 'weight_high'],
        )

    def test_editing_contract_cannot_diverge_from_linked_request_penalty(self):
        payload = self._build_payload()
        payload['request_settings'] = {'weight_high': '7000'}
        created = self.client.post('/api/contracts/', data=payload, format='json').json()
        self.client.put('/api/contract-request-penalties/', data={
            'domain': self.domain.id,
            'penalties': {
                'weight_fixed': '', 'weight_high': '25000',
                'weight_medium': '', 'weight_low': '',
            },
            'contracts': [
                {'id': created['id'], 'shared_fields': ['weight_high']},
            ],
        }, format='json')
        edit_payload = self._build_payload()
        edit_payload['request_settings'] = {'weight_high': '1'}

        response = self.client.put(
            f"/api/contracts/{created['id']}/", data=edit_payload, format='json',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['request_settings']['weight_high'], '25000')
