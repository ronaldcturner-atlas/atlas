import json
from decimal import Decimal
from datetime import date, datetime, time
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Physician
from apps.domains.models import Domain
from apps.facilities.models import Facility

from .models import (
    Contract,
    ContractUserAssignment,
    OptimizerRun,
    ScheduleBlock,
    ScheduleRequest,
    ScheduleShiftAssignment,
    ScheduleShiftInstance,
    ScheduleVersion,
    ShiftTemplate,
)
from .optimizer import optimize_schedule_version
from .workload_feasibility import (
    _aggregate_hour_rule_bounds,
    _target_adjustment_preview,
)


class ExplainWorkloadFeasibilityCommandTests(TestCase):
    def test_overlapping_period_capacity_matches_42_full_and_two_fractional_users(self):
        def row(period, start, end, minimum, maximum):
            return {'period': period, 'period_start': start, 'period_end': end,
                    'effective_min_hours': minimum, 'effective_max_hours': maximum}
        full = [
            row('MONTH', '2026-12-01', '2026-12-31', 100, 140),
            row('MONTH', '2027-01-01', '2027-01-31', 100, 140),
            row('SCHEDULE_BLOCK', '2026-12-01', '2027-01-31', 200, 280),
        ]
        fractional = [
            row('MONTH', '2026-12-01', '2026-12-31', 60, 70),
            row('MONTH', '2027-01-01', '2027-01-31', 60, 70),
        ]
        full_min, full_max = _aggregate_hour_rule_bounds(full)
        part_min, part_max = _aggregate_hour_rule_bounds(fractional)
        self.assertEqual(full_min * 42 + part_min * 2, Decimal('8640'))
        self.assertEqual(full_max * 42 + part_max * 2, Decimal('12040'))
        self.assertEqual(_aggregate_hour_rule_bounds(full + full), (full_min, full_max))
        full[-1]['effective_min_hours'] = 220
        full[-1]['effective_max_hours'] = 260
        self.assertEqual(_aggregate_hour_rule_bounds(full), (Decimal('220'), Decimal('260')))
        full[-1]['effective_max_hours'] = None
        self.assertEqual(_aggregate_hour_rule_bounds(full), (Decimal('220'), Decimal('280')))

    def test_overlapping_rules_drive_correct_maximum_adjustment_preview(self):
        for contract in self.contracts:
            contract.workload_settings = {'period_rules': [
                {'period_type': period, 'units': 'HOURS', 'min_value': '0', 'max_value': '4'}
                for period in ('SCHEDULE_BLOCK', 'WEEK')
            ]}
            contract.save(update_fields=['workload_settings'])
        report = self._run()['aggregate_feasibility']
        self.assertEqual(report['sum_effective_maximum_hours'], 8)
        self.assertEqual(report['status'], 'maximum_infeasible')
        self.assertEqual(report['fte_adjustment_preview']['direction'], 'increase_maximum')
        self.assertEqual(report['fte_adjustment_preview']['required_adjustment_hours'], 10)
        self.assertFalse(report['fte_adjustment_preview']['can_preview'])
        self.assertEqual(report['fte_adjustment_preview']['proposals'], [])
        self.assertIn(
            'monthly or weekly Contract limits remain binding',
            report['fte_adjustment_preview']['reason'],
        )

    def test_maximum_adjustment_crosses_whole_shift_capacity_in_one_pass(self):
        physician_rows = [
            {
                'physician_id': index,
                'physician': f'Physician {index}',
                'fte': 1.0,
                'current_target_hours': 120.0,
                'effective_min_hours': 115.0,
                'effective_max_hours': 125.0,
            }
            for index in range(1, 10)
        ]

        preview = _target_adjustment_preview(
            'maximum_infeasible',
            physician_rows,
            Decimal('1332'),
            Decimal('0'),
            Decimal('1116'),
            Decimal('4'),
        )

        self.assertTrue(preview['can_preview'])
        self.assertEqual(preview['required_adjustment_hours'], 216.0)
        self.assertEqual(
            sum(
                int(Decimal(str(row['proposed_maximum_hours'])) / Decimal('4'))
                * 4
                for row in preview['proposals']
            ),
            1332,
        )
        self.assertTrue(all(
            row['proposed_maximum_hours'] == 148.0
            for row in preview['proposals']
        ))

    def test_maximum_adjustment_can_raise_zero_bounds_without_changing_targets(self):
        physician_rows = [
            {
                'physician_id': index,
                'physician': f'Physician {index}',
                'fte': 1.0,
                'current_target_hours': 0.0,
                'effective_min_hours': 0.0,
                'effective_max_hours': 0.0,
            }
            for index in range(1, 3)
        ]

        preview = _target_adjustment_preview(
            'maximum_infeasible',
            physician_rows,
            Decimal('20'),
            Decimal('0'),
            Decimal('0'),
            Decimal('10'),
        )

        self.assertTrue(preview['can_preview'])
        self.assertEqual(preview['recommended_bound_change_percent'], None)
        self.assertTrue(all(
            row['proposed_target_hours'] == 0.0
            and row['proposed_minimum_hours'] == 0.0
            and row['proposed_maximum_hours'] == 10.0
            for row in preview['proposals']
        ))

    def test_adjustment_uses_only_block_capacity_not_binding_month_limits(self):
        physician_rows = [
            {
                'physician_id': 1,
                'physician': 'Month Bound',
                'fte': 1.0,
                'current_target_hours': 120.0,
                'effective_min_hours': 115.0,
                'effective_max_hours': 125.0,
                '_maximum_target_adjustment_capacity_hours': 0.0,
            },
            {
                'physician_id': 2,
                'physician': 'Block Adjustable',
                'fte': 1.0,
                'current_target_hours': 120.0,
                'effective_min_hours': 115.0,
                'effective_max_hours': 125.0,
                '_maximum_target_adjustment_capacity_hours': 60.0,
            },
        ]

        preview = _target_adjustment_preview(
            'maximum_infeasible',
            physician_rows,
            Decimal('290'),
            Decimal('0'),
            Decimal('250'),
            Decimal('1'),
        )

        self.assertTrue(preview['can_preview'])
        self.assertEqual(preview['required_adjustment_hours'], 40.0)
        self.assertEqual(len(preview['proposals']), 1)
        self.assertEqual(preview['proposals'][0]['physician'], 'Block Adjustable')
        self.assertEqual(preview['proposals'][0]['proposed_maximum_hours'], 165.0)

    def test_adjustment_refuses_repeating_when_non_block_capacity_is_insufficient(self):
        physician_rows = [{
            'physician_id': 1,
            'physician': 'Month Bound',
            'fte': 1.0,
            'current_target_hours': 120.0,
            'effective_min_hours': 115.0,
            'effective_max_hours': 125.0,
            '_maximum_target_adjustment_capacity_hours': 10.0,
        }]

        preview = _target_adjustment_preview(
            'maximum_infeasible',
            physician_rows,
            Decimal('145'),
            Decimal('0'),
            Decimal('125'),
            Decimal('1'),
        )

        self.assertFalse(preview['can_preview'])
        self.assertEqual(preview['proposals'], [])
        self.assertIn('monthly or weekly Contract limits remain binding', preview['reason'])

    def test_adjustment_rebalances_shared_contract_baseline_after_membership_change(self):
        current_values = (
            (147, 142, 152),
            (147, 142, 152),
            (120, 115, 125),
            (120, 115, 125),
        )
        physician_rows = [
            {
                'physician_id': index,
                'physician': f'Physician {index}',
                'fte': 1.0,
                'current_target_hours': target,
                'effective_min_hours': minimum,
                'effective_max_hours': maximum,
                '_adjustment_cohort_key': (1, Decimal('120'), Decimal('115'), Decimal('125')),
                '_adjustment_baseline_minimum_hours': 115.0,
                '_adjustment_baseline_maximum_hours': 125.0,
            }
            for index, (target, minimum, maximum) in enumerate(
                current_values, start=1,
            )
        ]

        preview = _target_adjustment_preview(
            'maximum_infeasible',
            physician_rows,
            Decimal('640'),
            Decimal('0'),
            Decimal('554'),
            Decimal('4'),
        )

        self.assertTrue(preview['can_preview'])
        self.assertEqual(
            {row['proposed_target_hours'] for row in preview['proposals']},
            {120.0, 147.0},
        )
        self.assertEqual(
            {row['proposed_minimum_hours'] for row in preview['proposals']},
            {115.0, 142.0},
        )
        self.assertEqual(
            {row['proposed_maximum_hours'] for row in preview['proposals']},
            {160.0},
        )

    def setUp(self):
        self.domain = Domain.objects.create(name='Physician', active=True)
        self.facility = Facility.objects.create(name='Hours Hospital', short_name='Hours')
        self.block = ScheduleBlock.objects.create(
            start_date=date(2026, 7, 1),
            end_date=date(2026, 7, 1),
            request_open_datetime=timezone.make_aware(datetime(2026, 6, 1, 8)),
            request_close_datetime=timezone.make_aware(datetime(2026, 6, 2, 8)),
            build_status=ScheduleBlock.BuildStatus.BUILD,
        )
        self.version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Workload fixture',
            status=ScheduleVersion.Status.BUILD,
        )
        template = ShiftTemplate.objects.create(
            facility=self.facility,
            start_time=time(7),
            end_time=time(17),
            active_days_of_week=['Wednesday'],
            weekend_days=[],
            default_staffing_count=1,
        )
        self.instance = ScheduleShiftInstance.objects.create(
            schedule_block=self.block,
            schedule_version=self.version,
            shift_template=template,
            facility=self.facility,
            date=date(2026, 7, 1),
            start_datetime=timezone.make_aware(datetime(2026, 7, 1, 7)),
            end_datetime=timezone.make_aware(datetime(2026, 7, 1, 17)),
            required_staffing=1,
        )
        self.physicians = []
        self.contracts = []
        for index, last_name in enumerate(('Turner', 'Full')):
            user = get_user_model().objects.create_user(
                username=f'workload{index}@example.com',
                first_name='Workload',
                last_name=last_name,
            )
            physician = Physician.objects.create(
                user=user,
                display_name=f'Workload {last_name}',
                fte='0.50' if last_name == 'Turner' else '1.00',
            )
            contract = Contract.objects.create(
                domain=self.domain,
                name=f'{last_name} Contract',
                active=True,
            )
            contract.facilities.add(self.facility)
            ContractUserAssignment.objects.create(
                contract=contract,
                domain=self.domain,
                physician=physician,
            )
            self.physicians.append(physician)
            self.contracts.append(contract)

    def _set_ranges(self, minimum, maximum):
        for contract in self.contracts:
            contract.workload_settings = {
                'period_rules': [{
                    'period_type': 'SCHEDULE_BLOCK',
                    'units': 'HOURS',
                    'min_value': str(minimum),
                    'max_value': str(maximum),
                    'min_penalty_weight': '100',
                    'max_penalty_weight': '100',
                }],
            }
            contract.save(update_fields=['workload_settings', 'updated_at'])

    def _run(self, optimizer_run=None):
        stdout = StringIO()
        options = {
            'schedule_block_id': self.block.id,
            'domain': self.domain.name,
            'stdout': stdout,
        }
        if optimizer_run is not None:
            options['optimizer_run_id'] = optimizer_run.id
        call_command('explain_workload_feasibility', **options)
        return json.loads(stdout.getvalue())

    def test_aggregate_minimum_infeasible(self):
        self._set_ranges(6, 20)

        report = self._run()

        aggregate = report['aggregate_feasibility']
        self.assertEqual(aggregate['sum_effective_minimum_hours'], 12.0)
        self.assertEqual(aggregate['status'], 'minimum_infeasible')
        self.assertIn('collectively infeasible', aggregate['interpretation'])
        preview = aggregate['fte_adjustment_preview']
        self.assertEqual(preview['direction'], 'decrease_minimum')
        self.assertEqual(preview['required_adjustment_hours'], 10.0)
        self.assertEqual(preview['total_applicable_bound_hours'], 12.0)
        self.assertAlmostEqual(preview['recommended_target_change_percent'], 1000 / 12)
        self.assertEqual(preview['adjustment_hours_per_fte'], 7)
        # A ten-hour shift cannot be made feasible by lowering both six-hour
        # minimums to one hour: each would still consume a complete shift of
        # achievable capacity. One bound must cross the zero-hour boundary.
        self.assertEqual(
            sorted(row['adjustment_hours'] for row in preview['proposals']),
            [0.0, 6.0],
        )
        self.assertLessEqual(
            sum(row['proposed_minimum_hours'] for row in preview['proposals']),
            aggregate['total_available_scheduled_hours'],
        )
        self.assertAlmostEqual(
            sum(row['proposed_bound_hours'] for row in preview['proposals']),
            6.0,
        )
        self.assertTrue(all(
            row['proposed_target_hours'] == row['current_target_hours']
            and row['proposed_minimum_hours'] == int(row['proposed_minimum_hours'])
            and row['proposed_maximum_hours'] == row['current_maximum_hours']
            for row in preview['proposals']
        ))

    def test_aggregate_maximum_infeasible(self):
        self._set_ranges(0, 4)

        report = self._run()

        aggregate = report['aggregate_feasibility']
        self.assertEqual(aggregate['sum_effective_maximum_hours'], 8.0)
        self.assertEqual(aggregate['status'], 'maximum_infeasible')
        preview = aggregate['fte_adjustment_preview']
        self.assertEqual(preview['direction'], 'increase_maximum')
        self.assertEqual(preview['required_adjustment_hours'], 10.0)
        self.assertEqual(preview['total_applicable_bound_hours'], 8.0)
        self.assertEqual(preview['recommended_target_change_percent'], 125.0)
        self.assertEqual(preview['adjustment_hours_per_fte'], 7)
        # Raising both four-hour maxima to nine hours still permits zero
        # complete ten-hour shifts. One bound must cross ten hours instead.
        self.assertEqual(
            sorted(row['adjustment_hours'] for row in preview['proposals']),
            [0.0, 6.0],
        )
        self.assertGreaterEqual(
            sum(row['proposed_maximum_hours'] for row in preview['proposals']),
            aggregate['total_available_scheduled_hours'],
        )
        self.assertAlmostEqual(
            sum(row['proposed_bound_hours'] for row in preview['proposals']),
            14.0,
        )
        self.assertTrue(all(
            row['proposed_target_hours'] == row['current_target_hours']
            and row['proposed_minimum_hours'] == row['current_minimum_hours']
            for row in preview['proposals']
        ))

    def test_manual_only_capacity_counts_only_exact_fixed_coverage(self):
        self.instance.required_staffing = 2
        self.instance.save(update_fields=['required_staffing'])
        optimizer_contract, manual_contract = self.contracts
        optimizer_contract.workload_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                'min_value': '0', 'max_value': '4',
            }],
        }
        optimizer_contract.save(update_fields=['workload_settings'])
        manual_contract.manual_assignment_only = True
        manual_contract.workload_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                'min_value': '0', 'max_value': '100',
            }],
        }
        manual_contract.save(update_fields=[
            'manual_assignment_only', 'workload_settings', 'updated_at',
        ])
        fixed_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance,
            physician=self.physicians[1],
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )

        aggregate = self._run()['aggregate_feasibility']

        self.assertEqual(aggregate['total_generated_required_hours'], 20)
        self.assertEqual(aggregate['manual_only_fixed_hours'], 10)
        self.assertEqual(aggregate['total_available_scheduled_hours'], 10)
        self.assertEqual(aggregate['sum_effective_maximum_hours'], 4)
        self.assertEqual(aggregate['sum_achievable_maximum_hours'], 0)
        self.assertEqual(aggregate['status'], 'maximum_infeasible')

        fixed_assignment.assignment_source = (
            ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
        )
        fixed_assignment.is_locked = False
        fixed_assignment.save(update_fields=['assignment_source', 'is_locked'])
        nonfixed_aggregate = self._run()['aggregate_feasibility']
        self.assertEqual(nonfixed_aggregate['manual_only_fixed_hours'], 0)
        self.assertEqual(nonfixed_aggregate['total_available_scheduled_hours'], 20)

    def test_manual_only_shift_on_request_counts_as_fixed_coverage(self):
        self.instance.required_staffing = 2
        self.instance.save(update_fields=['required_staffing'])
        optimizer_contract, manual_contract = self.contracts
        optimizer_contract.workload_settings = {
            'period_rules': [{
                'period_type': 'SCHEDULE_BLOCK', 'units': 'HOURS',
                'min_value': '0', 'max_value': '10',
            }],
        }
        optimizer_contract.save(update_fields=['workload_settings'])
        manual_contract.manual_assignment_only = True
        manual_contract.save(update_fields=[
            'manual_assignment_only', 'updated_at',
        ])
        request = ScheduleRequest.objects.create(
            schedule_block=self.block,
            physician=self.physicians[1],
            date=self.instance.date,
            request_scope=ScheduleRequest.RequestScope.USER,
            request_type=ScheduleRequest.RequestType.SHIFT_ON,
            weight=ScheduleRequest.Weight.MEDIUM,
        )
        request.shift_templates.add(self.instance.shift_template)

        aggregate = self._run()['aggregate_feasibility']

        self.assertEqual(aggregate['total_generated_required_hours'], 20)
        self.assertEqual(aggregate['manual_only_fixed_hours'], 10)
        self.assertEqual(aggregate['manual_only_fixed_shift_slots'], 1)
        self.assertEqual(aggregate['total_available_scheduled_hours'], 10)
        self.assertEqual(aggregate['status'], 'aggregate_feasible')

        ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance,
            physician=self.physicians[1],
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )
        deduped = self._run()['aggregate_feasibility']
        self.assertEqual(deduped['manual_only_fixed_hours'], 10)
        self.assertEqual(deduped['manual_only_fixed_shift_slots'], 1)

    def test_aggregate_whole_shift_capacity_is_not_false_feasible(self):
        self._set_ranges(4, 6)

        report = self._run()

        aggregate = report['aggregate_feasibility']
        self.assertEqual(aggregate['status'], 'minimum_infeasible')
        self.assertEqual(aggregate['sum_achievable_minimum_hours'], 20.0)
        self.assertEqual(aggregate['available_minus_total_minimum'], -10.0)
        self.assertEqual(aggregate['total_maximum_minus_available'], -10.0)
        self.assertEqual(
            aggregate['fte_adjustment_preview']['recommended_target_change_percent'],
            125.0,
        )
        self.assertEqual(report['reduced_contract_focus'][0]['physician'], 'Workload Turner')

    def test_optimizer_run_assigned_hours_and_score_contributions_are_included(self):
        self._set_ranges(4, 6)
        optimizer_run = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='BENCHMARK',
            final_score=400,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance,
            physician=self.physicians[0],
            optimizer_run=optimizer_run,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
        )

        report = self._run(optimizer_run)

        summary = report['schedule_block']
        self.assertEqual(summary['total_generated_required_hours'], 10.0)
        self.assertEqual(summary['total_run_assigned_hours'], 10.0)
        self.assertEqual(summary['total_visible_assigned_hours'], 10.0)
        self.assertEqual(summary['total_unfilled_hours'], 0.0)
        self.assertEqual(summary['assignment_count'], 1)
        self.assertEqual(summary['duplicate_shift_assignment_count'], 0)
        rows = {row['physician']: row for row in report['physicians']}
        self.assertEqual(rows['Workload Turner']['assigned_hours'], 10.0)
        self.assertEqual(rows['Workload Turner']['surplus_hours'], 4.0)
        self.assertEqual(rows['Workload Turner']['workload_score_contribution'], 400.0)
        self.assertEqual(rows['Workload Full']['assigned_hours'], 0.0)
        self.assertEqual(rows['Workload Full']['deficit_hours'], 4.0)
        self.assertEqual(rows['Workload Full']['workload_score_contribution'], 400.0)

    def test_ordinary_run_reports_legacy_manual_layer_and_duplicate_pair(self):
        self._set_ranges(0, 20)
        optimizer_run = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='OPTIMIZER',
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance,
            physician=self.physicians[0],
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance,
            physician=self.physicians[0],
            optimizer_run=optimizer_run,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
        )

        report = self._run(optimizer_run)

        accounting = report['assignment_accounting']
        self.assertEqual(accounting['total_run_assigned_hours'], 10.0)
        self.assertEqual(accounting['total_visible_assigned_hours'], 20.0)
        self.assertEqual(accounting['total_unfilled_hours'], 0.0)
        self.assertEqual(accounting['assignment_count'], 2)
        self.assertEqual(accounting['duplicate_shift_assignment_count'], 1)
        self.assertEqual(accounting['assignments_above_required_staffing_count'], 1)
        self.assertEqual(accounting['assignments_above_required_staffing_hours'], 10.0)
        self.assertEqual(accounting['legacy_unscoped_manual_assignment_count'], 1)
        self.assertEqual(accounting['visible_assignments_outside_selected_run_count'], 1)
        self.assertEqual(accounting['selected_run_duplicate_assignment_count'], 0)
        duplicate = accounting['duplicate_assignment_list'][0]
        self.assertEqual(duplicate['shift_instance_id'], self.instance.id)
        self.assertEqual(duplicate['physician_id'], self.physicians[0].id)
        self.assertEqual(
            {row['optimizer_run_id'] for row in duplicate['assignments']},
            {None, optimizer_run.id},
        )
        rows = {row['physician']: row for row in report['physicians']}
        self.assertEqual(rows['Workload Turner']['assigned_hours'], 10.0)

    def test_required_staffing_allows_different_physicians_without_duplicates(self):
        self._set_ranges(0, 20)
        self.instance.required_staffing = 2
        self.instance.save(update_fields=['required_staffing', 'updated_at'])
        optimizer_run = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='BENCHMARK',
        )
        for physician in self.physicians:
            ScheduleShiftAssignment.objects.create(
                shift_instance=self.instance,
                physician=physician,
                optimizer_run=optimizer_run,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            )

        report = self._run(optimizer_run)

        accounting = report['assignment_accounting']
        self.assertEqual(accounting['assignment_count'], 2)
        self.assertEqual(accounting['duplicate_shift_assignment_count'], 0)
        self.assertEqual(accounting['assignments_above_required_staffing_count'], 0)
        valid = accounting['extra_assignment_categories']['valid_multi_staff_shift_assignments']
        self.assertEqual(valid[0]['required_staffing'], 2)
        self.assertEqual(valid[0]['visible_assignment_count'], 2)

    def test_optimizer_normalizes_duplicate_and_over_capacity_source_snapshot(self):
        self._set_ranges(0, 20)
        source = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='OPTIMIZER',
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance,
            physician=self.physicians[0],
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
        )
        for physician in self.physicians:
            ScheduleShiftAssignment.objects.create(
                shift_instance=self.instance,
                physician=physician,
                optimizer_run=source,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            )

        summary = optimize_schedule_version(
            self.version,
            seed=17,
            start_mode=OptimizerRun.StartMode.CURRENT_SCHEDULE,
            source_run=source,
        )

        created = OptimizerRun.objects.get(id=summary['optimizer_run_id'])
        pairs = list(
            ScheduleShiftAssignment.objects.filter(optimizer_run=created)
            .values_list('shift_instance_id', 'physician_id')
        )
        self.assertEqual(len(pairs), 1)
        self.assertEqual(len(pairs), len(set(pairs)))
        self.assertLessEqual(len(pairs), self.instance.required_staffing)
        self.assertEqual(
            created.optimizer_debug['source_assignment_normalization']['duplicate_rows_discarded'],
            1,
        )
        self.assertEqual(
            created.optimizer_debug['source_assignment_normalization']['excess_rows_discarded'],
            1,
        )

    def test_under_minimum_physician_lists_individual_transfer_candidate(self):
        self._set_ranges(4, 20)
        optimizer_run = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='BENCHMARK',
        )
        assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance,
            physician=self.physicians[1],
            optimizer_run=optimizer_run,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
        )

        report = self._run(optimizer_run)

        turner = next(
            row for row in report['under_minimum_physicians']
            if row['physician'] == 'Workload Turner'
        )
        diagnostic = turner['under_minimum_diagnostic']
        self.assertEqual(turner['assigned_hours'], 0.0)
        self.assertEqual(turner['deficit_hours'], 4.0)
        self.assertEqual(diagnostic['assessment'], 'allocation-related')
        self.assertEqual(diagnostic['legal_candidate_count'], 1)
        candidate = diagnostic['legal_candidate_shifts'][0]
        self.assertEqual(candidate['action'], 'replace_unlocked_assignment')
        self.assertEqual(candidate['replace_assignment_id'], assignment.id)
        self.assertLessEqual(len(diagnostic['legal_candidate_shifts']), 20)
        self.assertEqual(
            set(diagnostic['rejected_candidate_counts_by_reason']),
            {
                'overlap', 'rest', 'request_conflict', 'night_maximum',
                'facility_ineligible', 'would_exceed_max_workload',
                'locked_assignment', 'already_assigned',
            },
        )

    def test_under_minimum_physician_reports_locked_constraint(self):
        self._set_ranges(4, 20)
        optimizer_run = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            run_kind='BENCHMARK',
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance,
            physician=self.physicians[1],
            optimizer_run=optimizer_run,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            is_locked=True,
        )

        report = self._run(optimizer_run)

        turner = next(
            row for row in report['under_minimum_physicians']
            if row['physician'] == 'Workload Turner'
        )
        diagnostic = turner['under_minimum_diagnostic']
        self.assertEqual(diagnostic['assessment'], 'constraint-blocked')
        self.assertEqual(diagnostic['legal_candidate_count'], 0)
        self.assertEqual(
            diagnostic['rejected_candidate_counts_by_reason']['locked_assignment'], 1
        )
