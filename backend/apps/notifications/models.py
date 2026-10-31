import uuid
from django.utils import timezone
from django.conf import settings
from django.db import models


class NotificationControl(models.Model):
    class Mode(models.TextChoices):
        OFF = 'OFF', 'Off'
        BETA = 'BETA', 'Beta testers only'
        ALL = 'ALL', 'All eligible users'

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    mode = models.CharField(max_length=8, choices=Mode.choices, default=Mode.OFF)
    product_name = models.CharField(max_length=80, default='ATLAS')
    sender_name = models.CharField(max_length=100, default='ATLAS Beta')
    sender_email = models.EmailField(default='notifications@mail.atlasscheduling.com')
    application_url = models.URLField(blank=True)
    beta_label = models.BooleanField(default=True)
    logo_url = models.URLField(blank=True)
    support_url = models.URLField(blank=True)
    footer_text = models.CharField(max_length=300, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    environment_was_enabled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(id=1), name='notification_control_singleton')]


class BetaApproval(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    email = models.EmailField()
    active = models.BooleanField(default=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    approved_at = models.DateTimeField(auto_now=True)


class DomainNotificationSettings(models.Model):
    domain = models.OneToOneField('domains.Domain', on_delete=models.CASCADE)
    timezone = models.CharField(max_length=64, default='UTC')
    approvers = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True)


class NotificationEvent(models.Model):
    """Durable event journal. Fan-out failures can be recovered independently."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    key = models.CharField(max_length=240, unique=True)
    kind = models.CharField(max_length=48)
    domain = models.ForeignKey('domains.Domain', null=True, on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    recipient_ids = models.JSONField(default=list)
    payload = models.JSONField(default=dict)
    source_type = models.CharField(max_length=20, blank=True)
    source_id = models.PositiveBigIntegerField(null=True)
    required_status = models.CharField(max_length=30, blank=True)
    notify = models.BooleanField(default=True)
    urgent = models.BooleanField(default=False)
    expires_at = models.DateTimeField()
    materialized_at = models.DateTimeField(null=True)
    processing_error = models.BooleanField(default=False)
    capture_reason = models.CharField(max_length=100, blank=True)
    occurred_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)


class NotificationMessage(models.Model):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        SENDING = 'SENDING', 'Sending'
        SUBMITTED = 'SUBMITTED', 'Submitted'
        DELIVERED = 'DELIVERED', 'Delivered'
        SUPPRESSED = 'SUPPRESSED', 'Suppressed'
        FAILED = 'FAILED', 'Failed'
        SIMULATED = 'SIMULATED', 'Simulated (not sent)'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    event = models.ForeignKey(NotificationEvent, on_delete=models.CASCADE, related_name='messages')
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    email = models.EmailField()
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING, db_index=True)
    reason = models.CharField(max_length=120, blank=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(db_index=True)
    lease_until = models.DateTimeField(null=True)
    provider_id = models.CharField(max_length=120, blank=True)
    delivery_payload = models.JSONField(default=dict)
    identity_snapshot = models.JSONField(default=dict)
    reviewed_at = models.DateTimeField(null=True)
    reviewed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['event', 'recipient'], name='unique_notification_event_recipient')]


class NotificationAttempt(models.Model):
    message = models.ForeignKey(NotificationMessage, on_delete=models.CASCADE, related_name='attempts')
    number = models.PositiveSmallIntegerField()
    outcome = models.CharField(max_length=32)
    reason = models.CharField(max_length=120, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class AddressSuppression(models.Model):
    email = models.EmailField(unique=True)
    reason = models.CharField(max_length=100)
    created_at = models.DateTimeField(auto_now_add=True)


class NotificationAudit(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    domain = models.ForeignKey('domains.Domain', null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=80)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)


class ProviderEvent(models.Model):
    key = models.CharField(max_length=160, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)


class RequestWindowState(models.Model):
    block = models.OneToOneField('scheduling.ScheduleBlock', on_delete=models.CASCADE)
    generation = models.PositiveIntegerField(default=1)
    deadline = models.DateTimeField()
    was_open = models.BooleanField(default=False)
    closed = models.BooleanField(default=False)
    opening = models.DateTimeField()



class AssignmentNotificationJournal(models.Model):
    """Saved with the assignment action so a failed event enqueue can recover."""
    key = models.UUIDField(default=uuid.uuid4, unique=True)
    domain = models.ForeignKey('domains.Domain', on_delete=models.PROTECT)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    recipients = models.JSONField(default=list)
    payload = models.JSONField(default=dict)
    notify = models.BooleanField(default=False)
    urgent = models.BooleanField(default=False)
    captured_at = models.DateTimeField(auto_now_add=True)
    recovered_at = models.DateTimeField(null=True)
