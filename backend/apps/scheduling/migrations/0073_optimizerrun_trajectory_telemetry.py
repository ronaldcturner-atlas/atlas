from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0072_optimizerrun_scheduler_comment'),
    ]

    operations = [
        migrations.AddField(
            model_name='optimizerrun',
            name='telemetry_group_id',
            field=models.UUIDField(blank=True, db_index=True, null=True),
        ),
        migrations.AddField(
            model_name='optimizerrun',
            name='trajectory_telemetry',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
