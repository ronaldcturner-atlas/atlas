import uuid
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from apps.domains.models import Domain
from apps.domains.permissions import has_permission
from .models import BetaApproval, DomainNotificationSettings, NotificationAudit, NotificationControl, NotificationEvent, NotificationMessage
from .policy import can_manage, control, eligible, is_owner, live_runtime
from .rendering import render
from .service import materialize, record_event, suppress_pending


def domains_for(user):
    return [d for d in Domain.objects.select_related('region__organization').filter(active=True) if can_manage(user, d)]


def audit(request, action, details, domain=None):
    NotificationAudit.objects.create(actor=request.user, domain=domain, action=action, details=details)


def message_payload(message):
    return {'id': str(message.pk), 'kind': message.event.kind, 'email': message.email,
        'status': message.status, 'reason': message.reason, 'created_at': message.created_at,
        'attempt_count': message.attempt_count, 'reviewed_at': message.reviewed_at,
        'notify': message.event.notify, 'urgent': message.event.urgent, 'identity': message.identity_snapshot,
        'attempts': list(message.attempts.values('number', 'outcome', 'reason', 'created_at'))}


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def settings_view(request):
    owner = is_owner(request.user)
    if request.method == 'PATCH':
        if not owner:
            return Response({'detail': 'Only the explicitly designated notification owner may change global controls.'}, status=403)
        allowed = {'mode', 'product_name', 'sender_name', 'sender_email', 'application_url', 'beta_label', 'logo_url', 'support_url', 'footer_text'}
        if set(request.data) - allowed:
            return Response({'detail': 'Unknown notification setting.'}, status=400)
        if request.data.get('mode') == 'ALL' and not settings.ATLAS_EMAIL_ALL_USERS_APPROVED:
            return Response({'detail': 'All eligible users requires explicit deployment approval.'}, status=403)
        with transaction.atomic():
            config, _ = NotificationControl.objects.get_or_create(pk=1)
            config = NotificationControl.objects.select_for_update().get(pk=1)
            previous = {key: getattr(config, key) for key in request.data}
            if config.mode == 'OFF' and request.data.get('mode', 'OFF') != 'OFF':
                config.activated_at = timezone.now()
            for key, value in request.data.items():
                setattr(config, key, value)
            try:
                config.full_clean()
            except ValidationError as exc:
                return Response(exc.message_dict, status=400)
            config.save()
            if config.mode == 'OFF':
                suppress_pending()
            audit(request, 'settings.changed', {'before': previous, 'after': dict(request.data)})
    config = control()
    manageable = domains_for(request.user)
    return Response({'can_manage_global': owner, 'can_manage': owner or bool(manageable),
        'live_runtime': live_runtime(), 'environment_enabled': settings.ATLAS_EMAIL_ENABLED,
        'effective_status': 'Local: real email prohibited' if not live_runtime() else ('Delivery Off' if not settings.ATLAS_EMAIL_ENABLED or config.mode == 'OFF' else config.get_mode_display()),
        'mode': config.mode, 'product_name': config.product_name, 'sender_name': config.sender_name,
        'sender_email': config.sender_email, 'application_url': config.application_url,
        'beta_label': config.beta_label, 'logo_url': config.logo_url, 'support_url': config.support_url, 'footer_text': config.footer_text,
        'domains': [{'id': d.pk, 'name': f'{d.region.name} / {d.name}'} for d in manageable],
        'required_categories': ['Trade proposals for your shift', 'Trade and pickup outcomes', 'Published assignment changes when the scheduler selects Send', 'Schedule request windows and reminders', 'Authorized Urgent shift changes'],
        'all_users_approved': settings.ATLAS_EMAIL_ALL_USERS_APPROVED})


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def allowlist(request):
    if not is_owner(request.user):
        return Response({'detail': 'Global notification-owner permission required.'}, status=403)
    if request.method == 'POST':
        user = get_object_or_404(get_user_model(), pk=request.data.get('user_id'), is_active=True)
        if request.data.get('active', True) and request.data.get('email', '').strip().casefold() != user.email.strip().casefold():
            return Response({'detail': 'Approve the exact current address of the selected account.'}, status=400)
        if type(request.data.get('active', True)) is not bool:
            return Response({'detail': 'Active must be true or false.'}, status=400)
        with transaction.atomic():
            old = BetaApproval.objects.filter(user=user).values('email', 'active').first()
            item, _ = BetaApproval.objects.update_or_create(user=user, defaults={
                'email': user.email.strip(), 'active': request.data.get('active', True), 'approved_by': request.user})
            if not item.active:
                NotificationMessage.objects.filter(recipient=user, status__in=['PENDING', 'SENDING']).update(status='SUPPRESSED', reason='beta_approval_revoked')
            audit(request, 'allowlist.changed', {'user': user.pk, 'before': old, 'email': item.email, 'active': item.active})
    return Response(list(BetaApproval.objects.values('user_id', 'email', 'active', 'approved_at')))


@api_view(['GET', 'PATCH'])
@permission_classes([IsAuthenticated])
def domain_settings(request, domain_id):
    domain = get_object_or_404(Domain.objects.select_related('region__organization'), pk=domain_id)
    if not can_manage(request.user, domain):
        return Response({'detail': 'Notification permission required in this Domain.'}, status=403)
    candidates = [u for u in get_user_model().objects.filter(is_active=True) if eligible(u, domain) and has_permission(u, 'approve_pickups_trades', domain=domain)]
    with transaction.atomic():
        config, _ = DomainNotificationSettings.objects.get_or_create(domain=domain)
        if request.method == 'PATCH':
            try:
                zone = request.data.get('timezone', config.timezone)
                ZoneInfo(zone)
                ids = request.data.get('approver_ids', list(config.approvers.values_list('pk', flat=True)))
                if not isinstance(ids, list) or not set(ids).issubset({u.pk for u in candidates}):
                    raise ValueError()
            except (ValueError, TypeError, ZoneInfoNotFoundError):
                return Response({'detail': 'Choose an IANA timezone and eligible approval recipients.'}, status=400)
            previous = {'timezone': config.timezone, 'approver_ids': list(config.approvers.values_list('pk', flat=True))}
            config.timezone = zone
            config.save()
            config.approvers.set(ids)
            from apps.scheduling.models import ShiftTrade
            pending_ids = ShiftTrade.objects.filter(domain=domain, status='PENDING_SCHEDULER').values('pk')
            for event in NotificationEvent.objects.select_for_update().filter(domain=domain, kind='approval_requested', source_id__in=pending_ids):
                updated_ids = sorted(set(event.recipient_ids) | set(ids))
                if updated_ids != event.recipient_ids:
                    event.recipient_ids, event.materialized_at = updated_ids, None
                    event.save(update_fields=['recipient_ids', 'materialized_at'])
            audit(request, 'domain.changed', {'before': previous, 'after': {'timezone': zone, 'approver_ids': ids}}, domain)
    return Response({'timezone': config.timezone, 'approver_ids': list(config.approvers.values_list('pk', flat=True)),
        'candidates': [{'id': u.pk, 'name': u.get_full_name() or u.username} for u in candidates]})


def visible_messages(user):
    qs = NotificationMessage.objects.select_related('event', 'recipient').prefetch_related('attempts')
    if is_owner(user):
        return qs
    return qs.filter(event__domain__in=domains_for(user))


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def history(request):
    qs = visible_messages(request.user)
    if request.query_params.get('failed') == 'true':
        qs = qs.filter(status='FAILED', reviewed_at=None)
    return Response([message_payload(m) for m in qs.order_by('-created_at')[:200]])


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def review(request, message_id):
    message = get_object_or_404(visible_messages(request.user), pk=message_id, status='FAILED')
    if not message.reviewed_at:
        message.reviewed_at, message.reviewed_by = timezone.now(), request.user
        message.save(update_fields=['reviewed_at', 'reviewed_by', 'updated_at'])
        audit(request, 'failure.reviewed', {'message': str(message.pk)}, message.event.domain)
    return Response(message_payload(message))


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def test_message(request):
    if not is_owner(request.user):
        return Response({'detail': 'Global notification-owner permission required.'}, status=403)
    user = get_object_or_404(get_user_model(), pk=request.data.get('user_id'), is_active=True)
    if not BetaApproval.objects.filter(user=user, email__iexact=user.email, active=True).exists():
        return Response({'detail': 'The exact recipient must be explicitly beta-approved, including for tests.'}, status=403)
    action = request.data.get('action', 'preview')
    if action not in ('preview', 'simulate', 'send'):
        return Response({'detail': 'Choose preview, simulate, or send.'}, status=400)
    from .models import NotificationEvent
    event = NotificationEvent(kind='test', payload={'title': 'Notification test', 'description': 'This is a beta notification test. No schedule or request was changed.', 'path': '/'}, expires_at=timezone.now() + timedelta(hours=24))
    message = NotificationMessage(event=event, recipient=user, email=user.email)
    preview = render(message)
    if action == 'preview':
        return Response(preview)
    if action == 'send' and not live_runtime():
        return Response({'detail': 'Local Atlas cannot send real email. Use simulation.'}, status=403)
    with transaction.atomic():
        event = record_event(key=f'test/{uuid.uuid4()}', kind='test', domain=None, recipients=[user.pk], payload=event.payload, actor=request.user)
        materialize(event)
        message = event.messages.get()
        if action == 'simulate':
            message.status = 'SIMULATED'
            message.reason = 'no_provider_contact'
            message.save(update_fields=['status', 'reason', 'updated_at'])
        audit(request, f'test.{action}', {'message': str(message.pk), 'recipient': user.pk})
    return Response({'preview': preview, 'message': message_payload(message)})



@api_view(['GET'])
@permission_classes([IsAuthenticated])
def audit_history(request):
    qs = NotificationAudit.objects.all()
    if not is_owner(request.user):
        qs = qs.filter(domain__in=domains_for(request.user))
    return Response(list(qs.order_by('-created_at').values('id', 'actor_id', 'domain_id', 'action', 'details', 'created_at')[:200]))
