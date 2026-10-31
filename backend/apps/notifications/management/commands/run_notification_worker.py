import time
from django.core.management.base import BaseCommand
from django.core.management import call_command
from django.utils import timezone
from django.conf import settings
from apps.notifications.models import NotificationControl
from django.db import close_old_connections
from apps.notifications.events import collect_trades, collect_windows
from apps.notifications.worker import recover_events, process_one


class Command(BaseCommand):
    help = 'Process only notification events; never process or modify optimizer jobs.'
    # The web URL checks import optimizer orchestration. Keep that out of this worker.
    requires_system_checks = []

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')
        parser.add_argument('--simulate', action='store_true')

    def handle(self, *args, **options):
        last_purge = None
        while True:
            if last_purge != timezone.now().date():
                call_command('purge_notification_history')
                last_purge = timezone.now().date()
            close_old_connections()
            config = NotificationControl.objects.filter(pk=1).first()
            if config and config.environment_was_enabled != settings.ATLAS_EMAIL_ENABLED:
                config.environment_was_enabled = settings.ATLAS_EMAIL_ENABLED
                if settings.ATLAS_EMAIL_ENABLED:
                    config.activated_at = timezone.now()
                config.save(update_fields=['environment_was_enabled', 'activated_at'])
            collect_trades()
            collect_windows()
            recover_events()
            for _ in range(100):
                if not process_one(simulate=options['simulate']):
                    break
            if options['once']:
                return
            time.sleep(10)
