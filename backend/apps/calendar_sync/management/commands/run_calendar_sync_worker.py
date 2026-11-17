import time

from django.core.management.base import BaseCommand

from apps.calendar_sync.service import claim_jobs, process_job


class Command(BaseCommand):
    help = 'Run the durable one-way calendar synchronization worker.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')
        parser.add_argument('--limit', type=int, default=25)
        parser.add_argument('--poll-seconds', type=float, default=5.0)

    def handle(self, *args, **options):
        while True:
            jobs = claim_jobs(max(1, options['limit']))
            for job in jobs:
                process_job(job)
            if options['once']:
                self.stdout.write(f'calendar_sync_jobs={len(jobs)}')
                return
            if not jobs:
                time.sleep(max(0.5, options['poll_seconds']))
