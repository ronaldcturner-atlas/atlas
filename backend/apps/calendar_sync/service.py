from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from .crypto import decrypt_json, encrypt_json
from .models import CalendarConnection, CalendarEventLink, CalendarSyncJob
from .providers import provider_for
from .state import assignment_payload, live_assignments_for_user, payload_hash


def enqueue_user_sync(user_id, reason):
    if not CalendarConnection.objects.filter(user_id=user_id).exists():
        return None
    pending = CalendarSyncJob.objects.filter(user_id=user_id, status=CalendarSyncJob.Status.PENDING).order_by('created_at').first()
    if pending:
        if reason not in pending.reason.split(','):
            pending.reason = ','.join(filter(None, [pending.reason, reason]))[:80]
            pending.save(update_fields=['reason', 'updated_at'])
        return pending
    return CalendarSyncJob.objects.create(user_id=user_id, reason=reason[:80], next_attempt_at=timezone.now())


def reconcile_connection(connection):
    credentials = decrypt_json(connection.credential_ciphertext)
    provider = provider_for(connection, credentials)
    calendar_id = provider.ensure_calendar(connection)
    if connection.provider == CalendarConnection.Provider.ICLOUD:
        connection.external_calendar_url = calendar_id
    else:
        connection.external_calendar_id = calendar_id

    desired = {payload['key']: (assignment, payload, payload_hash(payload)) for assignment in live_assignments_for_user(connection.user) for payload in [assignment_payload(assignment)]}
    current = {link.assignment_key: link for link in connection.event_links.all()}
    for key, link in current.items():
        if key not in desired:
            provider.delete_event(calendar_id, link.external_event_id)
            link.delete()
    for key, (assignment, payload, digest) in desired.items():
        link = current.get(key)
        if link is None:
            external_id = provider.create_event(calendar_id, payload)
            CalendarEventLink.objects.create(connection=connection, assignment=assignment, assignment_key=key, external_event_id=external_id, payload_hash=digest)
        elif link.payload_hash != digest:
            provider.update_event(calendar_id, link.external_event_id, payload)
            link.assignment = assignment
            link.payload_hash = digest
            link.save(update_fields=['assignment', 'payload_hash', 'updated_at'])
    if provider.credentials_changed:
        connection.credential_ciphertext = encrypt_json(provider.credentials)
    connection.status = CalendarConnection.Status.ACTIVE
    connection.last_error = ''
    connection.last_synced_at = timezone.now()
    connection.save(update_fields=['external_calendar_id', 'external_calendar_url', 'credential_ciphertext', 'status', 'last_error', 'last_synced_at', 'updated_at'])
    return len(desired)


def process_job(job):
    errors = []
    for connection in CalendarConnection.objects.filter(user=job.user):
        try:
            reconcile_connection(connection)
        except Exception as exc:
            connection.status = CalendarConnection.Status.ERROR
            connection.last_error = str(exc)[:1000]
            connection.save(update_fields=['status', 'last_error', 'updated_at'])
            errors.append(f'{connection.get_provider_display()}: {exc}')
    job.attempt_count += 1
    job.lease_until = None
    if errors:
        job.status = CalendarSyncJob.Status.PENDING if job.attempt_count < 6 else CalendarSyncJob.Status.FAILED
        job.next_attempt_at = timezone.now() + timedelta(minutes=min(60, 2 ** job.attempt_count))
        job.last_error = '; '.join(errors)[:2000]
    else:
        job.status = CalendarSyncJob.Status.COMPLETED
        job.last_error = ''
    job.save(update_fields=['attempt_count', 'lease_until', 'status', 'next_attempt_at', 'last_error', 'updated_at'])
    return not errors


def claim_jobs(limit=25):
    now = timezone.now()
    with transaction.atomic():
        CalendarSyncJob.objects.filter(
            status=CalendarSyncJob.Status.PROCESSING,
            lease_until__lt=now,
        ).update(status=CalendarSyncJob.Status.PENDING, next_attempt_at=now, lease_until=None)
        jobs = list(CalendarSyncJob.objects.select_for_update(skip_locked=True).filter(
            status=CalendarSyncJob.Status.PENDING, next_attempt_at__lte=now,
        ).order_by('next_attempt_at')[:limit])
        for job in jobs:
            job.status = CalendarSyncJob.Status.PROCESSING
            job.lease_until = now + timedelta(minutes=5)
            job.save(update_fields=['status', 'lease_until', 'updated_at'])
    return jobs
