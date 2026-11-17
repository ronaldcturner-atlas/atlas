import base64
import hashlib
import hmac
import json
import os
import time
from datetime import timedelta
from unittest.mock import patch
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from apps.domains.models import Domain, DomainMembership, OrganizationMembership
from .models import (AddressSuppression, BetaApproval, DomainNotificationSettings,
    NotificationAudit, NotificationControl, NotificationEvent, NotificationMessage, ProviderEvent)
from .policy import blocked, live_runtime
from .service import materialize, record_event
from .transport import DeliveryError, send
from .worker import process_one, recover_events


class NotificationTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user('tester', email='tester@example.com')
        self.other = get_user_model().objects.create_user('other', email='other@example.com')
        self.config, _ = NotificationControl.objects.update_or_create(pk=1, defaults={'mode': 'BETA', 'application_url': 'https://app.example.com'})
        self.domain = Domain.objects.create(name='Notification Domain')
        DomainMembership.objects.create(user=self.user, domain=self.domain, role='staff_physician')
        self.client.force_login(self.user)
        self.owner_override = override_settings(ATLAS_NOTIFICATION_OWNER_IDS=[str(self.user.pk)])
        self.owner_override.enable()
        self.addCleanup(self.owner_override.disable)

    def message(self, key='test', domain=True, required_status='', source_type='', source_id=None):
        event = record_event(key=key, kind='trade_proposed', domain=self.domain if domain else None,
            recipients=[self.user.pk], payload={'title': '<test>', 'description': 'No schedule changes.'},
            required_status=required_status, source_type=source_type, source_id=source_id)
        materialize(event)
        return event.messages.get()

    def approve(self):
        BetaApproval.objects.create(user=self.user, email=self.user.email)

    @patch('apps.notifications.transport.request.urlopen')
    @override_settings(ATLAS_EMAIL_ENABLED=True)
    def test_local_never_sends_even_with_allowlist_and_railway_variables(self, network):
        self.approve()
        with patch.dict(os.environ, {'RAILWAY_ENVIRONMENT_NAME': 'mobile-beta', 'RAILWAY_PROJECT_ID': 'fake', 'RESEND_API_KEY': 'fake'}):
            message = self.message()
            self.assertEqual(message.status, 'SUPPRESSED')
            self.assertEqual(message.reason, 'local_delivery_prohibited')
            with self.assertRaises(DeliveryError):
                send({}, 'key')
        network.assert_not_called()

    @patch('apps.notifications.policy.live_runtime', return_value=True)
    @override_settings(ATLAS_EMAIL_ENABLED=True)
    def test_allowlist_exact_address_and_off_independently_block(self, runtime):
        message = self.message()
        self.assertEqual(message.reason, 'not_beta_approved')
        self.approve()
        self.assertEqual(blocked(message), '')
        self.user.email = 'changed@example.com'
        self.user.save()
        message.recipient.refresh_from_db()
        self.assertEqual(blocked(message), 'address_changed')
        self.config.mode = 'OFF'; self.config.save()
        self.user.email = message.email; self.user.save(); message.recipient.refresh_from_db()
        self.assertEqual(blocked(message), 'administrator_off')

    @patch('apps.notifications.policy.live_runtime', return_value=True)
    def test_environment_off(self, runtime):
        self.approve()
        self.assertEqual(self.message().reason, 'environment_off')

    def test_duplicate_recovery_and_no_replay(self):
        first = self.message()
        again = self.message()
        recover_events()
        self.assertEqual(first.pk, again.pk)
        self.assertEqual(NotificationMessage.objects.count(), 1)
        self.assertFalse(process_one())

    def test_other_org_admin_cannot_become_global_owner(self):
        OrganizationMembership.objects.create(organization=self.domain.organization, user=self.other, is_org_admin=True)
        self.client.force_login(self.other)
        self.assertEqual(self.client.patch('/api/notifications/settings/', json.dumps({'mode': 'BETA'}), content_type='application/json').status_code, 403)
        self.assertEqual(self.client.get('/api/notifications/allowlist/').status_code, 403)

    def test_global_all_mode_requires_separate_approval(self):
        response = self.client.patch('/api/notifications/settings/', json.dumps({'mode': 'ALL'}), content_type='application/json')
        self.assertEqual(response.status_code, 403)

    def test_owner_changes_audited_and_off_suppresses_queued(self):
        message = self.message()
        message.status = 'PENDING'; message.save()
        response = self.client.patch('/api/notifications/settings/', json.dumps({'mode': 'OFF'}), content_type='application/json')
        self.assertEqual(response.status_code, 200)
        message.refresh_from_db()
        self.assertEqual(message.reason, 'administrator_off')
        self.assertTrue(NotificationAudit.objects.filter(action='settings.changed').exists())

    @patch('apps.notifications.transport.request.urlopen')
    def test_preview_and_simulation_never_contact_provider(self, network):
        self.approve()
        response = self.client.post('/api/notifications/test/', {'user_id': self.user.pk, 'action': 'preview'}, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Do not reply', response.json()['text'])
        self.assertIn('BETA TEST MESSAGE', response.json()['subject'])
        self.assertEqual(NotificationEvent.objects.count(), 0)
        response = self.client.post('/api/notifications/test/', {'user_id': self.user.pk, 'action': 'simulate'}, content_type='application/json')
        self.assertEqual(response.json()['message']['status'], 'SIMULATED')
        response = self.client.post('/api/notifications/test/', {'user_id': self.user.pk, 'action': 'send'}, content_type='application/json')
        self.assertEqual(response.status_code, 403)
        network.assert_not_called()

    def test_history_and_review_are_scope_protected(self):
        message = self.message()
        message.status = 'FAILED'; message.save()
        self.client.force_login(self.other)
        self.assertEqual(self.client.get('/api/notifications/history/').json(), [])
        self.assertEqual(self.client.post(f'/api/notifications/history/{message.pk}/review/').status_code, 404)
        self.client.force_login(self.user)
        self.assertEqual(self.client.post(f'/api/notifications/history/{message.pk}/review/').status_code, 200)
        message.refresh_from_db()
        self.assertEqual(message.status, 'FAILED')
        self.assertIsNotNone(message.reviewed_at)

    @override_settings(ATLAS_EMAIL_ENABLED=True)
    @patch('apps.notifications.policy.live_runtime', return_value=True)
    @patch('apps.notifications.worker.send', side_effect=DeliveryError('provider_http_429', True, 600))
    def test_retries_obey_provider_wait_and_keep_identity(self, transport, runtime):
        self.approve()
        message = self.message()
        self.assertEqual(message.status, 'PENDING')
        process_one()
        message.refresh_from_db()
        self.assertEqual(message.status, 'PENDING')
        self.assertEqual(message.attempt_count, 1)
        self.assertGreater(message.next_attempt_at, timezone.now() + timedelta(minutes=9))
        self.assertEqual(transport.call_args.args[1], message.pk)
        message.attempt_count = 5; message.next_attempt_at = timezone.now(); message.save()
        process_one(); message.refresh_from_db()
        self.assertEqual(message.status, 'FAILED')

    @override_settings(ATLAS_EMAIL_ENABLED=True)
    @patch('apps.notifications.policy.live_runtime', return_value=True)
    @patch('apps.notifications.worker.send', return_value='provider-id')
    def test_submission_is_not_delivery_and_revoke_before_retry(self, transport, runtime):
        self.approve(); message = self.message()
        process_one(); message.refresh_from_db()
        self.assertEqual(message.status, 'SUBMITTED')
        self.assertEqual(message.provider_id, 'provider-id')
        second = self.message('second')
        BetaApproval.objects.filter(user=self.user).update(active=False)
        process_one(); second.refresh_from_db()
        self.assertEqual(second.status, 'SUPPRESSED')
        self.assertEqual(transport.call_count, 1)

    def test_expiration_and_no_send_choice(self):
        message = self.message()
        message.event.expires_at = timezone.now() - timedelta(seconds=1); message.event.save()
        self.assertEqual(blocked(message), 'expired')
        message.event.notify = False
        self.assertEqual(blocked(message), 'scheduler_do_not_send')

    @patch('apps.notifications.webhooks.live_runtime', return_value=True)
    def test_signed_webhooks_deduplicate_and_suppress_complaints(self, runtime):
        message = self.message(); message.provider_id = 'email-123'; message.save()
        secret = b'signing-key'
        body = json.dumps({'type': 'email.complained', 'data': {'email_id': 'email-123'}}).encode()
        stamp = str(int(time.time())); event_id = 'evt-123'
        signed = base64.b64encode(hmac.new(secret, event_id.encode() + b'.' + stamp.encode() + b'.' + body, hashlib.sha256).digest()).decode()
        headers = {'HTTP_SVIX_ID': event_id, 'HTTP_SVIX_TIMESTAMP': stamp, 'HTTP_SVIX_SIGNATURE': 'v1,' + signed}
        with patch.dict(os.environ, {'RESEND_WEBHOOK_SECRET': 'whsec_' + base64.b64encode(secret).decode()}):
            for _ in range(2):
                self.assertEqual(self.client.post('/api/notifications/webhooks/resend/', body, content_type='application/json', **headers).status_code, 200)
            headers['HTTP_SVIX_SIGNATURE'] = 'v1,invalid'
            self.assertEqual(self.client.post('/api/notifications/webhooks/resend/', body, content_type='application/json', **headers).status_code, 401)
        self.assertEqual(ProviderEvent.objects.count(), 1)
        self.assertTrue(AddressSuppression.objects.filter(email=message.email).exists())

    def test_retention_leaves_address_suppression(self):
        message = self.message()
        NotificationEvent.objects.filter(pk=message.event_id).update(created_at=timezone.now() - timedelta(days=220), expires_at=timezone.now() - timedelta(days=219))
        AddressSuppression.objects.create(email=message.email, reason='complaint')
        call_command('purge_notification_history')
        self.assertFalse(NotificationEvent.objects.exists())
        self.assertTrue(AddressSuppression.objects.exists())



class WorkflowNotificationTests(TestCase):
    def setUp(self):
        from apps.scheduling.test_shift_trades import ShiftTradeApiTests
        self.fixture = ShiftTradeApiTests(methodName='runTest')
        self.fixture.setUp()
        self.f = self.fixture
        self.client = self.f.client
        NotificationControl.objects.update_or_create(
            pk=1,
            defaults={'mode': 'BETA', 'application_url': 'https://app.example.com'},
        )
        DomainNotificationSettings.objects.create(domain=self.f.domain, timezone='America/New_York').approvers.add(self.f.scheduler_user)

    def test_posted_pickup_denial_notifies_both_and_only_approver_gets_request(self):
        from apps.scheduling.models import ShiftPosting, ShiftTradePolicy
        from .events import collect_trades
        f = self.f
        ShiftPosting.objects.create(assignment=f.assignment, posted_by=f.owner_user, mode='PICKUP')
        ShiftTradePolicy.objects.update_or_create(pk=1, defaults={'require_scheduler_approval': True})
        self.client.force_authenticate(f.requester_user)
        response = self.client.post('/api/shift-trades/', {'target_assignment_id': f.assignment.pk}, format='json')
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json()['status'], 'PENDING_SCHEDULER')
        collect_trades()
        event = NotificationEvent.objects.get(kind='approval_requested')
        self.assertEqual(event.recipient_ids, [f.scheduler_user.pk])
        self.assertEqual(event.payload['path'], f'/schedule-blocks/{f.block.pk}/approvals')
        self.assertFalse(NotificationEvent.objects.filter(kind='trade_proposed').exists())
        self.client.force_authenticate(f.scheduler_user)
        denied = self.client.post(f"/api/shift-trades/{response.json()['id']}/reject/", {}, format='json')
        self.assertEqual(denied.status_code, 200)
        collect_trades()
        denied_event = NotificationEvent.objects.get(kind='pickup_denied')
        self.assertCountEqual(denied_event.recipient_ids, [f.owner_user.pk, f.requester_user.pk])
        self.assertEqual(denied_event.payload['path'], '/?trade_requests=open')
        f.assignment.refresh_from_db()
        self.assertEqual(f.assignment.physician_id, f.owner.pk)

    def test_open_pickup_awaits_scheduler_then_notifies_only_incoming_user(self):
        from apps.scheduling.models import ShiftTradePolicy
        from .events import collect_trades
        f = self.f
        ShiftTradePolicy.objects.update_or_create(pk=1, defaults={'require_scheduler_approval': True})
        self.client.force_authenticate(f.scheduler_user)
        self.assertEqual(self.client.post(f'/api/schedule-assignments/{f.assignment.pk}/open/', {'notify': False}, format='json').status_code, 200)
        self.client.force_authenticate(f.requester_user)
        response = self.client.post(f'/api/shift-instances/{f.assignment.shift_instance_id}/pickup/', {}, format='json')
        self.assertEqual(response.status_code, 202)
        collect_trades()
        approval_event = NotificationEvent.objects.get(kind='approval_requested')
        self.assertEqual(approval_event.recipient_ids, [f.scheduler_user.pk])
        self.assertEqual(approval_event.payload['path'], f'/schedule-blocks/{f.block.pk}/approvals')
        self.client.force_authenticate(f.scheduler_user)
        response = self.client.post(f"/api/shift-trades/{response.json()['id']}/approve/", {}, format='json')
        self.assertEqual(response.status_code, 200)
        collect_trades()
        approved_event = NotificationEvent.objects.get(kind='trade_approved_assignment_changed')
        self.assertEqual(approved_event.recipient_ids, [f.requester_user.pk])
        self.assertEqual(approved_event.payload['path'], '/?trade_requests=open')

    def test_scheduler_choice_required_and_urgent_is_explicit(self):
        f = self.f
        self.client.force_authenticate(f.scheduler_user)
        url = f'/api/schedule-assignments/{f.assignment.pk}/reassign/'
        response = self.client.post(url, {'physician_id': f.requester.pk}, format='json')
        self.assertEqual(response.status_code, 428)
        f.assignment.refresh_from_db()
        self.assertEqual(f.assignment.physician_id, f.owner.pk)
        response = self.client.post(url, {'physician_id': f.requester.pk, 'notify': True, 'urgent': True}, format='json')
        self.assertEqual(response.status_code, 200)
        event = NotificationEvent.objects.get(kind='assignment_changed')
        self.assertTrue(event.urgent)
        self.assertCountEqual(event.recipient_ids, [f.owner_user.pk, f.requester_user.pk])

    def test_primary_action_survives_event_failure_and_recovers_from_journal(self):
        f = self.f
        self.client.force_authenticate(f.scheduler_user)
        with patch('apps.notifications.capture.record_event', side_effect=RuntimeError('queue unavailable')):
            response = self.client.post(f'/api/schedule-assignments/{f.assignment.pk}/reassign/',
                {'physician_id': f.requester.pk, 'notify': False}, format='json')
        self.assertEqual(response.status_code, 200)
        f.assignment.refresh_from_db()
        self.assertEqual(f.assignment.physician_id, f.requester.pk)
        recover_events()
        self.assertEqual(NotificationEvent.objects.filter(kind='assignment_changed').count(), 1)
        self.assertEqual(NotificationMessage.objects.filter(reason='scheduler_do_not_send').count(), 2)
        recover_events()
        self.assertEqual(NotificationMessage.objects.count(), 2)

    def test_window_reopen_and_deadline_change_do_not_duplicate_opening(self):
        from .events import collect_windows
        from .models import RequestWindowState
        f = self.f
        now = timezone.now()
        f.block.build_status = 'BUILD'; f.block.published_at = None
        f.block.request_open_datetime = now - timedelta(days=2)
        f.block.request_close_datetime = now + timedelta(days=5)
        f.block.save()
        collect_windows(now=now)
        opening_count = NotificationEvent.objects.filter(kind='requests_open').count()
        self.assertEqual(opening_count, 2)
        collect_windows(now=now)
        self.assertEqual(NotificationEvent.objects.filter(kind='requests_open').count(), opening_count)
        f.block.request_close_datetime = now - timedelta(seconds=1); f.block.save()
        collect_windows(now=now)
        self.assertTrue(RequestWindowState.objects.get(block=f.block).closed)
        f.block.request_close_datetime = now + timedelta(days=4); f.block.save()
        collect_windows(now=now)
        self.assertEqual(NotificationEvent.objects.filter(kind='requests_open').count(), 4)
        self.assertEqual(NotificationEvent.objects.filter(payload__title='Requests reopened').count(), 2)


class ActivationSafetyTests(NotificationTests):
    def test_disabled_creation_cannot_be_replayed_after_enabling(self):
        message = self.message('disabled')
        self.approve()
        self.config.mode = 'BETA'; self.config.save()
        with override_settings(ATLAS_EMAIL_ENABLED=True), patch('apps.notifications.policy.live_runtime', return_value=True):
            self.assertEqual(blocked(message), 'environment_off')

    @override_settings(ATLAS_EMAIL_ENABLED=True)
    @patch('apps.notifications.policy.live_runtime', return_value=True)
    def test_activation_cutoff_blocks_old_events(self, runtime):
        self.approve(); message = self.message('old')
        self.config.activated_at = timezone.now(); self.config.save()
        self.assertEqual(blocked(message), 'before_activation')
