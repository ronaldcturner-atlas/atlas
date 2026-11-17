import hashlib
import json
from datetime import timedelta

from django.db.models import F

from apps.scheduling.models import ScheduleBlock, ScheduleShiftAssignment, ScheduleVersion


def live_assignments_for_user(user):
    """Return only the authoritative published assignment for each Domain/date."""
    blocks = list(ScheduleBlock.objects.filter(published_at__isnull=False).order_by('-published_at', '-id'))
    authority = {}
    for block in blocks:
        day = block.start_date
        while day <= block.end_date:
            authority.setdefault((block.domain_id, day), block.id)
            day += timedelta(days=1)
    versions = ScheduleVersion.objects.filter(
        schedule_block_id__in={block.id for block in blocks},
        published_optimizer_run__isnull=False,
    )
    suppressed = {
        version.published_optimizer_run_id: set(version.published_optimizer_run.suppressed_shift_instance_ids or [])
        for version in versions.select_related('published_optimizer_run')
    }
    rows = ScheduleShiftAssignment.objects.filter(
        physician__user=user,
        optimizer_run_id=F('shift_instance__schedule_version__published_optimizer_run_id'),
        shift_instance__schedule_block__published_at__isnull=False,
    ).select_related('shift_instance__facility', 'shift_instance__shift_template', 'shift_instance__schedule_block__domain')
    return [row for row in rows if (
        authority.get((row.shift_instance.schedule_block.domain_id, row.shift_instance.date)) == row.shift_instance.schedule_block_id
        and row.shift_instance_id not in suppressed.get(row.optimizer_run_id, set())
    )]


def assignment_payload(assignment):
    instance = assignment.shift_instance
    template = instance.shift_template
    facility = instance.facility
    title = template.generated_name()
    return {
        'key': f'assignment-{assignment.id}',
        'assignment_id': assignment.id,
        'title': title,
        'description': 'Atlas published shift',
        'location': facility.name,
        'timezone': facility.timezone or 'UTC',
        'start': instance.start_datetime.isoformat(),
        'end': instance.end_datetime.isoformat(),
    }


def payload_hash(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
