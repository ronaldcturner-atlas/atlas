import logging
import uuid
from functools import wraps
from django.db import transaction
from django.db.models import F, Q
from rest_framework.response import Response
from apps.domains.permissions import has_permission
from apps.scheduling.models import ScheduleBlock, ScheduleShiftAssignment, ScheduleShiftInstance
from .service import record_event
from .templates import assignment_content
from .models import AssignmentNotificationJournal, NotificationAudit

logger = logging.getLogger(__name__)


def snapshot(domain_id, roots):
    instances = ScheduleShiftInstance.objects.filter(schedule_version__domain_id=domain_id)
    if roots is not None:
        instances = instances.filter(Q(pk__in=roots) | Q(split_parent_id__in=roots))
    else:
        from django.utils import timezone
        instances = instances.filter(date__gte=timezone.localdate(), schedule_block__published_at__isnull=False)
    instance_ids = list(instances.select_for_update().order_by('pk').values_list('pk', flat=True))
    rows = ScheduleShiftAssignment.objects.select_for_update(of=('self',)).filter(shift_instance_id__in=instance_ids,
        optimizer_run_id=F('shift_instance__schedule_version__published_optimizer_run_id')).select_related(
            'physician__user', 'shift_instance__facility', 'shift_instance__schedule_version')
    return {str(row.pk): {'user': row.physician.user_id, 'instance': row.shift_instance_id,
        'facility': row.shift_instance.facility.name,
        'name': row.physician.display_name or row.physician.user.get_full_name() or row.physician.user.username,
        'domain': row.shift_instance.schedule_version.domain_id, 'date': row.shift_instance.date.isoformat(), 'start': row.shift_instance.start_datetime.isoformat(),
        'end': row.shift_instance.end_datetime.isoformat(), 'timezone': row.shift_instance.facility.timezone}
        for row in rows}


def notification_action(function):
    """Capture a committed scheduler decision; delivery is a separate worker task."""
    @wraps(function)
    def wrapped(request, *args, **kwargs):
        if request.method not in ('POST', 'PATCH', 'PUT'):
            return function(request, *args, **kwargs)
        if function.__name__ == 'schedule_block_backdate_shifts' and not request.data.get('apply'):
            return function(request, *args, **kwargs)
        assignment = None
        instance = None
        block = None
        if 'assignment_id' in kwargs:
            assignment = ScheduleShiftAssignment.objects.select_related('shift_instance__schedule_block__domain__region__organization', 'physician').filter(pk=kwargs['assignment_id']).first()
            instance = assignment.shift_instance if assignment else None
        elif 'instance_id' in kwargs:
            instance = ScheduleShiftInstance.objects.select_related('schedule_block__domain__region__organization').filter(pk=kwargs['instance_id']).first()
        elif 'block_id' in kwargs:
            block = ScheduleBlock.objects.select_related('domain__region__organization').filter(pk=kwargs['block_id']).first()
        block = block or (instance.schedule_block if instance else None)
        if not block or not block.published_at:
            return function(request, *args, **kwargs)
        domain = block.domain
        is_admin = any(has_permission(request.user, permission, domain=domain) for permission in (
            'manage_published_assignments', 'modify_any_published_shift_times', 'split_any_published_shift', 'batch_update_published_shifts'))
        own_split = function.__name__ in ('schedule_assignment_split', 'schedule_assignment_unsplit') and assignment and assignment.physician.user_id == request.user.pk
        if own_split and function.__name__ == 'schedule_assignment_unsplit':
            from django.db.models import Q
            root_id = instance.split_parent_id or instance.pk
            owners = set(ScheduleShiftAssignment.objects.filter(
                Q(shift_instance_id=root_id) | Q(shift_instance__split_parent_id=root_id),
                optimizer_run_id=assignment.optimizer_run_id).values_list('physician__user_id', flat=True))
            chosen = request.data.get('physician_id')
            own_split = owners == {request.user.pk} and (not chosen or str(chosen) == str(assignment.physician_id))
        notify = request.data.get('notify')
        urgent = request.data.get('urgent', False)
        if is_admin and not own_split and type(notify) is not bool:
            return Response({'detail': 'Choose whether to email affected users before saving.',
                'requires_notification_choice': True,
                'can_mark_urgent': has_permission(request.user, 'send_urgent_shift_notifications', domain=domain)}, status=428)
        if type(urgent) is not bool or (urgent and (not notify or not is_admin or not has_permission(request.user, 'send_urgent_shift_notifications', domain=domain))):
            return Response({'detail': 'Urgent requires explicit permission and Send email.'}, status=403)
        roots = {instance.split_parent_id or instance.pk} if instance else None
        if roots is not None and function.__name__ == 'schedule_assignment_swap':
            target = ScheduleShiftAssignment.objects.select_related('shift_instance').filter(pk=request.data.get('target_assignment_id')).first()
            if target:
                roots.add(target.shift_instance.split_parent_id or target.shift_instance_id)
        with transaction.atomic():
            before = snapshot(domain.pk, roots)
            response = function(request, *args, **kwargs)
            if response.status_code >= 300:
                return response
            after = snapshot(domain.pk, roots)
            changed = [key for key in before.keys() | after.keys() if before.get(key) != after.get(key)]
            if changed and own_split:
                NotificationAudit.objects.create(actor=request.user, domain=domain, action='assignment.own_split_recombine', details={'assignment_ids': changed, 'email': False})
            if changed and not own_split:
                recipients = set()
                descriptions = []
                for key in changed:
                    for label, row in [('Previous', before.get(key)), ('Current', after.get(key))]:
                        if row:
                            recipients.add(row['user'])
                            descriptions.append(f"{label}: {row['facility']} {row['start']} to {row['end']} ({row['timezone']})")
                payload = {'title': 'Your published assignment changed', 'description': '\n'.join(descriptions),
                    'assignment_ids': changed, 'path': '/',
                    'recipient_content': assignment_content(before, after, recipients, urgent)}
                journal = AssignmentNotificationJournal.objects.create(domain=domain, actor=request.user,
                    recipients=sorted(recipients), notify=bool(notify), urgent=urgent,
                    payload=payload)
                try:
                    with transaction.atomic():
                        record_event(key=f'assignment/{journal.key}', kind='assignment_changed', domain=domain,
                            recipients=recipients, actor=request.user, notify=bool(notify), urgent=urgent,
                            payload=payload)
                except Exception:
                    logger.error('notification_event_capture_failed', extra={'block_id': block.pk})
        return response
    return wrapped
