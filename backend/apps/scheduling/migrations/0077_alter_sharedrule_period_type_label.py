from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0076_domain_request_penalty_policy'),
    ]

    operations = [
        migrations.AlterField(
            model_name='sharedrule',
            name='period_type',
            field=models.CharField(
                choices=[
                    ('WEEK', 'Rolling 7 days'),
                    ('MONTH', 'Month'),
                    ('SCHEDULE_BLOCK', 'Schedule Block'),
                ],
                default='SCHEDULE_BLOCK',
                max_length=20,
            ),
        ),
    ]
