from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0074_optimizer_lane_pruning'),
    ]

    operations = [
        migrations.AddField(
            model_name='optimizerrun',
            name='is_internal_lane',
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.AddField(
            model_name='optimizerrun',
            name='lane_index',
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name='OptimizerLaneSearch',
            fields=[
                ('id', models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ('status', models.CharField(choices=[('RUNNING', 'Running'), ('COMPLETED', 'Completed'), ('FAILED', 'Failed')], default='RUNNING', max_length=20)),
                ('public_run_number', models.PositiveIntegerField()),
                ('lane_count', models.PositiveSmallIntegerField(default=6)),
                ('lane_telemetry', models.JSONField(blank=True, default=list)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('completed_at', models.DateTimeField(blank=True, null=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='created_optimizer_lane_searches', to='auth.user')),
                ('schedule_version', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='optimizer_lane_searches', to='scheduling.scheduleversion')),
                ('winner', models.OneToOneField(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='winning_lane_search', to='scheduling.optimizerrun')),
            ],
            options={
                'ordering': ['-created_at'],
            },
        ),
    ]
