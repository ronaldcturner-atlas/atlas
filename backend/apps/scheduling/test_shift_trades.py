from datetime import date, datetime, time, timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Physician
from apps.domains.models import Domain, DomainMembership, Organization, OrganizationMembership, Region, RoleTemplate
from apps.domains.permissions import CLINICAL_DEFAULTS, SCHEDULER_DEFAULTS
from apps.facilities.models import Facility
from .models import (
    Contract, ContractUserAssignment, OptimizerRun, ScheduleBlock,
    ScheduleCommentSeries, ScheduleCommentSeriesException, ScheduleDateComment,
    ScheduleShiftAssignment, ScheduleShiftInstance, ScheduleVersion,
    Shift, ShiftPosting, ShiftStatsGroup, ShiftTemplate, ShiftTrade, ShiftTradePolicy,
)


class ShiftTradeApiTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner_user = User.objects.create_user('owner', password='x')
        self.requester_user = User.objects.create_user('requester', password='x')
        self.scheduler_user = User.objects.create_user('scheduler', password='x')
        scheduler_group, _ = Group.objects.get_or_create(name='Scheduler')
        self.scheduler_user.groups.add(scheduler_group)
        self.owner = Physician.objects.create(user=self.owner_user, display_name='Owner')
        self.requester = Physician.objects.create(user=self.requester_user, display_name='Requester')
        self.facility = Facility.objects.create(name='Hospital', short_name='H')
        self.domain = Domain.objects.create(name='Physician', active=True)
        OrganizationMembership.objects.create(
            organization=self.domain.region.organization,
            user=self.scheduler_user,
        )
        scheduler_role = RoleTemplate.objects.create(
            region=self.domain.region,
            name='Test Scheduler',
            system_key='scheduler',
            permissions=sorted(SCHEDULER_DEFAULTS),
        )
        clinical_role = RoleTemplate.objects.create(
            region=self.domain.region,
            name='Test Staff Physician',
            system_key='staff_physician',
            permissions=sorted(CLINICAL_DEFAULTS),
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=self.scheduler_user,
            role=DomainMembership.Role.SCHEDULER,
            role_template=scheduler_role,
            clinically_active=False,
        )
        for clinical_user in (self.owner_user, self.requester_user):
            OrganizationMembership.objects.create(
                organization=self.domain.region.organization,
                user=clinical_user,
            )
            DomainMembership.objects.create(
                domain=self.domain,
                user=clinical_user,
                role=DomainMembership.Role.STAFF_PHYSICIAN,
                role_template=clinical_role,
                clinically_active=True,
            )
        contract = Contract.objects.create(name='Test', domain=self.domain, active=True)
        contract.facilities.add(self.facility)
        ContractUserAssignment.objects.create(contract=contract, physician=self.owner)
        ContractUserAssignment.objects.create(contract=contract, physician=self.requester)
        self.block = ScheduleBlock.objects.create(
            domain=self.domain,
            start_date=date(2036, 9, 1), end_date=date(2036, 9, 30),
            request_open_datetime=timezone.now(), request_close_datetime=timezone.now(),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE, published_at=timezone.now(),
        )
        self.version = ScheduleVersion.objects.create(schedule_block=self.block, domain=self.domain, version_number=1, name='Published')
        self.template = ShiftTemplate.objects.create(
            domain=self.domain, facility=self.facility, name='Day', start_time=time(7), end_time=time(16),
            active_days_of_week=['Tuesday'], weekend_days=[], default_staffing_count=1,
        )
        self.run = OptimizerRun.objects.create(schedule_version=self.version, run_number=1, status=OptimizerRun.Status.COMPLETED, is_active=True)
        self.version.published_optimizer_run = self.run
        self.version.save(update_fields=['published_optimizer_run'])
        instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block, date=date(2036, 9, 1),
            shift_template=self.template, facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 1, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 1, 16)), status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        self.assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=instance, physician=self.owner,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER, optimizer_run=self.run,
        )
        self.client = APIClient()

    def _foreign_published_assignment(self):
        region = Region.objects.create(
            organization=self.domain.region.organization,
            name='Other Region',
        )
        domain = Domain.objects.create(region=region, name='Other Domain')
        facility = Facility.objects.create(
            region=region,
            name='Other Hospital',
            short_name='OH',
        )
        template = ShiftTemplate.objects.create(
            domain=domain,
            facility=facility,
            name='Other Day',
            start_time=time(7),
            end_time=time(16),
            active_days_of_week=['Tuesday'],
            weekend_days=[],
            default_staffing_count=1,
        )
        block = ScheduleBlock.objects.create(
            domain=domain,
            start_date=date(2036, 10, 1),
            end_date=date(2036, 10, 31),
            request_open_datetime=timezone.now(),
            request_close_datetime=timezone.now(),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )
        version = ScheduleVersion.objects.create(
            schedule_block=block,
            domain=domain,
            version_number=1,
            name='Foreign Published',
        )
        run = OptimizerRun.objects.create(
            schedule_version=version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )
        version.published_optimizer_run = run
        version.save(update_fields=['published_optimizer_run'])
        instance = ScheduleShiftInstance.objects.create(
            schedule_version=version,
            schedule_block=block,
            date=date(2036, 10, 6),
            shift_template=template,
            facility=facility,
            start_datetime=timezone.make_aware(datetime(2036, 10, 6, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 10, 6, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=instance,
            physician=self.owner,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=run,
        )
        return domain, instance, assignment

    def test_owner_can_post_and_split_shift(self):
        self.client.force_authenticate(self.owner_user)
        posted = self.client.post(f'/api/schedule-assignments/{self.assignment.id}/posting/', {'mode': 'PICKUP'}, format='json')
        self.assertEqual(posted.status_code, 200)
        self.assertEqual(posted.json()['posting_mode'], 'PICKUP')
        split = self.client.post(f'/api/schedule-assignments/{self.assignment.id}/split/', {**({'split_time': '12:00'}), 'notify': False}, format='json')
        self.assertEqual(split.status_code, 200)
        self.assertEqual(ScheduleShiftInstance.objects.filter(schedule_version=self.version).count(), 2)
        self.assertEqual(ScheduleShiftAssignment.objects.filter(physician=self.owner).count(), 2)
        self.assertFalse(ShiftPosting.objects.get(assignment=self.assignment).active)
        unsplit = self.client.post(f'/api/schedule-assignments/{self.assignment.id}/unsplit/', {**({}), 'notify': False}, format='json')
        self.assertEqual(unsplit.status_code, 200)
        self.assertEqual(ScheduleShiftInstance.objects.filter(schedule_version=self.version).count(), 1)
        self.assignment.shift_instance.refresh_from_db()
        self.assertIsNone(self.assignment.shift_instance.segment_start_time)
        self.assertIsNone(self.assignment.shift_instance.segment_end_time)

    def test_posting_comment_is_retained_and_visible_with_active_posting(self):
        self.client.force_authenticate(self.owner_user)
        posted = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/posting/',
            {'mode': 'PICKUP', 'comment': '  Please call me before pickup.  '},
            format='json',
        )
        self.assertEqual(posted.status_code, 200)
        self.assertEqual(posted.json()['posting_comment'], 'Please call me before pickup.')
        posting = ShiftPosting.objects.get(assignment=self.assignment)
        self.assertEqual(posting.comment, 'Please call me before pickup.')

        self.client.force_authenticate(self.requester_user)
        published = self.client.get('/api/published-schedule/')
        self.assertEqual(published.status_code, 200)
        row = next(item for item in published.json() if item['id'] == self.assignment.id)
        self.assertEqual(row['posting_mode'], 'PICKUP')
        self.assertEqual(row['posting_comment'], 'Please call me before pickup.')

    def test_posting_comment_rejects_more_than_1000_characters(self):
        self.client.force_authenticate(self.owner_user)

        response = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/posting/',
            {'mode': 'PICKUP', 'comment': 'x' * 1001},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('1000 characters', response.json()['detail'])
        self.assertFalse(
            ShiftPosting.objects.filter(
                assignment=self.assignment,
                active=True,
            ).exists()
        )

    def test_shift_cannot_be_posted_at_or_after_its_start_time(self):
        now = timezone.now()
        self.assignment.shift_instance.start_datetime = now
        self.assignment.shift_instance.save(update_fields=['start_datetime'])
        self.client.force_authenticate(self.owner_user)

        response = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/posting/',
            {'mode': 'PICKUP'},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('start time', response.json()['detail'])
        self.assertFalse(ShiftPosting.objects.filter(assignment=self.assignment, active=True).exists())

    def test_pending_trade_and_posting_expire_when_either_shift_starts(self):
        now = timezone.now()
        self.assignment.shift_instance.start_datetime = now - timedelta(seconds=1)
        self.assignment.shift_instance.save(update_fields=['start_datetime'])
        posting = ShiftPosting.objects.create(
            assignment=self.assignment,
            posted_by=self.owner_user,
            mode=ShiftPosting.Mode.PICKUP,
        )
        trade = ShiftTrade.objects.create(
            domain=self.domain,
            offered_assignment=self.assignment,
            offered_assignment_snapshot={},
            requester=self.requester,
            recipient=self.owner,
            trade_type=ShiftTrade.TradeType.PICKUP,
            status=ShiftTrade.Status.PENDING_RECIPIENT,
        )
        self.client.force_authenticate(self.requester_user)

        response = self.client.get('/api/shift-trades/')

        self.assertEqual(response.status_code, 200)
        trade.refresh_from_db()
        posting.refresh_from_db()
        self.assertEqual(trade.status, ShiftTrade.Status.EXPIRED)
        self.assertFalse(posting.active)
        self.assertEqual(response.json()[0]['status_display'], 'Expired')

    def test_legacy_shift_api_does_not_bypass_organization_access(self):
        legacy_shift = Shift.objects.create(
            facility=self.facility,
            physician=self.owner,
            date=date(2036, 9, 8),
            start_time=time(7),
            end_time=time(16),
        )
        self.client.force_authenticate(self.scheduler_user)
        self.assertEqual(
            self.client.get(f'/api/shifts/{legacy_shift.id}/').status_code,
            403,
        )
        self.assertNotIn(
            legacy_shift.id,
            [row['id'] for row in self.client.get('/api/shifts/').json()],
        )
        self.client.force_authenticate(self.owner_user)
        self.assertEqual(
            self.client.get(f'/api/shifts/{legacy_shift.id}/').status_code,
            200,
        )
        self.assertEqual(
            self.client.patch(
                f'/api/shifts/{legacy_shift.id}/',
                {'notes': 'Unauthorized edit'},
                format='json',
            ).status_code,
            403,
        )

        OrganizationMembership.objects.filter(
            organization=self.domain.region.organization,
            user=self.scheduler_user,
        ).update(is_org_admin=True)
        self.client.force_authenticate(self.scheduler_user)
        updated = self.client.patch(
            f'/api/shifts/{legacy_shift.id}/',
            {'notes': 'Authorized correction'},
            format='json',
        )
        self.assertEqual(updated.status_code, 200)

    def test_domain_scheduler_cannot_mutate_another_domains_published_schedule(self):
        domain, instance, assignment = self._foreign_published_assignment()
        trade = ShiftTrade.objects.create(
            domain=domain,
            offered_assignment=assignment,
            requester=self.requester,
            recipient=self.owner,
            trade_type=ShiftTrade.TradeType.PICKUP,
            status=ShiftTrade.Status.PENDING_SCHEDULER,
        )
        self.client.force_authenticate(self.scheduler_user)

        responses = [
            self.client.post(
                f'/api/schedule-assignments/{assignment.id}/posting/',
                {'mode': 'PICKUP'},
                format='json',
            ),
            self.client.post(
                f'/api/schedule-assignments/{assignment.id}/split/',
                {**({'split_time': '12:00'}), 'notify': False},
                format='json',
            ),
            self.client.post(
                f'/api/schedule-assignments/{assignment.id}/reassign/',
                {**({'physician_id': self.requester.id}), 'notify': False},
                format='json',
            ),
            self.client.post(
                f'/api/schedule-assignments/{assignment.id}/open/',
                {**({}), 'notify': False},
                format='json',
            ),
            self.client.patch(
                f'/api/shift-instances/{instance.id}/times/',
                {**({'start_time': '08:00', 'end_time': '17:00'}), 'notify': False},
                format='json',
            ),
            self.client.get(
                f'/api/schedule-assignments/{assignment.id}/trade-options/',
            ),
            self.client.post(
                f'/api/schedule-assignments/{assignment.id}/swap/',
                {**({'target_assignment_id': self.assignment.id}), 'notify': False},
                format='json',
            ),
            self.client.post(
                f'/api/shift-trades/{trade.id}/approve/',
                {},
                format='json',
            ),
        ]

        self.assertTrue(all(response.status_code == 403 for response in responses))
        self.assertNotIn(
            trade.id,
            [row['id'] for row in self.client.get('/api/shift-trades/').json()],
        )

    def test_only_the_published_run_can_be_mutated_by_assignment_id(self):
        other_run = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=2,
            status=OptimizerRun.Status.COMPLETED,
            is_active=False,
        )
        other_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=self.assignment.shift_instance,
            physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=other_run,
        )
        self.client.force_authenticate(self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-assignments/{other_assignment.id}/posting/',
            {'mode': 'PICKUP'},
            format='json',
        )

        self.assertEqual(response.status_code, 404)
        self.assertFalse(ShiftPosting.objects.filter(assignment=other_assignment).exists())

    def test_published_assignment_admin_actions_require_clinically_active_target(self):
        user_model = get_user_model()
        outsider_user = user_model.objects.create_user('outsider', password='x')
        outsider = Physician.objects.create(
            user=outsider_user,
            display_name='Outsider',
        )
        self.client.force_authenticate(self.scheduler_user)

        reassigned = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/reassign/',
            {**({'physician_id': outsider.id}), 'notify': False},
            format='json',
        )
        self.assertEqual(reassigned.status_code, 400)
        self.assertIn('not clinically active', reassigned.json()['detail'])

        opened = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/open/',
            {**({}), 'notify': False},
            format='json',
        )
        self.assertEqual(opened.status_code, 200)
        filled = self.client.post(
            f'/api/shift-instances/{self.assignment.shift_instance_id}/assign/',
            {**({'physician_id': outsider.id}), 'notify': False},
            format='json',
        )
        self.assertEqual(filled.status_code, 400)
        self.assertIn('not clinically active', filled.json()['detail'])

    def test_owner_can_unsplit_after_cancelled_trade_history(self):
        self.client.force_authenticate(self.owner_user)
        split = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/split/',
            {**({'split_time': '12:00'}), 'notify': False},
            format='json',
        )
        self.assertEqual(split.status_code, 200)
        derived_assignment = ScheduleShiftAssignment.objects.exclude(
            id=self.assignment.id,
        ).get(physician=self.owner)
        historical_trade = ShiftTrade.objects.create(
            offered_assignment=derived_assignment,
            requested_assignment=self.assignment,
            requester=self.owner,
            recipient=self.owner,
            trade_type=ShiftTrade.TradeType.TRADE,
            status=ShiftTrade.Status.CANCELLED,
        )

        unsplit = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/unsplit/',
            {**({}), 'notify': False},
            format='json',
        )

        self.assertEqual(unsplit.status_code, 200)
        self.assertEqual(
            ScheduleShiftInstance.objects.filter(schedule_version=self.version).count(),
            1,
        )
        historical_trade.refresh_from_db()
        self.assertEqual(historical_trade.offered_assignment_id, self.assignment.id)
        self.assertEqual(historical_trade.requested_assignment_id, self.assignment.id)
        self.assertEqual(historical_trade.status, ShiftTrade.Status.CANCELLED)

    def test_mixed_split_owners_require_scheduler_selection_and_override(self):
        self.client.force_authenticate(self.owner_user)
        split = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/split/',
            {**({'split_time': '12:00'}), 'notify': False},
            format='json',
        )
        self.assertEqual(split.status_code, 200)
        derived_assignment = ScheduleShiftAssignment.objects.exclude(
            id=self.assignment.id,
        ).get(physician=self.owner)
        derived_assignment.physician = self.requester
        derived_assignment.save(update_fields=['physician'])

        denied = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/unsplit/',
            {**({}), 'notify': False},
            format='json',
        )
        self.assertEqual(denied.status_code, 403)
        self.assertIn('Contact an administrator or scheduler', denied.json()['detail'])

        self.client.force_authenticate(self.scheduler_user)
        selection_required = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/unsplit/',
            {**({}), 'notify': False},
            format='json',
        )
        self.assertEqual(selection_required.status_code, 409)
        self.assertTrue(selection_required.json()['requires_physician_selection'])
        warning = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/unsplit/',
            {**({'physician_id': self.requester.id}), 'notify': False},
            format='json',
        )
        self.assertEqual(warning.status_code, 409)
        self.assertTrue(warning.json()['requires_confirmation'])
        completed = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/unsplit/',
            {**({'physician_id': self.requester.id, 'force': True}), 'notify': False},
            format='json',
        )
        self.assertEqual(completed.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.physician, self.requester)
        self.assertEqual(
            ScheduleShiftInstance.objects.filter(schedule_version=self.version).count(),
            1,
        )

    def test_scheduler_can_confirm_overlapping_reassignment(self):
        overlap_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version,
            schedule_block=self.block,
            date=date(2036, 9, 1),
            shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 1, 8)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 1, 12)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=overlap_instance,
            physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=self.run,
        )
        self.client.force_authenticate(self.scheduler_user)

        warning = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/reassign/',
            {**({'physician_id': self.requester.id}), 'notify': False},
            format='json',
        )
        self.assertEqual(warning.status_code, 409)
        self.assertTrue(warning.json()['requires_confirmation'])
        completed = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/reassign/',
            {**({'physician_id': self.requester.id, 'force': True}), 'notify': False},
            format='json',
        )
        self.assertEqual(completed.status_code, 200)
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.physician, self.requester)

    def test_scheduler_can_open_shift_without_losing_trade_history(self):
        historical_trade = ShiftTrade.objects.create(
            offered_assignment=self.assignment,
            requester=self.requester,
            recipient=self.owner,
            trade_type=ShiftTrade.TradeType.PICKUP,
            status=ShiftTrade.Status.CANCELLED,
        )
        ShiftPosting.objects.create(
            assignment=self.assignment,
            posted_by=self.owner_user,
            mode=ShiftPosting.Mode.PICKUP,
        )
        self.client.force_authenticate(self.scheduler_user)

        opened = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/open/',
            {**({}), 'notify': False},
            format='json',
        )

        self.assertEqual(opened.status_code, 200)
        self.assertFalse(ScheduleShiftAssignment.objects.filter(
            id=self.assignment.id,
        ).exists())
        historical_trade.refresh_from_db()
        self.assertIsNone(historical_trade.offered_assignment_id)
        self.assertEqual(
            historical_trade.offered_assignment_snapshot['physician_name'],
            'Owner',
        )
        schedule = self.client.get('/api/published-schedule/').json()
        open_row = next(
            row for row in schedule
            if row['shift_instance_id'] == self.assignment.shift_instance_id
        )
        self.assertEqual(open_row['status'], 'open')
        trades = self.client.get('/api/shift-trades/').json()
        payload = next(row for row in trades if row['id'] == historical_trade.id)
        self.assertEqual(payload['offered_assignment']['physician_name'], 'Owner')

    def test_scheduler_can_fill_open_shift_with_overlap_override(self):
        overlap_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version,
            schedule_block=self.block,
            date=date(2036, 9, 1),
            shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 1, 8)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 1, 12)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=overlap_instance,
            physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=self.run,
        )
        instance_id = self.assignment.shift_instance_id
        self.client.force_authenticate(self.scheduler_user)
        opened = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/open/',
            {**({}), 'notify': False},
            format='json',
        )
        self.assertEqual(opened.status_code, 200)

        warning = self.client.post(
            f'/api/shift-instances/{instance_id}/assign/',
            {**({'physician_id': self.requester.id}), 'notify': False},
            format='json',
        )
        self.assertEqual(warning.status_code, 409)
        self.assertTrue(warning.json()['requires_confirmation'])
        assigned = self.client.post(
            f'/api/shift-instances/{instance_id}/assign/',
            {**({'physician_id': self.requester.id, 'force': True}), 'notify': False},
            format='json',
        )
        self.assertEqual(assigned.status_code, 200)
        replacement = ScheduleShiftAssignment.objects.get(
            shift_instance_id=instance_id,
            optimizer_run=self.run,
        )
        self.assertEqual(replacement.physician, self.requester)
        self.assertTrue(replacement.is_locked)
        replacement.shift_instance.refresh_from_db()
        self.assertFalse(replacement.shift_instance.is_locked_open)

    def test_eligible_clinician_can_confirm_pickup_of_open_shift(self):
        instance_id = self.assignment.shift_instance_id
        ShiftTradePolicy.objects.update_or_create(pk=1, defaults={'require_scheduler_approval': False})
        self.client.force_authenticate(self.scheduler_user)
        opened = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/open/',
            {**({}), 'notify': False},
            format='json',
        )
        self.assertEqual(opened.status_code, 200)

        self.client.force_authenticate(self.requester_user)
        schedule = self.client.get('/api/published-schedule/')
        open_row = next(
            row for row in schedule.json()
            if row['shift_instance_id'] == instance_id
        )
        self.assertTrue(open_row['can_pick_up'])
        picked_up = self.client.post(
            f'/api/shift-instances/{instance_id}/pickup/',
            {},
            format='json',
        )
        self.assertEqual(picked_up.status_code, 200)
        replacement = ScheduleShiftAssignment.objects.get(
            shift_instance_id=instance_id,
            optimizer_run=self.run,
        )
        self.assertEqual(replacement.physician, self.requester)
        self.assertEqual(replacement.created_by, self.requester_user)
        self.assertTrue(replacement.is_locked)
        replacement.shift_instance.refresh_from_db()
        self.assertFalse(replacement.shift_instance.is_locked_open)

    def test_open_shift_pickup_requires_contract_facility_eligibility(self):
        excluded_facility = Facility.objects.create(
            name='Excluded Open Hospital', short_name='EOH',
        )
        excluded_template = ShiftTemplate.objects.create(
            domain=self.domain, facility=excluded_facility, name='Excluded Open',
            start_time=time(7), end_time=time(16),
            active_days_of_week=['Wednesday'], weekend_days=[],
            default_staffing_count=1,
        )
        open_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block,
            date=date(2036, 9, 2), shift_template=excluded_template,
            facility=excluded_facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.OPEN,
            is_locked_open=True,
        )

        self.client.force_authenticate(self.requester_user)
        schedule = self.client.get('/api/published-schedule/')
        row = next(
            item for item in schedule.json()
            if item['shift_instance_id'] == open_instance.id
        )
        self.assertFalse(row['can_pick_up'])
        self.assertIn('Contract does not include', row['pickup_ineligibility_reason'])
        denied = self.client.post(
            f'/api/shift-instances/{open_instance.id}/pickup/',
            {},
            format='json',
        )
        self.assertEqual(denied.status_code, 400)
        self.assertIn('Contract does not include', denied.json()['detail'])

    def test_scheduler_can_directly_swap_users_with_conflict_override(self):
        target_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version,
            schedule_block=self.block,
            date=date(2036, 9, 2),
            shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        target = ScheduleShiftAssignment.objects.create(
            shift_instance=target_instance,
            physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=self.run,
        )
        owner_overlap_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version,
            schedule_block=self.block,
            date=date(2036, 9, 2),
            shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 8)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 12)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=owner_overlap_instance,
            physician=self.owner,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=self.run,
        )
        self.client.force_authenticate(self.scheduler_user)

        warning = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/swap/',
            {**({'target_assignment_id': target.id}), 'notify': False},
            format='json',
        )
        self.assertEqual(warning.status_code, 409)
        completed = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/swap/',
            {**({'target_assignment_id': target.id, 'force': True}), 'notify': False},
            format='json',
        )
        self.assertEqual(completed.status_code, 200)
        self.assignment.refresh_from_db()
        target.refresh_from_db()
        self.assertEqual(self.assignment.physician, self.requester)
        self.assertEqual(target.physician, self.owner)
        self.assertTrue(ShiftTrade.objects.filter(
            offered_assignment=target,
            requested_assignment=self.assignment,
            status=ShiftTrade.Status.APPROVED,
            reviewed_by=self.scheduler_user,
        ).exists())

    def test_scheduler_cannot_directly_swap_after_either_shift_starts(self):
        target_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version,
            schedule_block=self.block,
            date=date(2036, 9, 2),
            shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        target = ScheduleShiftAssignment.objects.create(
            shift_instance=target_instance,
            physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=self.run,
        )
        self.assignment.shift_instance.start_datetime = timezone.now()
        self.assignment.shift_instance.save(update_fields=['start_datetime'])
        self.client.force_authenticate(self.scheduler_user)

        response = self.client.post(
            f'/api/schedule-assignments/{self.assignment.id}/swap/',
            {**({'target_assignment_id': target.id}), 'notify': False},
            format='json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('once either shift has started', response.json()['detail'])

    def test_posted_pickup_completes_without_owner_acceptance(self):
        ShiftPosting.objects.create(assignment=self.assignment, posted_by=self.owner_user, mode=ShiftPosting.Mode.PICKUP)
        ShiftTradePolicy.objects.create(pk=1, require_scheduler_approval=False)
        self.client.force_authenticate(self.requester_user)
        created = self.client.post('/api/shift-trades/', {'target_assignment_id': self.assignment.id}, format='json')
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.json()['status'], 'APPROVED')
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.physician, self.requester)

    def test_trade_auto_approval_swaps_both_published_assignments(self):
        target_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version,
            schedule_block=self.block,
            date=date(2036, 9, 2),
            shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        target = ScheduleShiftAssignment.objects.create(
            shift_instance=target_instance,
            physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=self.run,
        )
        ShiftTradePolicy.objects.create(pk=1, require_scheduler_approval=False)
        self.client.force_authenticate(self.owner_user)
        created = self.client.post('/api/shift-trades/', {
            'offered_assignment_id': self.assignment.id,
            'target_assignment_id': target.id,
        }, format='json')
        self.assertEqual(created.status_code, 201)

        self.client.force_authenticate(self.requester_user)
        accepted = self.client.post(
            f"/api/shift-trades/{created.json()['id']}/accept/",
            {},
            format='json',
        )

        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.json()['status'], ShiftTrade.Status.APPROVED)
        self.assignment.refresh_from_db()
        target.refresh_from_db()
        self.assertEqual(self.assignment.physician, self.requester)
        self.assertEqual(target.physician, self.owner)

        published = self.client.get('/api/published-schedule/')
        self.assertEqual(published.status_code, 200)
        self.assertIn('no-store', published['Cache-Control'])
        owners = {row['id']: row['physician'] for row in published.json()}
        self.assertEqual(owners[self.assignment.id], self.requester.id)
        self.assertEqual(owners[target.id], self.owner.id)

    def test_trade_cannot_apply_after_published_run_changes(self):
        ShiftPosting.objects.create(
            assignment=self.assignment,
            posted_by=self.owner_user,
            mode=ShiftPosting.Mode.PICKUP,
        )
        ShiftTradePolicy.objects.create(
            pk=1,
            require_scheduler_approval=True,
        )
        self.client.force_authenticate(self.requester_user)
        created = self.client.post(
            '/api/shift-trades/',
            {'target_assignment_id': self.assignment.id},
            format='json',
        )
        self.assertEqual(created.status_code, 201)
        replacement_run = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=2,
            status=OptimizerRun.Status.COMPLETED,
            is_active=False,
        )
        self.version.published_optimizer_run = replacement_run
        self.version.save(update_fields=['published_optimizer_run'])

        self.client.force_authenticate(self.scheduler_user)
        accepted = self.client.post(
            f"/api/shift-trades/{created.json()['id']}/approve/",
            {},
            format='json',
        )

        self.assertEqual(accepted.status_code, 409)
        self.assertIn('current published schedule', accepted.json()['detail'])
        self.assignment.refresh_from_db()
        self.assertEqual(self.assignment.physician, self.owner)

    def test_published_pickup_is_allowed_at_contract_excluded_facility(self):
        excluded_facility = Facility.objects.create(
            name='Excluded Hospital', short_name='EX',
        )
        excluded_template = ShiftTemplate.objects.create(
            facility=excluded_facility, name='Excluded Day',
            start_time=time(7), end_time=time(16),
            active_days_of_week=['Wednesday'], weekend_days=[],
            default_staffing_count=1,
        )
        excluded_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block,
            date=date(2036, 9, 2), shift_template=excluded_template,
            facility=excluded_facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        excluded_assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=excluded_instance, physician=self.owner,
            assignment_source=(
                ScheduleShiftAssignment.AssignmentSource.MANUAL
            ),
            optimizer_run=self.run,
        )
        ShiftPosting.objects.create(
            assignment=excluded_assignment, posted_by=self.owner_user,
            mode=ShiftPosting.Mode.PICKUP,
        )
        ShiftTradePolicy.objects.create(
            pk=1, require_scheduler_approval=False,
        )

        self.client.force_authenticate(self.requester_user)
        created = self.client.post('/api/shift-trades/', {
            'target_assignment_id': excluded_assignment.id,
        }, format='json')
        self.assertEqual(created.status_code, 201)

        self.assertEqual(created.json()['status'], 'APPROVED')
        excluded_assignment.refresh_from_db()
        self.assertEqual(excluded_assignment.physician, self.requester)

    def test_only_org_admin_can_change_global_approval_policy(self):
        Organization.objects.exclude(
            id=self.domain.region.organization_id,
        ).delete()
        self.client.force_authenticate(self.owner_user)
        denied = self.client.patch('/api/shift-trade-policy/', {'require_scheduler_approval': False}, format='json')
        self.assertEqual(denied.status_code, 403)
        self.client.force_authenticate(self.scheduler_user)
        denied = self.client.patch('/api/shift-trade-policy/', {'require_scheduler_approval': False}, format='json')
        self.assertEqual(denied.status_code, 403)
        OrganizationMembership.objects.filter(
            organization=self.domain.region.organization,
            user=self.scheduler_user,
        ).update(is_org_admin=True)
        updated = self.client.patch('/api/shift-trade-policy/', {'require_scheduler_approval': False}, format='json')
        self.assertEqual(updated.status_code, 200)
        self.assertFalse(updated.json()['require_scheduler_approval'])

        Organization.objects.create(name='Second Active Organization')
        denied_multi_org = self.client.patch(
            '/api/shift-trade-policy/',
            {'require_scheduler_approval': True},
            format='json',
        )
        self.assertEqual(denied_multi_org.status_code, 403)

        system_admin = get_user_model().objects.create_superuser(
            'system-admin',
            password='x',
        )
        self.client.force_authenticate(system_admin)
        allowed_multi_org = self.client.patch(
            '/api/shift-trade-policy/',
            {'require_scheduler_approval': True},
            format='json',
        )
        self.assertEqual(allowed_multi_org.status_code, 200)

    def test_owner_can_propose_direct_trade_from_conflict_free_options(self):
        target_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block, date=date(2036, 9, 2),
            shift_template=self.template, facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)), status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        target = ScheduleShiftAssignment.objects.create(
            shift_instance=target_instance, physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER, optimizer_run=self.run,
        )
        self.client.force_authenticate(self.owner_user)
        options = self.client.get(f'/api/schedule-assignments/{self.assignment.id}/trade-options/')
        self.assertEqual(options.status_code, 200)
        self.assertEqual([option['id'] for option in options.json()], [target.id])
        proposed = self.client.post('/api/shift-trades/', {
            'offered_assignment_id': self.assignment.id,
            'target_assignment_id': target.id,
            'note': 'Would you swap?',
        }, format='json')
        self.assertEqual(proposed.status_code, 201)
        self.assertEqual(proposed.json()['trade_type'], 'TRADE')
        self.assertEqual(proposed.json()['requested_assignment']['id'], self.assignment.id)

    def test_trade_options_keep_only_reciprocal_same_day_shift(self):
        same_day_template = ShiftTemplate.objects.create(
            domain=self.domain, facility=self.facility, name='Alternate Day',
            start_time=time(7), end_time=time(16),
            active_days_of_week=['Tuesday'], weekend_days=[],
            default_staffing_count=1,
        )
        same_day_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block,
            date=date(2036, 9, 1), shift_template=same_day_template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 1, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 1, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        same_day_target = ScheduleShiftAssignment.objects.create(
            shift_instance=same_day_instance, physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=self.run,
        )
        other_day_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block,
            date=date(2036, 9, 2), shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        other_day_target = ScheduleShiftAssignment.objects.create(
            shift_instance=other_day_instance, physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=self.run,
        )

        self.client.force_authenticate(self.owner_user)
        options = self.client.get(
            f'/api/schedule-assignments/{self.assignment.id}/trade-options/'
        )

        self.assertEqual(options.status_code, 200)
        option_ids = [row['id'] for row in options.json()]
        self.assertEqual(option_ids, [same_day_target.id])
        self.assertNotIn(other_day_target.id, option_ids)

        proposed = self.client.post('/api/shift-trades/', {
            'offered_assignment_id': self.assignment.id,
            'target_assignment_id': same_day_target.id,
        }, format='json')
        self.assertEqual(proposed.status_code, 201)

    def test_clinically_active_scheduler_gets_user_safe_trade_options(self):
        scheduler_role = DomainMembership.objects.get(
            domain=self.domain,
            user=self.scheduler_user,
        ).role_template
        membership = DomainMembership.objects.get(
            domain=self.domain,
            user=self.owner_user,
        )
        membership.role = DomainMembership.Role.SCHEDULER
        membership.role_template = scheduler_role
        membership.clinically_active = True
        membership.save(update_fields=[
            'role', 'role_template', 'clinically_active',
        ])
        target_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block,
            date=date(2036, 9, 2), shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        target = ScheduleShiftAssignment.objects.create(
            shift_instance=target_instance, physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=self.run,
        )
        reciprocal_conflict_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block,
            date=date(2036, 9, 1), shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 1, 8)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 1, 12)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        ScheduleShiftAssignment.objects.create(
            shift_instance=reciprocal_conflict_instance,
            physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=self.run,
        )

        self.client.force_authenticate(self.owner_user)
        proposal_options = self.client.get(
            f'/api/schedule-assignments/{self.assignment.id}/trade-options/'
        )
        scheduler_swap_options = self.client.get(
            f'/api/schedule-assignments/{self.assignment.id}/trade-options/',
            {'purpose': 'scheduler_swap'},
        )

        self.assertEqual(proposal_options.status_code, 200)
        self.assertNotIn(target.id, [row['id'] for row in proposal_options.json()])
        self.assertEqual(scheduler_swap_options.status_code, 200)
        self.assertIn(target.id, [row['id'] for row in scheduler_swap_options.json()])

        rejected = self.client.post('/api/shift-trades/', {
            'offered_assignment_id': self.assignment.id,
            'target_assignment_id': target.id,
        }, format='json')
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(
            rejected.json()['detail'],
            'That shift is not a valid trade option for your current schedule.',
        )

    def test_trade_options_include_contract_excluded_facilities(self):
        excluded_facility = Facility.objects.create(
            name='Excluded Hospital', short_name='EX',
        )
        excluded_template = ShiftTemplate.objects.create(
            facility=excluded_facility, name='Excluded Day',
            start_time=time(7), end_time=time(16),
            active_days_of_week=['Wednesday'], weekend_days=[],
            default_staffing_count=1,
        )
        target_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block,
            date=date(2036, 9, 2), shift_template=excluded_template,
            facility=excluded_facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        target = ScheduleShiftAssignment.objects.create(
            shift_instance=target_instance, physician=self.requester,
            assignment_source=(
                ScheduleShiftAssignment.AssignmentSource.MANUAL
            ),
            optimizer_run=self.run,
        )

        self.client.force_authenticate(self.owner_user)
        options = self.client.get(
            f'/api/schedule-assignments/{self.assignment.id}/trade-options/'
        )

        self.assertEqual(options.status_code, 200)
        self.assertEqual([option['id'] for option in options.json()], [target.id])

    def test_incoming_trade_remains_unseen_until_recipient_opens_trade_requests(self):
        target_instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version,
            schedule_block=self.block,
            date=date(2036, 9, 2),
            shift_template=self.template,
            facility=self.facility,
            start_datetime=timezone.make_aware(datetime(2036, 9, 2, 7)),
            end_datetime=timezone.make_aware(datetime(2036, 9, 2, 16)),
            status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        target = ScheduleShiftAssignment.objects.create(
            shift_instance=target_instance,
            physician=self.requester,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
            optimizer_run=self.run,
        )
        self.client.force_authenticate(self.owner_user)
        created = self.client.post('/api/shift-trades/', {
            'offered_assignment_id': self.assignment.id,
            'target_assignment_id': target.id,
        }, format='json')
        self.assertEqual(created.status_code, 201)
        trade_id = created.json()['id']

        sender_trade = next(
            trade for trade in self.client.get('/api/shift-trades/').json()
            if trade['id'] == trade_id
        )
        self.assertTrue(sender_trade['can_cancel'])
        self.assertFalse(sender_trade['is_unseen'])

        self.client.force_authenticate(self.requester_user)
        received_trade = next(
            trade for trade in self.client.get('/api/shift-trades/').json()
            if trade['id'] == trade_id
        )
        self.assertTrue(received_trade['can_accept'])
        self.assertTrue(received_trade['is_unseen'])

        marked_seen = self.client.post('/api/shift-trades/mark-seen/', {}, format='json')
        self.assertEqual(marked_seen.status_code, 200)
        self.assertIn(trade_id, marked_seen.json()['seen_trade_ids'])
        viewed_trade = next(
            trade for trade in self.client.get('/api/shift-trades/').json()
            if trade['id'] == trade_id
        )
        self.assertFalse(viewed_trade['is_unseen'])

    def test_schedule_block_approvals_are_separate_from_personal_trade_requests(self):
        trade = ShiftTrade.objects.create(
            domain=self.domain,
            offered_assignment=self.assignment,
            offered_assignment_snapshot={},
            requester=self.requester,
            recipient=self.owner,
            trade_type=ShiftTrade.TradeType.PICKUP,
            status=ShiftTrade.Status.PENDING_SCHEDULER,
        )
        self.client.force_authenticate(self.scheduler_user)

        blocks = self.client.get('/api/schedule-blocks/')
        self.assertEqual(blocks.status_code, 200)
        block = next(item for item in blocks.json() if item['id'] == self.block.id)
        self.assertTrue(block['can_approve_trades'])
        self.assertEqual(block['pending_approval_count'], 1)

        approvals = self.client.get(f'/api/schedule-blocks/{self.block.id}/approvals/')
        self.assertEqual(approvals.status_code, 200)
        self.assertEqual([item['id'] for item in approvals.json()['approvals']], [trade.id])
        self.assertEqual(self.client.get('/api/shift-trades/').json(), [])

        rejected = self.client.post(f'/api/shift-trades/{trade.id}/reject/', {}, format='json')
        self.assertEqual(rejected.status_code, 200)
        refreshed = self.client.get('/api/schedule-blocks/')
        block = next(item for item in refreshed.json() if item['id'] == self.block.id)
        self.assertEqual(block['pending_approval_count'], 0)

    def test_approval_remains_permission_based_for_clinically_active_scheduler(self):
        scheduler = Physician.objects.create(
            user=self.scheduler_user,
            display_name='Clinical Scheduler',
        )
        membership = DomainMembership.objects.get(
            domain=self.domain,
            user=self.scheduler_user,
        )
        membership.clinically_active = True
        membership.save(update_fields=['clinically_active'])
        ContractUserAssignment.objects.create(
            contract=Contract.objects.get(name='Test'),
            physician=scheduler,
        )
        trade = ShiftTrade.objects.create(
            domain=self.domain,
            offered_assignment=self.assignment,
            requester=scheduler,
            recipient=self.owner,
            trade_type=ShiftTrade.TradeType.PICKUP,
            status=ShiftTrade.Status.PENDING_SCHEDULER,
        )
        self.client.force_authenticate(self.scheduler_user)

        personal = self.client.get('/api/shift-trades/')
        approvals = self.client.get(f'/api/schedule-blocks/{self.block.id}/approvals/')

        self.assertEqual([item['id'] for item in personal.json()], [trade.id])
        self.assertTrue(personal.json()[0]['can_review'])
        self.assertEqual([item['id'] for item in approvals.json()['approvals']], [trade.id])

    def test_accepting_trade_cancels_competing_offers_for_same_shift(self):
        User = get_user_model()
        second_user = User.objects.create_user('second', password='x')
        second = Physician.objects.create(user=second_user, display_name='Second')
        OrganizationMembership.objects.create(
            organization=self.domain.region.organization,
            user=second_user,
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=second_user,
            role=DomainMembership.Role.STAFF_PHYSICIAN,
            role_template=DomainMembership.objects.get(
                domain=self.domain,
                user=self.owner_user,
            ).role_template,
            clinically_active=True,
        )
        contract = Contract.objects.get(name='Test')
        ContractUserAssignment.objects.create(contract=contract, physician=second)

        targets = []
        for day, physician in ((2, self.requester), (3, second)):
            instance = ScheduleShiftInstance.objects.create(
                schedule_version=self.version, schedule_block=self.block, date=date(2036, 9, day),
                shift_template=self.template, facility=self.facility,
                start_datetime=timezone.make_aware(datetime(2036, 9, day, 7)),
                end_datetime=timezone.make_aware(datetime(2036, 9, day, 16)),
                status=ScheduleShiftInstance.Status.ASSIGNED,
            )
            targets.append(ScheduleShiftAssignment.objects.create(
                shift_instance=instance, physician=physician,
                assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
                optimizer_run=self.run,
            ))
        self.client.force_authenticate(self.owner_user)
        trade_ids = []
        for target in targets:
            response = self.client.post('/api/shift-trades/', {
                'offered_assignment_id': self.assignment.id,
                'target_assignment_id': target.id,
            }, format='json')
            self.assertEqual(response.status_code, 201)
            trade_ids.append(response.json()['id'])
        self.client.force_authenticate(self.requester_user)
        accepted = self.client.post(f'/api/shift-trades/{trade_ids[0]}/accept/', {}, format='json')
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(accepted.json()['status'], ShiftTrade.Status.PENDING_SCHEDULER)
        self.assertEqual(ShiftTrade.objects.get(id=trade_ids[1]).status, ShiftTrade.Status.CANCELLED)

    def test_deleting_block_handles_manual_and_optimizer_assignment_collision(self):
        ScheduleShiftAssignment.objects.create(
            shift_instance=self.assignment.shift_instance,
            physician=self.owner,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.MANUAL,
            optimizer_run=None,
        )
        self.block.published_at = None
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['published_at', 'build_status'])
        self.client.force_authenticate(self.scheduler_user)

        response = self.client.delete(f'/api/schedule-blocks/{self.block.id}/')

        self.assertEqual(response.status_code, 204)
        self.assertFalse(ScheduleBlock.objects.filter(id=self.block.id).exists())

    def test_scheduler_manages_stats_groups_and_published_rows_identify_template(self):
        self.client.force_authenticate(self.owner_user)
        denied = self.client.post('/api/stats-groups/', {
            'name': 'Evenings', 'shift_template_ids': [self.template.id],
        }, format='json')
        self.assertEqual(denied.status_code, 403)

        self.client.force_authenticate(self.scheduler_user)
        created = self.client.post('/api/stats-groups/', {
            'name': 'Evenings', 'shift_template_ids': [self.template.id],
        }, format='json')
        self.assertEqual(created.status_code, 201)
        group_id = created.json()['id']
        self.assertEqual(created.json()['shift_template_ids'], [self.template.id])
        self.assertTrue(ShiftStatsGroup.objects.filter(id=group_id).exists())

        schedule = self.client.get('/api/published-schedule/')
        assignment_row = next(row for row in schedule.json() if row['id'] == self.assignment.id)
        self.assertEqual(assignment_row['shift_template_id'], self.template.id)

        updated = self.client.patch(f'/api/stats-groups/{group_id}/', {
            'name': 'Premium evenings', 'shift_template_ids': [self.template.id],
        }, format='json')
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json()['name'], 'Premium evenings')
        deleted = self.client.delete(f'/api/stats-groups/{group_id}/')
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(ShiftStatsGroup.objects.filter(id=group_id).exists())

    def test_scheduler_manages_published_date_comments_and_users_can_view_them(self):
        comment_date = '2036-09-21'
        self.client.force_authenticate(self.owner_user)
        denied = self.client.post('/api/published-schedule-comments/', {
            'date': comment_date,
            'title': 'Department meeting',
            'details': 'Conference room at 8:00 AM.',
        }, format='json')
        self.assertEqual(denied.status_code, 403)

        self.client.force_authenticate(self.scheduler_user)
        created = self.client.post('/api/published-schedule-comments/', {
            'date': comment_date,
            'title': 'Department meeting',
            'details': 'Conference room at 8:00 AM.',
        }, format='json')
        self.assertEqual(created.status_code, 200)
        self.assertEqual(ScheduleDateComment.objects.count(), 1)

        updated = self.client.post('/api/published-schedule-comments/', {
            'date': comment_date,
            'title': 'Meeting moved',
            'details': 'Conference room at 9:00 AM.',
        }, format='json')
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(ScheduleDateComment.objects.count(), 1)

        self.client.force_authenticate(self.owner_user)
        visible = self.client.get('/api/published-schedule-comments/')
        self.assertEqual(visible.status_code, 200)
        self.assertEqual(visible.json()[0]['title'], 'Meeting moved')

        self.client.force_authenticate(self.scheduler_user)
        deleted = self.client.delete(
            f'/api/published-schedule-comments/{comment_date}/',
        )
        self.assertEqual(deleted.status_code, 204)
        self.assertFalse(ScheduleDateComment.objects.exists())

    def test_unscoped_legacy_comment_series_is_not_exposed_across_organizations(self):
        legacy_series = ScheduleCommentSeries.objects.create(
            domain=None,
            title='Legacy global comment',
            details='This row predates Domain isolation.',
            start_date=date(2036, 9, 2),
            recurrence_type=ScheduleCommentSeries.RecurrenceType.WEEKLY,
            interval=1,
            weekday=date(2036, 9, 2).weekday(),
            end_type=ScheduleCommentSeries.EndType.NEVER,
            created_by=self.scheduler_user,
            updated_by=self.scheduler_user,
        )
        OrganizationMembership.objects.filter(
            organization=self.domain.region.organization,
            user=self.scheduler_user,
        ).update(is_org_admin=True)
        self.client.force_authenticate(self.scheduler_user)

        visible = self.client.get('/api/published-schedule-comments/')
        changed = self.client.patch(
            f'/api/published-schedule-comment-series/{legacy_series.id}/occurrences/2036-09-02/',
            {
                'scope': 'THIS',
                'title': 'Changed',
                'details': '',
            },
            format='json',
        )

        self.assertEqual(visible.status_code, 200)
        self.assertNotIn(
            legacy_series.id,
            {row.get('series_id') for row in visible.json()},
        )
        self.assertEqual(changed.status_code, 403)

    def test_recurring_comment_without_end_appears_only_as_schedules_publish(self):
        self.client.force_authenticate(self.scheduler_user)
        created = self.client.post('/api/published-schedule-comments/', {
            'date': '2036-09-02',
            'title': 'Operations meeting',
            'details': 'Main conference room.',
            'recurrence_type': 'WEEKLY',
            'interval': 3,
            'end_type': 'NEVER',
        }, format='json')
        self.assertEqual(created.status_code, 201)
        series_id = created.json()['series_id']
        self.assertTrue(ScheduleCommentSeries.objects.filter(id=series_id).exists())

        september = self.client.get('/api/published-schedule-comments/').json()
        self.assertEqual(
            [row['date'] for row in september],
            ['2036-09-02', '2036-09-23'],
        )

        October_block = ScheduleBlock.objects.create(
            start_date=date(2036, 10, 1),
            end_date=date(2036, 10, 31),
            request_open_datetime=timezone.now(),
            request_close_datetime=timezone.now(),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )
        october = self.client.get('/api/published-schedule-comments/').json()
        self.assertIn('2036-10-14', [row['date'] for row in october])

        changed = self.client.patch(
            f'/api/published-schedule-comment-series/{series_id}/occurrences/2036-09-23/',
            {
                'scope': 'THIS',
                'title': 'Meeting moved',
                'details': 'Use conference room B.',
            },
            format='json',
        )
        self.assertEqual(changed.status_code, 200)
        self.assertTrue(ScheduleCommentSeriesException.objects.filter(
            series_id=series_id,
            date=date(2036, 9, 23),
            title='Meeting moved',
        ).exists())

        removed = self.client.delete(
            f'/api/published-schedule-comment-series/{series_id}/occurrences/2036-09-23/',
            {'scope': 'THIS'},
            format='json',
        )
        self.assertEqual(removed.status_code, 204)
        dates = [
            row['date']
            for row in self.client.get('/api/published-schedule-comments/').json()
        ]
        self.assertNotIn('2036-09-23', dates)

    def test_recurring_comment_can_change_this_and_future_occurrences(self):
        self.client.force_authenticate(self.scheduler_user)
        created = self.client.post('/api/published-schedule-comments/', {
            'date': '2036-09-02',
            'title': 'Weekly huddle',
            'details': '',
            'recurrence_type': 'WEEKLY',
            'interval': 1,
            'end_type': 'NEVER',
        }, format='json')
        self.assertEqual(created.status_code, 201)
        original_series_id = created.json()['series_id']

        changed = self.client.patch(
            f'/api/published-schedule-comment-series/{original_series_id}/occurrences/2036-09-16/',
            {
                'scope': 'FUTURE',
                'title': 'Clinical huddle',
                'details': 'New agenda begins this week.',
            },
            format='json',
        )
        self.assertEqual(changed.status_code, 200)
        self.assertNotEqual(changed.json()['series_id'], original_series_id)
        comments = {
            row['date']: row
            for row in self.client.get('/api/published-schedule-comments/').json()
        }
        self.assertEqual(comments['2036-09-09']['title'], 'Weekly huddle')
        self.assertEqual(comments['2036-09-16']['title'], 'Clinical huddle')
        self.assertEqual(comments['2036-09-23']['title'], 'Clinical huddle')

    def test_scheduler_changes_actual_instance_times_without_changing_template(self):
        self.client.force_authenticate(self.owner_user)
        denied = self.client.patch(
            f'/api/shift-instances/{self.assignment.shift_instance_id}/times/',
            {**({'start_time': '07:00', 'end_time': '17:00'}), 'notify': False}, format='json',
        )
        self.assertEqual(denied.status_code, 403)

        self.client.force_authenticate(self.scheduler_user)
        updated = self.client.patch(
            f'/api/shift-instances/{self.assignment.shift_instance_id}/times/',
            {**({'start_time': '07:00', 'end_time': '17:00'}), 'notify': False}, format='json',
        )
        self.assertEqual(updated.status_code, 200)
        self.template.refresh_from_db()
        self.assertEqual(self.template.end_time, time(16))
        schedule = self.client.get('/api/published-schedule/').json()
        row = next(item for item in schedule if item['id'] == self.assignment.id)
        self.assertEqual(row['start_time'], '07:00:00')
        self.assertEqual(row['end_time'], '17:00:00')
