import os
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone
from apps.domains.models import DomainMembership
from apps.domains.permissions import has_permission, is_org_admin
from .models import AddressSuppression, BetaApproval, NotificationControl


def control():
    return NotificationControl.objects.filter(pk=1).first() or NotificationControl()


def is_owner(user):
    return bool(user and user.is_authenticated and user.is_active
                and not getattr(user, '_atlas_test_access_active', False)
                and str(user.pk) in settings.ATLAS_NOTIFICATION_OWNER_IDS)


def can_manage(user, domain):
    return bool(not getattr(user, '_atlas_test_access_active', False) and (
        is_owner(user) or is_org_admin(user, domain.organization)
        or has_permission(user, 'manage_notification_settings', domain=domain)))


def live_runtime():
    # Development cannot become a sending environment by changing DB settings
    # or copying Railway variables. Development settings hard-disable transport.
    return bool(settings.ATLAS_EMAIL_LIVE_RUNTIME
                and os.environ.get('DJANGO_SETTINGS_MODULE') == 'config.settings.production'
                and os.environ.get('RAILWAY_ENVIRONMENT_NAME') == 'mobile-beta'
                and os.environ.get('RAILWAY_PROJECT_ID'))


def eligible(user, domain):
    if not user or not user.is_active:
        return False
    if domain is None:
        return True
    if not (domain.active and domain.region.active and domain.organization.active):
        return False
    return (is_org_admin(user, domain.organization) or DomainMembership.objects.filter(
        user=user, domain=domain, active=True).exists())


def blocked(message, *, now=None, check_runtime=True):
    event = message.event
    now = now or timezone.now()
    if event.kind == 'requests_closed':
        return 'notification_type_retired'
    if not event.notify:
        return 'scheduler_do_not_send'
    if event.expires_at <= now:
        return 'expired'
    user = message.recipient
    if not eligible(user, event.domain):
        return 'recipient_ineligible'
    if user.email.strip().casefold() != message.email.casefold():
        return 'address_changed'
    try:
        validate_email(message.email)
    except ValidationError:
        return 'invalid_address'
    if AddressSuppression.objects.filter(email__iexact=message.email).exists():
        return 'address_suppressed'
    if check_runtime and not live_runtime():
        return 'local_delivery_prohibited'
    if event.capture_reason:
        return event.capture_reason
    if not settings.ATLAS_EMAIL_ENABLED:
        return 'environment_off'
    config = control()
    if config.activated_at and event.occurred_at < config.activated_at:
        return 'before_activation'
    if config.mode == NotificationControl.Mode.OFF:
        return 'administrator_off'
    if config.mode == NotificationControl.Mode.BETA:
        if not BetaApproval.objects.filter(user=user, email__iexact=message.email, active=True).exists():
            return 'not_beta_approved'
    elif config.mode == NotificationControl.Mode.ALL:
        if not settings.ATLAS_EMAIL_ALL_USERS_APPROVED:
            return 'all_users_not_approved'
    else:
        return 'invalid_mode'
    if event.kind == 'assignment_changed':
        from .models import NotificationEvent
        ids = set(event.payload.get('assignment_ids', []))
        for newer in NotificationEvent.objects.filter(domain=event.domain, kind='assignment_changed',
                created_at__gt=event.created_at).iterator():
            if user.pk in newer.recipient_ids and ids.intersection(newer.payload.get('assignment_ids', [])):
                return 'superseded'
    if event.source_type == 'trade' and event.required_status:
        from apps.scheduling.models import ShiftTrade
        trade = ShiftTrade.objects.filter(pk=event.source_id).first()
        if not trade or trade.status != event.required_status:
            return 'request_resolved'
        if trade.open_shift_instance_id and not trade.open_shift_instance.is_locked_open:
            return 'request_resolved'
        if trade.open_shift_instance_id and trade.open_shift_instance.start_datetime <= now:
            return 'expired'
        for assignment in (trade.offered_assignment, trade.requested_assignment):
            if assignment and assignment.shift_instance.start_datetime <= now:
                return 'expired'
        if event.kind == 'approval_requested':
            from .models import DomainNotificationSettings
            if not DomainNotificationSettings.objects.filter(domain=event.domain, approvers=user).exists() or not has_permission(user, 'approve_pickups_trades', domain=event.domain):
                return 'no_longer_approver'
    if event.source_type in ('block_open', 'block_closed'):
        from apps.scheduling.models import ScheduleBlock
        block = ScheduleBlock.objects.filter(pk=event.source_id).first()
        from .events import request_users
        if not block or user.pk not in request_users(block):
            return 'recipient_ineligible'
        if event.source_type == 'block_closed' and block.request_open_datetime <= now < block.request_close_datetime:
            return 'window_reopened'
        if event.source_type == 'block_open' and (block.request_close_datetime <= now or block.build_status not in ('PRE_BUILD', 'BUILD')):
            return 'request_window_closed'
    return ''
