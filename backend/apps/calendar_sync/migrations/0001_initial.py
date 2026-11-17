import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True
    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL), ('scheduling', '0076_domain_request_penalty_policy')]
    operations = [
        migrations.CreateModel(name='CalendarConnection', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('provider', models.CharField(choices=[('GOOGLE', 'Google Calendar'), ('OUTLOOK', 'Outlook'), ('ICLOUD', 'iCloud')], max_length=16)),
            ('status', models.CharField(choices=[('ACTIVE', 'Active'), ('ERROR', 'Needs attention')], default='ACTIVE', max_length=16)),
            ('credential_ciphertext', models.TextField()), ('external_calendar_id', models.TextField(blank=True)),
            ('external_calendar_url', models.TextField(blank=True)), ('account_label', models.CharField(blank=True, max_length=254)),
            ('last_synced_at', models.DateTimeField(blank=True, null=True)), ('last_error', models.TextField(blank=True)),
            ('created_at', models.DateTimeField(auto_now_add=True)), ('updated_at', models.DateTimeField(auto_now=True)),
            ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='calendar_connections', to=settings.AUTH_USER_MODEL)),
        ], options={'constraints': [models.UniqueConstraint(fields=('user', 'provider'), name='unique_calendar_provider_per_user')]}),
        migrations.CreateModel(name='CalendarFeedToken', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('token_hash', models.CharField(max_length=64, unique=True)), ('token_ciphertext', models.TextField()),
            ('created_at', models.DateTimeField(auto_now_add=True)), ('rotated_at', models.DateTimeField(auto_now=True)),
            ('user', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='calendar_feed_token', to=settings.AUTH_USER_MODEL)),
        ]),
        migrations.CreateModel(name='CalendarSyncJob', fields=[
            ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
            ('reason', models.CharField(max_length=80)),
            ('status', models.CharField(choices=[('PENDING', 'Pending'), ('PROCESSING', 'Processing'), ('COMPLETED', 'Completed'), ('FAILED', 'Failed')], db_index=True, default='PENDING', max_length=16)),
            ('attempt_count', models.PositiveSmallIntegerField(default=0)), ('next_attempt_at', models.DateTimeField(db_index=True)),
            ('lease_until', models.DateTimeField(blank=True, null=True)), ('last_error', models.TextField(blank=True)),
            ('created_at', models.DateTimeField(auto_now_add=True)), ('updated_at', models.DateTimeField(auto_now=True)),
            ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='+', to=settings.AUTH_USER_MODEL)),
        ]),
        migrations.CreateModel(name='CalendarEventLink', fields=[
            ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
            ('assignment_key', models.CharField(max_length=80)), ('external_event_id', models.TextField()),
            ('payload_hash', models.CharField(max_length=64)), ('updated_at', models.DateTimeField(auto_now=True)),
            ('assignment', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to='scheduling.scheduleshiftassignment')),
            ('connection', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='event_links', to='calendar_sync.calendarconnection')),
        ], options={'constraints': [models.UniqueConstraint(fields=('connection', 'assignment_key'), name='unique_calendar_assignment_link')]}),
    ]
