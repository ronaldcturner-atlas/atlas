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
from django.test import SimpleTestCase, TestCase, override_settings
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

class ApprovedTemplateTests(TestCase):
    setUp = WorkflowNotificationTests.setUp

    def test_pickup_approval_copy_and_recipient_paths(self):
        from apps.scheduling.models import ShiftPosting, ShiftTradePolicy
        from .events import collect_trades
        from .rendering import render
        f = self.f
        ShiftPosting.objects.create(assignment=f.assignment, posted_by=f.owner_user, mode="PICKUP")
        ShiftTradePolicy.objects.update_or_create(pk=1, defaults={"require_scheduler_approval": True})
        self.client.force_authenticate(f.requester_user)
        response = self.client.post("/api/shift-trades/", {"target_assignment_id": f.assignment.pk}, format="json")
        self.client.force_authenticate(f.scheduler_user)
        self.assertEqual(self.client.post(f"/api/shift-trades/{response.json()['id']}/approve/", {}, format="json").status_code, 200)
        collect_trades()
        event = NotificationEvent.objects.get(kind="trade_approved_assignment_changed")
        materialize(event)
        incoming = render(event.messages.get(recipient=f.requester_user))
        outgoing = render(event.messages.get(recipient=f.owner_user))
        self.assertIn("Pickup approved — shift added to your schedule", incoming["subject"])
        self.assertIn("Pickup approved — shift removed from your schedule", outgoing["subject"])
        self.assertIn("You are now assigned to", incoming["text"])
        self.assertNotIn("You are no longer assigned to", incoming["text"])
        self.assertIn("You are no longer assigned to", outgoing["text"])
        self.assertIn("schedule=mine", incoming["text"])
        self.assertIn("View your schedule</a>", incoming["html"])

    def test_assignment_transfer_copy_is_personal_and_escaped(self):
        from .rendering import render
        f = self.f
        f.facility.name = "<script>Hospital</script>"
        f.facility.save()
        self.client.force_authenticate(f.scheduler_user)
        response = self.client.post(f"/api/schedule-assignments/{f.assignment.pk}/reassign/",
            {"physician_id": f.requester.pk, "notify": True, "urgent": True}, format="json")
        self.assertEqual(response.status_code, 200)
        event = NotificationEvent.objects.get(kind="assignment_changed")
        materialize(event)
        incoming = render(event.messages.get(recipient=f.requester_user))
        outgoing = render(event.messages.get(recipient=f.owner_user))
        self.assertIn("URGENT - ATLAS: Published assignment changed — shift added", incoming["subject"])
        self.assertIn("You are now assigned to", incoming["text"])
        self.assertNotIn("You are no longer assigned to", incoming["text"])
        self.assertIn("You are no longer assigned to", outgoing["text"])
        self.assertIn("&lt;script&gt;", incoming["html"])
        self.assertNotIn("<script>", incoming["html"])
        self.assertIn("View your updated shift</a>", incoming["html"])

    def test_natural_window_closure_never_creates_a_closure_event(self):
        from .events import collect_windows
        from .models import RequestWindowState
        f = self.f
        now = timezone.now()
        f.block.build_status = "BUILD"
        f.block.request_open_datetime = now - timedelta(days=2)
        f.block.request_close_datetime = now + timedelta(days=4)
        f.block.save()
        collect_windows(now=now)
        collect_windows(now=f.block.request_close_datetime + timedelta(seconds=1))
        self.assertTrue(RequestWindowState.objects.get(block=f.block).closed)
        self.assertFalse(NotificationEvent.objects.filter(kind="requests_closed").exists())
        self.assertFalse(NotificationEvent.objects.filter(kind="request_deadline_changed").exists())

    def test_request_reminders_have_approved_subjects_and_block_links(self):
        from .events import collect_windows
        f = self.f
        now = timezone.now()
        f.block.build_status = "BUILD"
        f.block.request_open_datetime = now - timedelta(days=2)
        f.block.request_close_datetime = now + timedelta(days=3)
        f.block.save()
        collect_windows(now=now)
        event = NotificationEvent.objects.get(kind="requests_reminder")
        self.assertIn("Schedule requests close in 3 days", event.payload["content"]["subject"])
        self.assertEqual(event.payload["content"]["path"], f"/schedule-blocks/{f.block.pk}/requests")
        collect_windows(now=f.block.request_close_datetime - timedelta(days=1))
        self.assertTrue(NotificationEvent.objects.filter(
            kind="requests_reminder", payload__content__subject__icontains="close tomorrow").exists())

    def test_linked_personal_request_keeps_the_existing_access_filter(self):
        from apps.scheduling.models import ShiftTrade
        f = self.f
        trade = ShiftTrade.objects.create(domain=f.domain, offered_assignment=f.assignment,
            requester=f.requester, recipient=f.owner, trade_type="PICKUP", status="PENDING_SCHEDULER")
        self.client.force_authenticate(f.requester_user)
        response = self.client.get(f"/api/shift-trades/?trade_id={trade.pk}")
        self.assertEqual([item["id"] for item in response.json()], [trade.pk])
        self.client.force_authenticate(f.scheduler_user)
        self.assertEqual(self.client.get(f"/api/shift-trades/?trade_id={trade.pk}").json(), [])
        self.assertEqual(self.client.get("/api/shift-trades/?trade_id=invalid").status_code, 400)

    def test_legacy_closed_events_are_suppressed_before_provider_access(self):
        event = record_event(key="legacy/closed", kind="requests_closed", domain=self.f.domain,
            recipients=[self.f.owner_user.pk], payload={"title": "Requests closed"})
        materialize(event)
        message = event.messages.get()
        self.assertEqual(message.status, "SUPPRESSED")
        self.assertEqual(message.reason, "notification_type_retired")

class TradeTemplateCopyTests(SimpleTestCase):
    def setUp(self):
        from types import SimpleNamespace as Row
        from datetime import date, datetime
        from zoneinfo import ZoneInfo
        def instance(day, hour, key):
            return Row(pk=key, date=date(2026, 12, day), facility=Row(name="Harbor Hospital", timezone="America/New_York"),
                schedule_version=Row(domain_id=7), schedule_block_id=9,
                start_datetime=datetime(2026, 12, day, hour, tzinfo=ZoneInfo("America/New_York")),
                end_datetime=datetime(2026, 12, day, hour+8, tzinfo=ZoneInfo("America/New_York")))
        self.trade = Row(pk=33, trade_type="TRADE", status="PENDING_RECIPIENT", reviewed_at=None,
            requester=Row(user_id=1, display_name="Dr. Jordan Lee"), recipient=Row(user_id=2, display_name="Dr. Taylor Morgan"),
            recipient_id=2, offered_assignment_id=20, requested_assignment_id=21, open_shift_instance_id=None,
            open_shift_instance=None, offered_assignment=Row(shift_instance=instance(8,7,20)),
            requested_assignment=Row(shift_instance=instance(10,15,21)))

    def test_proposal_identifies_target_and_offered_shifts(self):
        from .templates import trade_content
        item = trade_content(self.trade)["2"]
        self.assertEqual(item["subject"], "Trade proposed for your shift")
        self.assertIn("Dr. Jordan Lee proposed a trade for your shift.", item["body"])
        self.assertIn("Tuesday, December 8, 2026", item["body"])
        self.assertIn("Thursday, December 10, 2026", item["body"])
        self.assertIn("trade_id=33", item["path"])

    def test_approval_and_scheduler_denial_have_correct_destinations(self):
        from .templates import trade_content
        self.trade.status = "PENDING_SCHEDULER"
        item = trade_content(self.trade)
        self.assertEqual(item["button"], "Review trade")
        self.assertEqual(item["path"], "/schedule-blocks/9/approvals?trade_id=33")
        self.trade.status = "DECLINED"
        self.trade.reviewed_at = timezone.now()
        self.assertEqual(trade_content(self.trade)["subject"], "Trade denied by the scheduler")
        self.trade.reviewed_at = None
        self.assertEqual(trade_content(self.trade)["subject"], "Your trade proposal was declined")

    def test_approved_trade_has_inverse_assignment_descriptions(self):
        from .templates import trade_content
        self.trade.status = "APPROVED"
        items = trade_content(self.trade)
        self.assertIn("Tuesday, December 8", items["1"]["body"].split("You are no longer assigned to")[0])
        self.assertIn("Thursday, December 10", items["2"]["body"].split("You are no longer assigned to")[0])
        self.assertIn("date=2026-12-08", items["1"]["path"])
        self.assertIn("date=2026-12-10", items["2"]["path"])

    def test_urgent_time_change_shows_both_times(self):
        from .templates import assignment_content, shift_snapshot
        row = {**shift_snapshot(self.trade.offered_assignment.shift_instance), "user": 1, "name": "Dr. Jordan Lee"}
        changed = {**row, "start": "2026-12-08T06:00:00-05:00", "end": "2026-12-08T14:00:00-05:00"}
        item = assignment_content({"20": row}, {"20": changed}, [1], True)["1"]
        self.assertEqual(item["subject"], "Your published shift time has changed")
        self.assertIn("6:00 AM", item["body"])
        self.assertIn("7:00 AM", item["body"])
        self.assertIn("Previous shift time", item["body"])
