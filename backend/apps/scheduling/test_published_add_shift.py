from datetime import date, datetime, time

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import Physician
from apps.domains.models import AuditEvent, Domain, DomainMembership, Organization, OrganizationMembership, Region
from apps.facilities.models import Facility

from .models import (
    Contract,
    ContractUserAssignment,
    OptimizerRun,
    ScheduleBlock,
    ScheduleShiftAssignment,
    ScheduleShiftInstance,
    ScheduleVersion,
    ShiftTemplate,
)


class PublishedAddShiftTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.scheduler = user_model.objects.create_superuser(
            'scheduler@example.com', password='test-password',
        )
        self.organization = Organization.objects.create(name='One-off Organization')
        OrganizationMembership.objects.create(
            organization=self.organization,
            user=self.scheduler,
            is_org_admin=True,
        )
        self.region = Region.objects.create(organization=self.organization, name='One-off Region')
        self.domain = Domain.objects.create(region=self.region, name='Physician')
        self.facility = Facility.objects.create(
            region=self.region,
            name='One-off Hospital',
            short_name='OH',
            timezone='UTC',
        )
        self.active_template = ShiftTemplate.objects.create(
            domain=self.domain,
            facility=self.facility,
            start_time=time(7),
            end_time=time(19),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=False,
            default_staffing_count=1,
            active=True,
        )
        self.archived_template = ShiftTemplate.objects.create(
            domain=self.domain,
            facility=self.facility,
            start_time=time(19),
            end_time=time(7),
            active_days_of_week=['Monday'],
            weekend_days=[],
            night_shift=True,
            default_staffing_count=1,
            active=False,
        )
        clinician_user = user_model.objects.create_user(
            'clinician@example.com',
            email='clinician@example.com',
            first_name='Casey',
            last_name='Clinician',
        )
        self.physician = Physician.objects.create(
            user=clinician_user,
            display_name='Casey Clinician',
        )
        OrganizationMembership.objects.create(
            organization=self.organization,
            user=clinician_user,
            display_name='Casey Clinician',
        )
        DomainMembership.objects.create(
            domain=self.domain,
            user=clinician_user,
            active=True,
            clinically_active=True,
        )
        contract = Contract.objects.create(domain=self.domain, name='One-off Contract')
        contract.facilities.add(self.facility)
        ContractUserAssignment.objects.create(
            contract=contract,
            domain=self.domain,
            physician=self.physician,
        )
        self.block = ScheduleBlock.objects.create(
            domain=self.domain,
            start_date=date(2027, 2, 1),
            end_date=date(2027, 2, 28),
            request_open_datetime=timezone.make_aware(datetime(2026, 11, 1, 8)),
            request_close_datetime=timezone.make_aware(datetime(2026, 11, 2, 8)),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE,
            published_at=timezone.now(),
        )
        self.version = ScheduleVersion.objects.create(
            schedule_block=self.block,
            domain=self.domain,
            version_number=1,
            name='Published Version',
            status=ScheduleVersion.Status.ARCHIVED,
            original_published_snapshot={'marker': 'virgin'},
        )
        self.run = OptimizerRun.objects.create(
            schedule_version=self.version,
            run_number=1,
            status=OptimizerRun.Status.COMPLETED,
            is_active=True,
        )
        self.version.published_optimizer_run = self.run
        self.version.save(update_fields=['published_optimizer_run'])
        self.client.force_login(self.scheduler)

    def post_shift(self, **overrides):
        payload = {
            'domain_id': self.domain.id,
            'date': '2027-02-08',
            'source_type': 'ACTIVE_TEMPLATE',
            'shift_template_id': self.active_template.id,
            'start_time': '07:00',
            'end_time': '19:00',
            'required_staffing': 1,
            'night_shift': False,
            'weekend_shift': False,
            'physician_id': None,
        }
        payload.update(overrides)
        return self.client.post(
            '/api/published-schedule/add-shift/',
            data=payload,
            content_type='application/json',
        )

    def test_context_separates_active_and_archived_templates(self):
        response = self.client.get(
            f'/api/published-schedule/add-shift/?domain_id={self.domain.id}'
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertEqual([row['id'] for row in payload['active_templates']], [self.active_template.id])
        self.assertEqual([row['id'] for row in payload['archived_templates']], [self.archived_template.id])

    def test_active_template_adds_explicit_open_shift_without_changing_virgin_snapshot(self):
        response = self.post_shift()
        self.assertEqual(response.status_code, 201, response.content)
        instance = ScheduleShiftInstance.objects.get(id=response.json()['shift_instance_id'])
        self.assertTrue(instance.shift_template.is_one_off)
        self.assertEqual(instance.shift_template.source_template, self.active_template)
        self.assertTrue(instance.is_locked_open)
        self.assertEqual(instance.status, ScheduleShiftInstance.Status.OPEN)
        self.run.refresh_from_db()
        self.assertIn(instance.id, self.run.locked_open_shift_instance_ids)
        self.version.refresh_from_db()
        self.assertEqual(self.version.original_published_snapshot, {'marker': 'virgin'})
        published = self.client.get('/api/published-schedule/').json()
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0]['shift_instance_id'], instance.id)
        self.assertEqual(published[0]['status'], 'open')

    def test_custom_assigned_shift_uses_actual_hours_and_night_designation_in_stats_feed(self):
        response = self.post_shift(
            source_type='CUSTOM',
            shift_template_id=None,
            facility_id=self.facility.id,
            start_time='20:00',
            end_time='06:00',
            night_shift=True,
            weekend_shift=False,
            physician_id=self.physician.id,
        )
        self.assertEqual(response.status_code, 201, response.content)
        instance = ScheduleShiftInstance.objects.get(id=response.json()['shift_instance_id'])
        self.assertFalse(instance.is_locked_open)
        self.assertEqual(instance.status, ScheduleShiftInstance.Status.ASSIGNED)
        assignment = ScheduleShiftAssignment.objects.get(
            shift_instance=instance,
            optimizer_run=self.run,
        )
        self.assertEqual(assignment.physician, self.physician)
        stats_rows = self.client.get('/api/published-schedule/?purpose=stats').json()
        self.assertEqual(len(stats_rows), 1)
        self.assertEqual(stats_rows[0]['start_time'], '20:00:00')
        self.assertEqual(stats_rows[0]['end_time'], '06:00:00')
        self.assertTrue(stats_rows[0]['is_night'])
        self.assertEqual(
            AuditEvent.objects.get(action='published_shift_added').details['virgin_schedule_changed'],
            False,
        )

    def test_archived_template_can_be_used_without_reactivation(self):
        response = self.post_shift(
            source_type='ARCHIVED_TEMPLATE',
            shift_template_id=self.archived_template.id,
            start_time='19:00',
            end_time='07:00',
            night_shift=True,
        )
        self.assertEqual(response.status_code, 201, response.content)
        self.archived_template.refresh_from_db()
        self.assertFalse(self.archived_template.active)
        instance = ScheduleShiftInstance.objects.get(id=response.json()['shift_instance_id'])
        self.assertEqual(instance.shift_template.source_template, self.archived_template)
        self.assertTrue(instance.shift_template.is_one_off)

    def test_one_off_templates_never_appear_in_shift_builder_template_list(self):
        created = self.post_shift()
        self.assertEqual(created.status_code, 201, created.content)
        response = self.client.get('/api/shift-templates/')
        self.assertEqual(response.status_code, 200, response.content)
        ids = {row['id'] for row in response.json()}
        one_off_id = ScheduleShiftInstance.objects.get(
            id=created.json()['shift_instance_id'],
        ).shift_template_id
        self.assertNotIn(one_off_id, ids)
        self.assertIn(self.active_template.id, ids)
        self.assertIn(self.archived_template.id, ids)

    def test_added_shift_can_be_deleted_without_changing_its_source_template_or_virgin_schedule(self):
        created = self.post_shift()
        self.assertEqual(created.status_code, 201, created.content)
        instance = ScheduleShiftInstance.objects.get(
            id=created.json()['shift_instance_id'],
        )
        internal_template_id = instance.shift_template_id

        response = self.client.delete(
            f'/api/shift-instances/{instance.id}/delete/',
            data={},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.get('/api/published-schedule/').json(), [])
        self.assertTrue(ScheduleShiftInstance.objects.filter(id=instance.id).exists())
        self.assertTrue(ShiftTemplate.objects.filter(id=internal_template_id).exists())
        self.active_template.refresh_from_db()
        self.assertTrue(self.active_template.active)
        self.run.refresh_from_db()
        self.assertIn(instance.id, self.run.suppressed_shift_instance_ids)
        self.assertNotIn(instance.id, self.run.locked_open_shift_instance_ids)
        self.version.refresh_from_db()
        self.assertEqual(self.version.original_published_snapshot, {'marker': 'virgin'})
        audit = AuditEvent.objects.get(action='published_shift_instance_deleted')
        self.assertEqual(audit.details['shift_template_id'], internal_template_id)
        self.assertFalse(audit.details['shift_template_changed'])
        self.assertFalse(audit.details['virgin_schedule_changed'])
