from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('domains', '0009_organization_setup_fields'),
        ('scheduling', '0065_shifttrade_unique_pending_open_pickup'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='ScheduleImportProfile',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('name', models.CharField(max_length=120)),
                ('source_format', models.CharField(max_length=12)),
                ('column_mapping', models.JSONField(default=dict)),
                ('value_mappings', models.JSONField(default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='created_schedule_import_profiles', to=settings.AUTH_USER_MODEL)),
                ('domain', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='schedule_import_profiles', to='domains.domain')),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='schedule_import_profiles', to='domains.organization')),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='updated_schedule_import_profiles', to=settings.AUTH_USER_MODEL)),
            ],
            options={'ordering': ['organization__name', 'domain__name', 'name', 'id']},
        ),
        migrations.CreateModel(
            name='ScheduleImportBatch',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('parsed', 'Parsed'), ('validated', 'Validated'), ('applied', 'Applied')], default='parsed', max_length=20)),
                ('source_filename', models.CharField(max_length=255)),
                ('source_format', models.CharField(max_length=12)),
                ('source_sha256', models.CharField(max_length=64)),
                ('source_file', models.BinaryField()),
                ('headers', models.JSONField(default=list)),
                ('source_rows', models.JSONField(default=list)),
                ('column_mapping', models.JSONField(default=dict)),
                ('value_mappings', models.JSONField(default=dict)),
                ('preview', models.JSONField(default=dict)),
                ('result', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('validated_at', models.DateTimeField(blank=True, null=True)),
                ('applied_at', models.DateTimeField(blank=True, null=True)),
                ('actor', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='schedule_import_batches', to=settings.AUTH_USER_MODEL)),
                ('domain', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='schedule_import_batches', to='domains.domain')),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='schedule_import_batches', to='domains.organization')),
                ('profile', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='batches', to='scheduling.scheduleimportprofile')),
                ('schedule_block', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='schedule_import_batches', to='scheduling.scheduleblock')),
            ],
            options={'ordering': ['-created_at', '-id']},
        ),
        migrations.AddConstraint(
            model_name='scheduleimportprofile',
            constraint=models.UniqueConstraint(fields=('organization', 'domain', 'name'), name='unique_schedule_import_profile_name_per_domain'),
        ),
    ]
