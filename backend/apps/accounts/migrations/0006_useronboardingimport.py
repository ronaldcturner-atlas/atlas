from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ('accounts', '0005_accountsecuritystate'),
        ('domains', '0008_user_onboarding_membership_fields'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='UserOnboardingImport',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('status', models.CharField(choices=[('validated', 'Validated'), ('applied', 'Applied'), ('undone', 'Undone')], default='validated', max_length=20)),
                ('source_filename', models.CharField(max_length=255)),
                ('source_sha256', models.CharField(max_length=64)),
                ('preview', models.JSONField(default=dict)),
                ('result', models.JSONField(blank=True, default=dict)),
                ('undo_payload', models.JSONField(blank=True, default=dict)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('applied_at', models.DateTimeField(blank=True, null=True)),
                ('undone_at', models.DateTimeField(blank=True, null=True)),
                ('actor', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='user_onboarding_imports', to=settings.AUTH_USER_MODEL)),
                ('organization', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='user_onboarding_imports', to='domains.organization')),
            ],
            options={
                'ordering': ['-created_at', '-id'],
                'permissions': [('import_user_onboarding', 'Can import organization user onboarding')],
            },
        ),
    ]
