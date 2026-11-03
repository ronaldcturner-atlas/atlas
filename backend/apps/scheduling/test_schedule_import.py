from datetime import date, datetime, time

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from unittest.mock import Mock, patch

from apps.accounts.models import Physician
from apps.domains.models import Domain, DomainMembership, Organization, OrganizationMembership, Region
from apps.facilities.models import Facility

from .models import (
    Contract,
    ContractUserAssignment,
    OptimizerRun,
    ScheduleBlock,
    ScheduleImportBatch,
    ScheduleImportProfile,
    ScheduleShiftAssignment,
    ScheduleShiftInstance,
    ScheduleVersion,
    ShiftTemplate,
)
from .schedule_import import OPEN_USER_VALUE, parse_schedule_file


class SupportScheduleImportTests(TestCase):
    def setUp(self):
        self.support = User.objects.create_user('support-import@example.com', password='test-password')
        self.support.user_permissions.add(Permission.objects.get(codename='manage_org_setup'))
        self.organization = Organization.objects.create(name='Import Organization')
        self.region = Region.objects.create(organization=self.organization, name='Import Region')
        self.domain = Domain.objects.create(region=self.region, name='Physician')
        self.facility = Facility.objects.create(
            region=self.region, name='Import Hospital', short_name='IH', timezone='UTC',
        )
        self.template = ShiftTemplate.objects.create(
            domain=self.domain,
            facility=self.facility,
            start_time=time(7),
            end_time=time(19),
            active_days_of_week=['Monday'],
            default_staffing_count=1,
        )
        self.user = User.objects.create_user(
            'clinician@example.com', email='clinician@example.com', password='test-password',
            first_name='Casey', last_name='Clinician',
        )
        self.physician = Physician.objects.create(user=self.user, display_name='Clinician')
        OrganizationMembership.objects.create(
            organization=self.organization, user=self.user, display_name='Clinician',
        )
        DomainMembership.objects.create(
            domain=self.domain, user=self.user, active=True, clinically_active=True,
        )
        self.contract = Contract.objects.create(domain=self.domain, name='Import Contract')
        self.contract.facilities.add(self.facility)
        ContractUserAssignment.objects.create(
            contract=self.contract, domain=self.domain, physician=self.physician,
        )
        self.client.force_login(self.support)

    def upload(self):
        content = (
            'Work Date,Location,Shift Label,Scheduled User\n'
            '2027-02-01,Import Hospital,IH 7a-7p,Casey Clinician\n'
        ).encode()
        return SimpleUploadedFile('published.csv', content, content_type='text/csv')

    @patch('apps.scheduling.schedule_import.CalamineWorkbook.from_filelike')
    def test_legacy_xls_is_read_with_tolerant_excel_parser(self, open_workbook):
        worksheet = Mock()
        worksheet.to_python.return_value = [
            ['Work Date', 'Location', 'Shift Label', 'Scheduled User'],
            [datetime(2027, 2, 1), 'Import Hospital', 'IH 7a-7p', 'Casey Clinician'],
        ]
        workbook = Mock(sheet_names=['Schedule'])
        workbook.get_sheet_by_index.return_value = worksheet
        open_workbook.return_value = workbook

        parsed = parse_schedule_file(SimpleUploadedFile('legacy.xls', b'legacy workbook'))

        self.assertEqual(parsed['source_format'], 'xls')
        self.assertEqual(parsed['headers'][0], 'Work Date')
        self.assertEqual(parsed['rows'][0]['cells']['Work Date'], '2027-02-01T00:00:00')

    @patch('apps.scheduling.schedule_import.CalamineWorkbook.from_filelike')
    def test_calendar_grid_is_normalized_into_dated_shift_assignments(self, open_workbook):
        worksheet = Mock()
        worksheet.to_python.return_value = [
            ['February schedule', '', '', '', '', '', '', ''],
            ['Shifts', 'Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'],
            ['', '', '1', '2', '3', '4', '5', '6'],
            ['IH 7a-7p', '', 'Casey Clinician', '', '', '', '0700-1200 Casey Clinician\n1200-1900 Casey Clinician', 'Open Shift'],
        ]
        workbook = Mock(sheet_names=['Schedule'])
        workbook.get_sheet_by_index.return_value = worksheet
        open_workbook.return_value = workbook

        parsed = parse_schedule_file(
            SimpleUploadedFile('calendar.xls', b'legacy workbook'),
            import_start_date=date(2027, 2, 1),
            import_end_date=date(2027, 2, 28),
        )

        self.assertEqual(parsed['source_layout'], 'calendar_grid')
        self.assertEqual(parsed['column_mapping'], {'date': 'Date', 'shift': 'Shift', 'user': 'User'})
        self.assertEqual(len(parsed['rows']), 3)
        self.assertEqual(parsed['rows'][0]['cells']['Date'], '2027-02-01')
        self.assertEqual(parsed['rows'][1]['segment_start_time'], '07:00')
        self.assertEqual(parsed['rows'][2]['segment_end_time'], '19:00')

    @patch('apps.scheduling.schedule_import.CalamineWorkbook.from_filelike')
    def test_calendar_grid_auto_matches_and_preserves_split_coverage(self, open_workbook):
        worksheet = Mock()
        worksheet.to_python.return_value = [
            ['February schedule', '', '', '', '', '', '', ''],
            ['Shifts', 'Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'],
            ['', '', '1', '2', '3', '4', '5', '6'],
            ['IH 7a-7p', '', '0700-1200 Casey Clinician\n1200-1900 Casey Clinician', '', '', '', '', ''],
        ]
        workbook = Mock(sheet_names=['Schedule'])
        workbook.get_sheet_by_index.return_value = worksheet
        open_workbook.return_value = workbook

        response = self.client.post('/api/support/schedule-import/parse/', {
            'organization_id': self.organization.id,
            'domain_id': self.domain.id,
            'start_month': '2027-02',
            'end_month': '2027-02',
            'file': SimpleUploadedFile('calendar.xls', b'legacy workbook'),
        })

        self.assertEqual(response.status_code, 201, response.content)
        parsed = response.json()
        self.assertEqual(parsed['source_layout'], 'calendar_grid')
        self.assertEqual(parsed['status'], 'validated')
        self.assertEqual(parsed['preview']['counts']['assignments'], 2)
        applied = self.client.post(
            f"/api/support/schedule-import/{parsed['id']}/apply/",
            data={'replace_existing': False}, content_type='application/json',
        )
        self.assertEqual(applied.status_code, 200, applied.content)
        instances = list(ScheduleShiftInstance.objects.filter(date=date(2027, 2, 1)).order_by('start_datetime'))
        self.assertEqual(len(instances), 2)
        self.assertEqual(instances[0].segment_start_time, time(7))
        self.assertEqual(instances[0].segment_end_time, time(12))
        self.assertEqual(instances[1].segment_start_time, time(12))
        self.assertEqual(instances[1].segment_end_time, time(19))

    def parse_batch(self):
        response = self.client.post('/api/support/schedule-import/parse/', {
            'organization_id': self.organization.id,
            'domain_id': self.domain.id,
            'start_month': '2027-02',
            'end_month': '2027-02',
            'file': self.upload(),
        })
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()

    def configure_batch(self, batch_id, *, save_profile=False):
        response = self.client.post(
            f'/api/support/schedule-import/{batch_id}/configure/',
            data={
                'column_mapping': {
                    'date': 'Work Date',
                    'facility': 'Location',
                    'shift': 'Shift Label',
                    'user': 'Scheduled User',
                },
                'value_mappings': {
                    'facility': [{'source': 'Import Hospital', 'mapped_id': self.facility.id}],
                    'shift': [{'source': 'IH 7a-7p', 'mapped_id': self.template.id}],
                    'user': [{'source': 'Casey Clinician', 'mapped_id': self.physician.id}],
                },
                'save_profile': save_profile,
                'profile_name': 'Legacy export',
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_mapping_is_applied_to_every_identical_source_value_and_can_be_saved(self):
        parsed = self.parse_batch()
        configured = self.configure_batch(parsed['id'], save_profile=True)

        self.assertEqual(configured['status'], 'validated')
        self.assertFalse(configured['preview']['has_errors'])
        self.assertEqual(configured['preview']['counts']['assignments'], 1)
        profile = ScheduleImportProfile.objects.get(name='Legacy export')
        self.assertEqual(profile.domain, self.domain)
        self.assertEqual(profile.value_mappings['user'][0]['mapped_id'], self.physician.id)

    def test_parsed_import_can_be_reopened_for_mapping(self):
        parsed = self.parse_batch()

        response = self.client.get(f"/api/support/schedule-import/{parsed['id']}/")

        self.assertEqual(response.status_code, 200, response.content)
        reopened = response.json()
        self.assertEqual(reopened['id'], parsed['id'])
        self.assertEqual(reopened['status'], 'parsed')
        self.assertEqual(reopened['headers'], parsed['headers'])
        self.assertIn('options', reopened)

    def test_unapplied_import_can_be_deleted_but_applied_audit_is_protected(self):
        parsed = self.parse_batch()
        deleted = self.client.delete(f"/api/support/schedule-import/{parsed['id']}/")
        self.assertEqual(deleted.status_code, 204, deleted.content)
        self.assertFalse(ScheduleImportBatch.objects.filter(id=parsed['id']).exists())

        parsed = self.parse_batch()
        self.configure_batch(parsed['id'])
        applied = self.client.post(
            f"/api/support/schedule-import/{parsed['id']}/apply/",
            data={'replace_existing': False}, content_type='application/json',
        )
        self.assertEqual(applied.status_code, 200, applied.content)
        protected = self.client.delete(f"/api/support/schedule-import/{parsed['id']}/")
        self.assertEqual(protected.status_code, 409, protected.content)
        self.assertTrue(ScheduleImportBatch.objects.filter(id=parsed['id']).exists())

    def test_unmapped_value_blocks_atomic_import(self):
        parsed = self.parse_batch()
        response = self.client.post(
            f"/api/support/schedule-import/{parsed['id']}/configure/",
            data={
                'column_mapping': {
                    'date': 'Work Date', 'facility': 'Location',
                    'shift': 'Shift Label', 'user': 'Scheduled User',
                },
                'value_mappings': {
                    'facility': [{'source': 'Import Hospital', 'mapped_id': ''}],
                    'shift': [{'source': 'IH 7a-7p', 'mapped_id': ''}],
                    'user': [{'source': 'Casey Clinician', 'mapped_id': ''}],
                },
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()['preview']['has_errors'])
        applied = self.client.post(
            f"/api/support/schedule-import/{parsed['id']}/apply/",
            data={'replace_existing': False},
            content_type='application/json',
        )
        self.assertEqual(applied.status_code, 409)
        self.assertFalse(ScheduleVersion.objects.exists())

    def test_validated_import_publishes_imported_run_and_virgin_snapshot(self):
        parsed = self.parse_batch()
        configured = self.configure_batch(parsed['id'])
        response = self.client.post(
            f"/api/support/schedule-import/{parsed['id']}/apply/",
            data={'replace_existing': False},
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.block = ScheduleBlock.objects.get(
            domain=self.domain,
            start_date=date(2027, 2, 1),
            end_date=date(2027, 2, 28),
        )
        self.assertEqual(self.block.build_status, ScheduleBlock.BuildStatus.ARCHIVE)
        version = ScheduleVersion.objects.get(schedule_block=self.block)
        imported_run = OptimizerRun.objects.get(id=version.published_optimizer_run_id)
        self.assertEqual(imported_run.run_kind, 'IMPORTED')
        self.assertTrue(imported_run.is_active)
        assignment = ScheduleShiftAssignment.objects.get(optimizer_run=imported_run)
        self.assertEqual(assignment.physician, self.physician)
        self.assertEqual(
            version.original_published_snapshot['assignments'][0]['physician_id'],
            self.physician.id,
        )
        batch = ScheduleImportBatch.objects.get(id=configured['id'])
        self.assertTrue(bytes(batch.source_file).startswith(b'Work Date'))

    def test_unmatched_user_mapped_open_preserves_dated_shift_as_locked_open(self):
        content = (
            'Work Date,Location,Shift Label,Scheduled User\n'
            '2027-02-01,Import Hospital,IH 7a-7p,Unknown Clinician\n'
        ).encode()
        response = self.client.post('/api/support/schedule-import/parse/', {
            'organization_id': self.organization.id,
            'domain_id': self.domain.id,
            'start_month': '2027-02',
            'end_month': '2027-02',
            'file': SimpleUploadedFile('published.csv', content, content_type='text/csv'),
        })
        self.assertEqual(response.status_code, 201, response.content)
        batch_id = response.json()['id']
        configured = self.client.post(
            f'/api/support/schedule-import/{batch_id}/configure/',
            data={
                'column_mapping': {
                    'date': 'Work Date', 'facility': 'Location',
                    'shift': 'Shift Label', 'user': 'Scheduled User',
                },
                'value_mappings': {
                    'facility': [{'source': 'Import Hospital', 'mapped_id': self.facility.id}],
                    'shift': [{'source': 'IH 7a-7p', 'mapped_id': self.template.id}],
                    'user': [{'source': 'Unknown Clinician', 'mapped_id': OPEN_USER_VALUE}],
                },
            },
            content_type='application/json',
        )
        self.assertEqual(configured.status_code, 200, configured.content)
        preview = configured.json()['preview']
        self.assertFalse(preview['has_errors'])
        self.assertEqual(preview['counts']['assignments'], 0)
        self.assertEqual(preview['counts']['open_rows'], 1)

        applied = self.client.post(
            f'/api/support/schedule-import/{batch_id}/apply/',
            data={'replace_existing': False}, content_type='application/json',
        )
        self.assertEqual(applied.status_code, 200, applied.content)
        version = ScheduleVersion.objects.get(schedule_block__domain=self.domain)
        imported_run = OptimizerRun.objects.get(id=version.published_optimizer_run_id)
        instance = ScheduleShiftInstance.objects.get(
            schedule_version=version, date=date(2027, 2, 1), shift_template=self.template,
        )
        self.assertFalse(ScheduleShiftAssignment.objects.filter(
            optimizer_run=imported_run, shift_instance=instance,
        ).exists())
        self.assertEqual(instance.status, ScheduleShiftInstance.Status.OPEN)
        self.assertTrue(instance.is_locked_open)
        self.assertIn(instance.id, imported_run.locked_open_shift_instance_ids)
        self.assertIn(
            instance.id,
            version.original_published_snapshot['locked_open_shift_instance_ids'],
        )

    def test_import_does_not_require_a_predefined_schedule_block(self):
        self.assertFalse(ScheduleBlock.objects.exists())
        parsed = self.parse_batch()
        self.assertIsNone(parsed['schedule_block_id'])
        self.assertEqual(parsed['schedule_block_name'], 'Feb 2027')
        self.configure_batch(parsed['id'])
        applied = self.client.post(
            f"/api/support/schedule-import/{parsed['id']}/apply/",
            data={'replace_existing': False}, content_type='application/json',
        )
        self.assertEqual(applied.status_code, 200, applied.content)
        block = ScheduleBlock.objects.get(domain=self.domain)
        self.assertEqual((block.start_date, block.end_date), (date(2027, 2, 1), date(2027, 2, 28)))

    def test_existing_publication_requires_explicit_replacement(self):
        parsed = self.parse_batch()
        self.configure_batch(parsed['id'])
        first = self.client.post(
            f"/api/support/schedule-import/{parsed['id']}/apply/",
            data={'replace_existing': False}, content_type='application/json',
        )
        self.assertEqual(first.status_code, 200, first.content)

        second_parsed = self.parse_batch()
        second = self.configure_batch(second_parsed['id'])
        self.assertTrue(second['preview']['replacement_required'])
        blocked = self.client.post(
            f"/api/support/schedule-import/{second_parsed['id']}/apply/",
            data={'replace_existing': False}, content_type='application/json',
        )
        self.assertEqual(blocked.status_code, 409)
        applied = self.client.post(
            f"/api/support/schedule-import/{second_parsed['id']}/apply/",
            data={'replace_existing': True}, content_type='application/json',
        )
        self.assertEqual(applied.status_code, 200, applied.content)
        self.assertEqual(OptimizerRun.objects.filter(run_kind='IMPORTED').count(), 2)
