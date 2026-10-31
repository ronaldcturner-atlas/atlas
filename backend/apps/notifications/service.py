import logging
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from .models import NotificationEvent, NotificationMessage
from .policy import blocked, control

logger = logging.getLogger(__name__)


def record_event(*, key, kind, domain, recipients, payload, actor=None,
                 expires_at=None, notify=True, urgent=False, source_type='',
                 source_id=None, required_status='', occurred_at=None):
    config = control()
    capture_reason = 'environment_off' if not settings.ATLAS_EMAIL_ENABLED else ('administrator_off' if config.mode == 'OFF' else '')
    event, _ = NotificationEvent.objects.get_or_create(key=key, defaults={
        'kind': kind, 'domain': domain, 'actor': actor, 'capture_reason': capture_reason,
        'occurred_at': occurred_at or timezone.now(),
        'recipient_ids': sorted(set(recipients)), 'payload': payload,
        'expires_at': expires_at or timezone.now() + timedelta(hours=24),
        'notify': notify, 'urgent': urgent, 'source_type': source_type,
        'source_id': source_id, 'required_status': required_status,
    })
    return event


def materialize(event):
    # Independent savepoint keeps fan-out/provider concerns out of the primary action.
    try:
        with transaction.atomic():
            event = NotificationEvent.objects.select_for_update().get(pk=event.pk)
            if event.materialized_at:
                return
            for user in get_user_model().objects.filter(pk__in=event.recipient_ids):
                message, created = NotificationMessage.objects.get_or_create(event=event, recipient=user, defaults={
                    'email': user.email.strip(), 'next_attempt_at': timezone.now()})
                if not created:
                    continue
                reason = blocked(message)
                if reason:
                    message.status, message.reason = 'SUPPRESSED', reason
                    message.save(update_fields=['status', 'reason', 'updated_at'])
            event.materialized_at = timezone.now()
            event.processing_error = False
            event.save(update_fields=['materialized_at', 'processing_error'])
    except Exception:
        # Do not log exception text: provider/database errors can contain sensitive data.
        logger.error('notification_materialization_failed', extra={'event_id': str(event.pk)})
        NotificationEvent.objects.filter(pk=event.pk).update(processing_error=True)


def suppress_pending(reason='administrator_off'):
    NotificationEvent.objects.filter(materialized_at=None, capture_reason='').update(capture_reason=reason)
    return NotificationMessage.objects.filter(status__in=['PENDING', 'SENDING']).update(
        status='SUPPRESSED', reason=reason, lease_until=None, delivery_payload={})



def retention_cutoff():
    import calendar
    now = timezone.now()
    month = now.year * 12 + now.month - 1 - 6
    year, zero_month = divmod(month, 12)
    return now.replace(year=year, month=zero_month + 1,
        day=min(now.day, calendar.monthrange(year, zero_month + 1)[1]))
