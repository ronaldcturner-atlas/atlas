from datetime import timedelta
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from .models import NotificationAttempt, NotificationEvent, NotificationMessage
from .policy import blocked, control
from .rendering import render
from .service import materialize
from .transport import DeliveryError, send

RETRY_DELAYS = [60, 300, 900, 3600, 14400]


def process_one(*, simulate=False):
    now = timezone.now()
    with transaction.atomic():
        message = (NotificationMessage.objects.select_for_update(skip_locked=True, of=('self',))
            .filter(Q(status='PENDING', next_attempt_at__lte=now) | Q(status='SENDING', lease_until__lt=now))
            .select_related('event__domain__region__organization', 'recipient').order_by('created_at').first())
        if not message:
            return False
        reason = blocked(message)
        if reason:
            message.status, message.reason = 'SUPPRESSED', reason
            message.save(update_fields=['status', 'reason', 'updated_at'])
            return True
        if message.attempt_count and now - message.created_at >= timedelta(hours=23):
            message.status, message.reason = 'FAILED', 'provider_reconciliation_required'
            message.save(update_fields=['status', 'reason', 'updated_at'])
            return True
        if simulate:
            message.status, message.reason = 'SIMULATED', 'no_provider_contact'
            message.save(update_fields=['status', 'reason', 'updated_at'])
            return True
        config = control()
        if not config.application_url.startswith('https://'):
            message.status, message.reason = 'FAILED', 'application_url_not_configured'
            message.save(update_fields=['status', 'reason', 'updated_at'])
            return True
        current_payload = render(message)
        if message.delivery_payload and message.delivery_payload != current_payload:
            message.status, message.reason = 'SUPPRESSED', 'sending_identity_changed'
            message.save(update_fields=['status', 'reason', 'updated_at'])
            return True
        if not message.delivery_payload:
            message.delivery_payload = current_payload
            message.identity_snapshot = {'from': current_payload['from'], 'subject': current_payload['subject'],
                'product_name': config.product_name, 'application_url': config.application_url,
                'template_version': 2 if message.event.payload.get('content') or message.event.payload.get('recipient_content') else 1}
        # Immutable payload + stable key cover ambiguous acceptance and worker crashes.
        message.status, message.lease_until = 'SENDING', now + timedelta(minutes=2)
        message.attempt_count += 1
        message.save(update_fields=['status', 'lease_until', 'attempt_count', 'delivery_payload', 'identity_snapshot', 'updated_at'])
    message.refresh_from_db()
    if message.status != 'SENDING':
        return True
    reason = blocked(message)
    if reason:
        message.status, message.reason = 'SUPPRESSED', reason
    else:
        try:
            message.provider_id = send(message.delivery_payload, message.pk)
            message.status, message.reason = 'SUBMITTED', ''
        except DeliveryError as exc:
            message.reason = exc.code
            if exc.retryable and message.attempt_count <= len(RETRY_DELAYS):
                message.status = 'PENDING'
                message.next_attempt_at = timezone.now() + timedelta(seconds=max(RETRY_DELAYS[message.attempt_count - 1], exc.retry_after))
            else:
                message.status = 'FAILED'
    message.lease_until = None
    if message.status != 'PENDING':
        message.delivery_payload = {}
    message.save(update_fields=['provider_id', 'status', 'reason', 'next_attempt_at', 'lease_until', 'delivery_payload', 'updated_at'])
    NotificationAttempt.objects.create(message=message, number=message.attempt_count, outcome=message.status, reason=message.reason)
    return True


def recover_events():
    from .models import AssignmentNotificationJournal
    from .service import record_event
    for journal in AssignmentNotificationJournal.objects.filter(recovered_at=None).order_by('captured_at')[:100]:
        record_event(key=f'assignment/{journal.key}', kind='assignment_changed', domain=journal.domain,
            recipients=journal.recipients, payload=journal.payload, actor=journal.actor,
            notify=journal.notify, urgent=journal.urgent, occurred_at=journal.captured_at, expires_at=journal.captured_at + timedelta(hours=24))
        AssignmentNotificationJournal.objects.filter(pk=journal.pk).update(recovered_at=timezone.now())
    for event in NotificationEvent.objects.filter(materialized_at=None).order_by('created_at')[:100]:
        materialize(event)
