from io import BytesIO

from django.contrib.auth.models import Permission, User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from openpyxl import load_workbook

from apps.domains.models import Domain, DomainMembership, Organization, OrganizationMembership, Region, RoleTemplate
from apps.facilities.models import Facility
from apps.scheduling.serializers import ContractSerializer

from .models import Physician, UserOnboardingImport
from .onboarding import build_template, domain_header


class UserOnboardingImportTests(TestCase):
    def setUp(self):
        self.support = User.objects.create_user('support@example.com', password='support-test-password')
        self.support.user_permissions.add(Permission.objects.get(codename='import_user_onboarding'))
        self.organization = Organization.objects.create(name='Onboarding Organization')
        self.region = Region.objects.create(organization=self.organization, name='Main Region')
        self.physician_domain = Domain.objects.create(region=self.region, name='Physician')
        self.app_domain = Domain.objects.create(region=self.region, name='APP')
        for system_key, name in [('view_only', 'View Only'), ('staff_physician', 'Staff Physician')]:
            RoleTemplate.objects.create(region=self.region, name=name, system_key=system_key)
        self.client.force_login(self.support)

    def workbook(self, rows):
        workbook = load_workbook(BytesIO(build_template(self.organization)))
        worksheet = workbook['Users']
        for row in rows:
            worksheet.append(row)
        output = BytesIO(); workbook.save(output)
        return SimpleUploadedFile(
            'onboarding.xlsx', output.getvalue(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )

    def test_support_can_create_organization_without_access_or_notification(self):
        response = self.client.post(
            '/api/support/org-setup/organizations/',
            data={
                'name': 'New Atlas Organization',
                'setup_contact_email': 'future.admin@example.com',
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201, response.content)
        organization = Organization.objects.get(name='New Atlas Organization')
        self.assertEqual(organization.setup_contact_email, 'future.admin@example.com')
        self.assertFalse(OrganizationMembership.objects.filter(organization=organization).exists())
        region = organization.regions.get(name='New Atlas Organization')
        self.assertTrue(region.domains.filter(name='Physician').exists())
        self.assertTrue(RoleTemplate.objects.filter(region=region, system_key='view_only').exists())
        self.assertTrue(RoleTemplate.objects.filter(region=region, system_key='staff_physician').exists())
        audit = organization.audit_events.get(action='organization_created_by_atlas_support')
        self.assertFalse(audit.details['access_granted'])
        self.assertFalse(audit.details['notification_sent'])

    def test_support_import_creates_pending_user_without_password_or_email(self):
        upload = self.workbook([[
            'Jane', 'Example', 'Example', 'JANE@example.com', '(843) 555-1212', '0007',
            'Clinically active', 'View only',
        ]])
        validated = self.client.post(
            '/api/support/user-onboarding/validate/',
            {'organization_id': self.organization.id, 'file': upload},
        )
        self.assertEqual(validated.status_code, 201)
        payload = validated.json()
        self.assertFalse(payload['preview']['has_errors'])
        applied = self.client.post(
            f"/api/support/user-onboarding/{payload['id']}/apply/",
            data={'acknowledge_warnings': True},
            content_type='application/json',
        )
        self.assertEqual(applied.status_code, 200, applied.content)
        user = User.objects.get(email='jane@example.com')
        self.assertFalse(user.is_active)
        self.assertFalse(user.has_usable_password())
        self.assertFalse(user.physician.active)
        membership = OrganizationMembership.objects.get(organization=self.organization, user=user)
        self.assertEqual(membership.display_name, 'Example')
        self.assertEqual(membership.organization_user_id, '0007')
        self.assertEqual(membership.onboarding_status, 'pending_setup')
        clinical = DomainMembership.objects.get(domain=self.app_domain, user=user)
        self.assertFalse(clinical.clinically_active)
        self.assertTrue(clinical.clinical_activation_requested)
        view_only = DomainMembership.objects.get(domain=self.physician_domain, user=user)
        self.assertFalse(view_only.clinically_active)
        self.assertEqual(view_only.role_template.system_key, 'view_only')

    def test_exact_global_email_reuses_account_and_preserves_other_organization_access(self):
        existing = User.objects.create_user(
            'shared@example.com', email='shared@example.com', password='existing-password',
            first_name='Established', last_name='Person',
        )
        Physician.objects.create(user=existing, display_name='Person')
        other_org = Organization.objects.create(name='Other Organization')
        other_region = Region.objects.create(organization=other_org, name='Other Region')
        other_domain = Domain.objects.create(region=other_region, name='Physician')
        OrganizationMembership.objects.create(organization=other_org, user=existing, is_org_admin=True)
        DomainMembership.objects.create(domain=other_domain, user=existing, role='org_admin', clinically_active=True)
        upload = self.workbook([[
            'Different', 'Name', 'Local Display', 'SHARED@example.com', '', '',
            'View only', '',
        ]])
        validated = self.client.post('/api/support/user-onboarding/validate/', {'organization_id': self.organization.id, 'file': upload})
        payload = validated.json()
        self.assertEqual(payload['preview']['counts']['add_existing_account'], 1)
        applied = self.client.post(
            f"/api/support/user-onboarding/{payload['id']}/apply/",
            data={'acknowledge_warnings': True}, content_type='application/json',
        )
        self.assertEqual(applied.status_code, 200)
        self.assertEqual(User.objects.filter(email='shared@example.com').count(), 1)
        existing.refresh_from_db()
        self.assertEqual(existing.first_name, 'Established')
        self.assertTrue(OrganizationMembership.objects.get(organization=other_org, user=existing).is_org_admin)
        self.assertFalse(OrganizationMembership.objects.get(organization=self.organization, user=existing).is_org_admin)

    def test_blocking_validation_is_atomic(self):
        upload = self.workbook([[
            'Invalid', 'Clinical', 'Clinical', 'invalid@example.com', '', '',
            'Clinically active', 'Clinically active',
        ]])
        validated = self.client.post('/api/support/user-onboarding/validate/', {'organization_id': self.organization.id, 'file': upload})
        payload = validated.json()
        self.assertTrue(payload['preview']['has_errors'])
        applied = self.client.post(
            f"/api/support/user-onboarding/{payload['id']}/apply/",
            data={'acknowledge_warnings': True}, content_type='application/json',
        )
        self.assertEqual(applied.status_code, 409)
        self.assertFalse(User.objects.filter(email='invalid@example.com').exists())
        self.assertEqual(UserOnboardingImport.objects.get(id=payload['id']).status, 'validated')

    def test_contract_assignment_activates_ready_requested_clinical_access(self):
        user = User.objects.create_user(
            'ready@example.com', email='ready@example.com', password='ready-password',
        )
        physician = Physician.objects.create(user=user, display_name='Ready', active=True)
        OrganizationMembership.objects.create(organization=self.organization, user=user)
        membership = DomainMembership.objects.create(
            domain=self.physician_domain,
            user=user,
            role='staff_physician',
            role_template=RoleTemplate.objects.get(region=self.region, system_key='staff_physician'),
            clinically_active=False,
            clinical_activation_requested=True,
        )
        facility = Facility.objects.create(
            region=self.region,
            name='Ready Facility',
            short_name='Ready',
        )
        serializer = ContractSerializer(data={
            'domain': self.physician_domain.id,
            'name': 'Ready Contract',
            'facility_ids': [facility.id],
            'assigned_user_ids': [physician.id],
        })
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        membership.refresh_from_db()
        self.assertTrue(membership.clinically_active)
        self.assertFalse(membership.clinical_activation_requested)
