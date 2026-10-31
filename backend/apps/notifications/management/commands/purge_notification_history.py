import calendar
from django.core.management.base import BaseCommand
from django.utils import timezone
from apps.notifications.models import AssignmentNotificationJournal, NotificationAudit, NotificationEvent, ProviderEvent


class Command(BaseCommand):
    help = 'Purge notification history older than six calendar months; never delete schedules or address suppressions.'

    def handle(self, *args, **options):
        now = timezone.now()
        month = now.year * 12 + now.month - 1 - 6
        year, zero_month = divmod(month, 12)
        cutoff = now.replace(year=year, month=zero_month + 1, day=min(now.day, calendar.monthrange(year, zero_month + 1)[1]))
        AssignmentNotificationJournal.objects.filter(captured_at__lt=cutoff).delete()
        NotificationEvent.objects.filter(created_at__lt=cutoff, expires_at__lt=now).delete()
        NotificationAudit.objects.filter(created_at__lt=cutoff).delete()
        ProviderEvent.objects.filter(created_at__lt=cutoff).delete()
