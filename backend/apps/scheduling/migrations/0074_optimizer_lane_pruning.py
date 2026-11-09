from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0073_optimizerrun_trajectory_telemetry'),
    ]

    operations = [
        migrations.AddField(
            model_name='optimizerrun',
            name='lane_group_winner',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='optimizerrun',
            name='lane_prune_checkpoint_minutes',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
    ]
