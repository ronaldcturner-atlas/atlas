import uuid

from django.conf import settings
from django.db import models


class CalendarConnection(models.Model):
    class Provider(models.TextChoices):
        GOOGLE = 'GOOGLE', 'Google Calendar'
        OUTLOOK = 'OUTLOOK', 'Outlook'
        ICLOUD = 'ICLOUD', 'iCloud'

    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Active'
        ERROR = 'ERROR', 'Needs attention'

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='calendar_connections')
    provider = models.CharField(max_length=16, choices=Provider.choices)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ACTIVE)
    credential_ciphertext = models.TextField()
    external_calendar_id = models.TextField(blank=True)
    external_calendar_url = models.TextField(blank=True)
    account_label = models.CharField(max_length=254, blank=True)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['user', 'provider'], name='unique_calendar_provider_per_user')]


class CalendarEventLink(models.Model):
    connection = models.ForeignKey(CalendarConnection, on_delete=models.CASCADE, related_name='event_links')
    assignment = models.ForeignKey('scheduling.ScheduleShiftAssignment', on_delete=models.SET_NULL, null=True, blank=True)
    assignment_key = models.CharField(max_length=80)
    external_event_id = models.TextField()
    payload_hash = models.CharField(max_length=64)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['connection', 'assignment_key'], name='unique_calendar_assignment_link')]


class CalendarSyncJob(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        PROCESSING = 'PROCESSING', 'Processing'
        COMPLETED = 'COMPLETED', 'Completed'
        FAILED = 'FAILED', 'Failed'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='+')
    reason = models.CharField(max_length=80)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(db_index=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class CalendarFeedToken(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='calendar_feed_token')
    token_hash = models.CharField(max_length=64, unique=True)
    token_ciphertext = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    rotated_at = models.DateTimeField(auto_now=True)
