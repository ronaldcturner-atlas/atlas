from datetime import timedelta
from zoneinfo import ZoneInfo
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, CharField, Exists, OuterRef, Value
from django.db.models.functions import Cast, Concat
from django.utils import timezone
from apps.domains.models import DomainMembership
from apps.domains.permissions import has_permission
from apps.scheduling.models import ContractUserAssignment, ScheduleBlock, ShiftTrade
from .models import DomainNotificationSettings, NotificationControl, NotificationEvent, NotificationMessage, RequestWindowState
from .service import record_event
from .templates import trade_content, window_content


def approvers(domain):
    config = DomainNotificationSettings.objects.filter(domain=domain).first()
    if not config:
        return []
    return [u.pk for u in config.approvers.filter(is_active=True)
            if has_permission(u, 'approve_pickups_trades', domain=domain)]


def assignment_description(assignment):
    if not assignment:
        return ''
    instance = assignment.shift_instance
    zone = ZoneInfo(instance.facility.timezone)
    return (f'{instance.facility.name}: {instance.start_datetime.astimezone(zone):%Y-%m-%d %H:%M %Z}'
            f' to {instance.end_datetime.astimezone(zone):%Y-%m-%d %H:%M %Z}')


def trade_schedule_block_id(trade):
    if trade.open_shift_instance_id:
        return trade.open_shift_instance.schedule_block_id
    assignment = trade.offered_assignment or trade.requested_assignment
    return assignment.shift_instance.schedule_block_id if assignment else None


def collect_trades():
    config = NotificationControl.objects.filter(pk=1).first()
    if not config:
        return
    # Existing completed historical trades are never mailed on installation.
    from .service import retention_cutoff
    trades = ShiftTrade.objects.filter(updated_at__gte=max(config.created_at, retention_cutoff())).annotate(
        notification_key=Concat(Value('trade/'), Cast('pk', CharField()), Value('/'), F('status'))).annotate(
        already_recorded=Exists(NotificationEvent.objects.filter(key=OuterRef('notification_key')))).filter(already_recorded=False).select_related(
        'domain__region__organization', 'requester__user', 'recipient__user',
        'offered_assignment__shift_instance__facility',
        'offered_assignment__shift_instance__schedule_block',
        'requested_assignment__shift_instance__facility',
        'requested_assignment__shift_instance__schedule_block',
        'open_shift_instance__facility', 'open_shift_instance__schedule_block')
    for trade in trades.iterator(chunk_size=100):
        if trade.note == 'Direct scheduler/admin swap.' or not trade.domain_id:
            continue
        recipients = []
        kind = ''
        pending = False
        if trade.status == 'PENDING_RECIPIENT' and trade.trade_type == 'TRADE' and trade.recipient_id:
            recipients, kind, pending = [trade.recipient.user_id], 'trade_proposed', True
        elif trade.status == 'PENDING_SCHEDULER':
            recipients, kind, pending = approvers(trade.domain), 'approval_requested', True
        elif trade.status == 'APPROVED':
            recipients = [trade.requester.user_id] + ([trade.recipient.user_id] if trade.recipient_id else [])
            kind = 'trade_approved_assignment_changed'
        elif trade.status == 'DECLINED':
            recipients = [trade.requester.user_id]
            if trade.reviewed_at and trade.recipient_id:
                recipients.append(trade.recipient.user_id)
            kind = 'pickup_denied' if trade.trade_type == 'PICKUP' else 'trade_declined'
        if not kind:
            continue
        block_id = trade_schedule_block_id(trade)
        path = (
            f'/schedule-blocks/{block_id}/approvals'
            if trade.status == 'PENDING_SCHEDULER' and block_id
            else '/?trade_requests=open'
        )
        description = '\n'.join(filter(None, [
            assignment_description(trade.offered_assignment),
            assignment_description(trade.requested_assignment),
            'Assignments remain unchanged pending approval.' if pending else '',
        ]))
        if trade.open_shift_instance_id:
            instance = trade.open_shift_instance
            description += f'\n{instance.facility.name}: {instance.start_datetime.isoformat()} to {instance.end_datetime.isoformat()} ({instance.facility.timezone})'
        recipient_descriptions = {}
        if trade.status == 'APPROVED':
            target = assignment_description(trade.offered_assignment)
            offered = assignment_description(trade.requested_assignment)
            if trade.open_shift_instance_id and not target:
                instance = trade.open_shift_instance
                target = f'{instance.facility.name}: {instance.start_datetime.isoformat()} to {instance.end_datetime.isoformat()} ({instance.facility.timezone})'
            recipient_descriptions[str(trade.requester.user_id)] = ('You are now responsible for: ' + target + ('\nYou are no longer responsible for: ' + offered if offered else ''))
            if trade.recipient_id:
                recipient_descriptions[str(trade.recipient.user_id)] = ('You are no longer responsible for: ' + target + ('\nYou are now responsible for: ' + offered if offered else ''))
        title = kind.replace('_', ' ').capitalize()
        if trade.status == 'DECLINED' and trade.reviewed_at:
            title = ('Pickup' if trade.trade_type == 'PICKUP' else 'Trade') + ' denied by the scheduler'
        expires = trade.updated_at + timedelta(hours=24)
        if pending:
            starts = [a.shift_instance.start_datetime for a in (trade.offered_assignment, trade.requested_assignment) if a]
            if trade.open_shift_instance_id:
                starts.append(trade.open_shift_instance.start_datetime)
            if starts:
                expires = min(starts)
        has_target = trade.open_shift_instance_id or trade.offered_assignment_id
        copy = trade_content(trade) if has_target and (trade.trade_type == 'PICKUP' or trade.requested_assignment_id) else {}
        template_payload = {'content': copy} if trade.status == 'PENDING_SCHEDULER' or trade.status == 'DECLINED' else {'recipient_content': copy}
        record_event(key=f'trade/{trade.pk}/{trade.status}', kind=kind, domain=trade.domain,
            recipients=recipients, payload={'title': title, 'recipient_descriptions': recipient_descriptions,
            'description': description, 'path': path, **template_payload}, expires_at=expires,
            source_type='trade', source_id=trade.pk, required_status=trade.status if pending else '', occurred_at=trade.updated_at)


def request_users(block):
    users = get_user_model().objects.filter(is_active=True,
        physician__active=True, physician__contract_assignments__domain=block.domain,
        physician__contract_assignments__contract__active=True,
        domain_memberships__domain=block.domain, domain_memberships__active=True,
        domain_memberships__clinically_active=True).distinct()
    return [u.pk for u in users if has_permission(u, 'submit_own_requests', domain=block.domain)]


def collect_windows(*, now=None):
    now = now or timezone.now()
    if not NotificationControl.objects.filter(pk=1).exists():
        return
    for block in ScheduleBlock.objects.filter(build_status__in=['PRE_BUILD', 'BUILD', 'PREVIEW']).select_related('domain__region__organization'):
        with transaction.atomic():
            state, created = RequestWindowState.objects.select_for_update().get_or_create(block=block, defaults={
                'deadline': block.request_close_datetime, 'opening': block.request_open_datetime})
            is_open = block.build_status in ('PRE_BUILD', 'BUILD') and block.request_open_datetime <= now < block.request_close_datetime
            domain_config = DomainNotificationSettings.objects.filter(domain=block.domain).first()
            if not domain_config:
                continue  # No inferred request-window timezone; operator must configure it.
            zone = ZoneInfo(domain_config.timezone)
            deadline = block.request_close_datetime.astimezone(zone)
            recipients = request_users(block)
            title = None
            if not created and state.deadline != block.request_close_datetime:
                if state.closed and is_open:
                    state.generation += 1
                    state.closed = False
                    title = 'Requests reopened'
                elif state.was_open:
                    title = 'Request deadline changed' if is_open else 'Request deadline changed - requests closed'
                if title and title != 'Requests reopened':
                    record_event(key=f'window/{block.pk}/{state.generation}/deadline/{block.request_close_datetime.isoformat()}',
                        kind='request_deadline_changed', domain=block.domain, recipients=recipients, source_type='block_open' if is_open else 'block_closed', source_id=block.pk,
                        expires_at=(block.request_close_datetime if is_open else now + timedelta(hours=24)),
                        payload={'title': title, 'description': f'{block.generated_name}. Previous deadline: {state.deadline.astimezone(zone):%Y-%m-%d %H:%M %Z}. New deadline: {deadline:%Y-%m-%d %H:%M %Z}.', 'path': f'/schedule-blocks/{block.pk}/requests'})
            if is_open:
                state.was_open = True
                for user_id in recipients:
                    record_event(key=f'window/{block.pk}/{state.generation}/open/{user_id}', kind='requests_open',
                        domain=block.domain, recipients=[user_id], source_type='block_open', source_id=block.pk,
                        expires_at=block.request_close_datetime,
                        payload={'title': 'Requests reopened' if state.generation > 1 else 'Requests are open',
                            'description': f'{block.generated_name}. Deadline: {deadline:%Y-%m-%d %H:%M %Z}.', 'path': f'/schedule-blocks/{block.pk}/requests',
                            **({'content': window_content(block, deadline, zone)} if state.generation == 1 else {})})
                for days in (3, 1):
                    prefix = f'window/{block.pk}/{state.generation}/reminder/{days}/'
                    if state.deadline != block.request_close_datetime:
                        NotificationMessage.objects.filter(event__key__startswith=prefix,
                            status='PENDING').update(status='SUPPRESSED', reason='deadline_changed')
                    if NotificationMessage.objects.filter(event__key__startswith=prefix,
                            status__in=['SUBMITTED', 'DELIVERED', 'SENDING']).exists():
                        continue
                    due = deadline - timedelta(days=days)
                    # Calendar-local arithmetic preserves deadline clock time across DST.
                    if block.request_open_datetime <= due and due <= now < due + timedelta(minutes=1):
                        record_event(key=prefix + block.request_close_datetime.isoformat(), kind='requests_reminder',
                            domain=block.domain, recipients=recipients, source_type='block_open', source_id=block.pk,
                            expires_at=block.request_close_datetime,
                            payload={'title': f'Requests close in {days} day(s)', 'description': f'{block.generated_name}. Deadline: {deadline:%Y-%m-%d %H:%M %Z}.', 'path': f'/schedule-blocks/{block.pk}/requests', 'content': window_content(block, deadline, zone, days)})
            elif now >= block.request_close_datetime and state.was_open and not state.closed:
                state.closed = True
            state.deadline, state.opening = block.request_close_datetime, block.request_open_datetime
            state.save()
