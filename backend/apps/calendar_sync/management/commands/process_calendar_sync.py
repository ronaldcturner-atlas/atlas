from django.core.management.base import BaseCommand

from apps.calendar_sync.models import CalendarSyncJob
from apps.calendar_sync.service import claim_jobs, process_job


class Command(BaseCommand):
    help = 'Process pending one-way calendar synchronization jobs.'

    def add_arguments(self, parser):
        parser.add_argument('--limit', type=int, default=25)

    def handle(self, *args, **options):
        jobs = claim_jobs(max(1, options['limit']))
        completed = 0
        for job in jobs:
            try:
                completed += int(process_job(job))
            except Exception as exc:
                job.status = CalendarSyncJob.Status.PENDING
                job.last_error = str(exc)[:2000]
                job.save(update_fields=['status', 'last_error', 'updated_at'])
        self.stdout.write(f'calendar_sync_jobs={len(jobs)} completed={completed}')
