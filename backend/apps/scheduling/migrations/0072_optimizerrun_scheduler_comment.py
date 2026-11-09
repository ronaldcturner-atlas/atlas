from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('scheduling', '0071_remove_inactive_domain_contract_assignments'),
    ]

    operations = [
        migrations.AddField(
            model_name='optimizerrun',
            name='scheduler_comment',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='optimizerrun',
            name='scheduler_comment_updated_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='optimizerrun',
            name='scheduler_comment_updated_by',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='updated_optimizer_run_comments',
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
