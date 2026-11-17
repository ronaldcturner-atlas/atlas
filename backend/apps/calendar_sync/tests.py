from datetime import date, datetime, time, timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import Physician
from apps.domains.models import Domain
from apps.facilities.models import Facility
from apps.scheduling.models import OptimizerRun, ScheduleBlock, ScheduleShiftAssignment, ScheduleShiftInstance, ScheduleVersion, ShiftTemplate

from .crypto import decrypt_json, encrypt_json
from .models import CalendarConnection, CalendarEventLink, CalendarSyncJob
from .service import reconcile_connection
from .state import live_assignments_for_user


class FakeProvider:
    def __init__(self):
        self.credentials = {}
        self.credentials_changed = False
        self.created = []
        self.updated = []
        self.deleted = []

    def ensure_calendar(self, connection):
        return 'atlas-shifts-calendar'

    def create_event(self, calendar_id, payload):
        self.created.append((calendar_id, payload))
        return f"event-{payload['assignment_id']}"

    def update_event(self, calendar_id, event_id, payload):
        self.updated.append((calendar_id, event_id, payload))

    def delete_event(self, calendar_id, event_id):
        self.deleted.append((calendar_id, event_id))


@override_settings(ATLAS_CALENDAR_SYNC_ENCRYPTION_KEY='')
class CalendarSyncTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('calendar-user', password='x', email='user@example.com')
        self.other_user = get_user_model().objects.create_user('calendar-other', password='x')
        self.physician = Physician.objects.create(user=self.user, display_name='Calendar User')
        self.other_physician = Physician.objects.create(user=self.other_user, display_name='Other User')
        self.domain = Domain.objects.create(name='Calendar Physician')
        self.facility = Facility.objects.create(region=self.domain.region, name='Atlas Hospital', short_name='AH', timezone='America/New_York')
        self.block = ScheduleBlock.objects.create(
            domain=self.domain, start_date=date(2037, 1, 1), end_date=date(2037, 1, 31),
            request_open_datetime=timezone.now(), request_close_datetime=timezone.now(),
            build_status=ScheduleBlock.BuildStatus.ARCHIVE, published_at=timezone.now(),
        )
        self.version = ScheduleVersion.objects.create(schedule_block=self.block, domain=self.domain, version_number=1, name='Published')
        self.template = ShiftTemplate.objects.create(
            domain=self.domain, facility=self.facility, name='Day', start_time=time(7), end_time=time(16),
            active_days_of_week=['Thursday'], weekend_days=[], default_staffing_count=1,
        )
        self.run = OptimizerRun.objects.create(schedule_version=self.version, run_number=1, status=OptimizerRun.Status.COMPLETED)
        self.version.published_optimizer_run = self.run
        self.version.save(update_fields=['published_optimizer_run'])
        self.instance = ScheduleShiftInstance.objects.create(
            schedule_version=self.version, schedule_block=self.block, date=date(2037, 1, 1), shift_template=self.template,
            facility=self.facility, start_datetime=timezone.make_aware(datetime(2037, 1, 1, 7)),
            end_datetime=timezone.make_aware(datetime(2037, 1, 1, 16)), status=ScheduleShiftInstance.Status.ASSIGNED,
        )
        self.assignment = ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance, physician=self.physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER, optimizer_run=self.run,
        )
        self.connection = CalendarConnection.objects.create(
            user=self.user, provider=CalendarConnection.Provider.GOOGLE,
            credential_ciphertext=encrypt_json({'refresh_token': 'secret'}),
        )

    def test_reconcile_creates_separate_calendar_event_then_updates_time(self):
        provider = FakeProvider()
        with patch('apps.calendar_sync.service.provider_for', return_value=provider):
            self.assertEqual(reconcile_connection(self.connection), 1)
            self.assertEqual(provider.created[0][0], 'atlas-shifts-calendar')
            self.connection.refresh_from_db()
            self.assertEqual(self.connection.external_calendar_id, 'atlas-shifts-calendar')
            self.assertEqual(CalendarEventLink.objects.count(), 1)
            self.instance.end_datetime += timedelta(hours=1)
            self.instance.save(update_fields=['end_datetime'])
            reconcile_connection(self.connection)
        self.assertEqual(len(provider.updated), 1)
        self.assertEqual(provider.updated[0][2]['end'], self.instance.end_datetime.isoformat())

    def test_completed_ownership_change_removes_old_users_event(self):
        provider = FakeProvider()
        with patch('apps.calendar_sync.service.provider_for', return_value=provider):
            reconcile_connection(self.connection)
            self.assignment.physician = self.other_physician
            self.assignment.save(update_fields=['physician'])
            self.assertEqual(reconcile_connection(self.connection), 0)
        self.assertEqual(provider.deleted, [('atlas-shifts-calendar', f'event-{self.assignment.id}')])
        self.assertFalse(CalendarEventLink.objects.exists())

    def test_only_authoritative_published_run_is_exported(self):
        stale_run = OptimizerRun.objects.create(schedule_version=self.version, run_number=2, status=OptimizerRun.Status.COMPLETED)
        ScheduleShiftAssignment.objects.create(
            shift_instance=self.instance, physician=self.other_physician,
            assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER, optimizer_run=stale_run,
        )
        self.assertEqual([row.id for row in live_assignments_for_user(self.user)], [self.assignment.id])
        self.assertEqual(live_assignments_for_user(self.other_user), [])

    def test_private_ics_feed_remains_read_only_and_contains_live_assignment(self):
        client = APIClient()
        client.force_authenticate(self.user)
        settings_response = client.get('/api/calendar-sync/')
        self.assertEqual(settings_response.status_code, 200)
        feed_url = settings_response.json()['private_ics_url']
        feed = client.get(feed_url)
        self.assertEqual(feed.status_code, 200)
        self.assertEqual(feed['Content-Type'], 'text/calendar; charset=utf-8')
        body = feed.content.decode()
        self.assertIn('X-WR-CALNAME:Atlas Shifts', body)
        self.assertIn(f'UID:assignment-{self.assignment.id}@atlasscheduling.com', body)
        self.assertIn('SUMMARY:AH 7a-4p', body)
        self.assertEqual(client.post(feed_url).status_code, 405)

    def test_credentials_are_encrypted_and_never_returned(self):
        self.assertNotIn('secret', self.connection.credential_ciphertext)
        self.assertEqual(decrypt_json(self.connection.credential_ciphertext)['refresh_token'], 'secret')
        client = APIClient()
        client.force_authenticate(self.user)
        payload = client.get('/api/calendar-sync/').json()
        self.assertNotIn('credential', str(payload).lower())
        self.assertNotIn('secret', str(payload))

    def test_assignment_change_queues_retryable_sync_after_commit(self):
        CalendarSyncJob.objects.all().delete()
        self.assignment.physician = self.other_physician
        self.assignment.save(update_fields=['physician'])
        jobs = CalendarSyncJob.objects.filter(user=self.user)
        self.assertEqual(jobs.count(), 1)
        self.assertEqual(jobs.get().status, CalendarSyncJob.Status.PENDING)

    def test_publication_state_change_queues_sync_for_published_owner(self):
        CalendarSyncJob.objects.all().delete()
        self.block.published_at = None
        self.block.build_status = ScheduleBlock.BuildStatus.BUILD
        self.block.save(update_fields=['published_at', 'build_status'])
        self.assertEqual(CalendarSyncJob.objects.filter(user=self.user).count(), 1)

    def test_icloud_app_password_is_not_returned(self):
        client = APIClient()
        client.force_authenticate(self.user)
        response = client.post('/api/calendar-sync/icloud/connect/', {
            'apple_id': 'user@icloud.com', 'app_password': 'abcd-efgh-ijkl-mnop',
        }, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertNotIn('app_password', response.json())
        connection = CalendarConnection.objects.get(user=self.user, provider=CalendarConnection.Provider.ICLOUD)
        self.assertNotIn('abcd-efgh', connection.credential_ciphertext)
