from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0075_internal_optimizer_lane_searches'),
    ]

    operations = [
        migrations.AddField(
            model_name='contract',
            name='request_penalty_shared_fields',
            field=models.JSONField(blank=True, default=list),
        ),
        migrations.CreateModel(
            name='DomainRequestPenaltyPolicy',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('weight_fixed', models.PositiveIntegerField(blank=True, null=True)),
                ('weight_high', models.PositiveIntegerField(blank=True, null=True)),
                ('weight_medium', models.PositiveIntegerField(blank=True, null=True)),
                ('weight_low', models.PositiveIntegerField(blank=True, null=True)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('domain', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='request_penalty_policy', to='domains.domain')),
            ],
        ),
    ]
