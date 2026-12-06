from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0078_shifttemplate_availability_window'),
    ]

    operations = [
        migrations.AddField(
            model_name='scheduleblock',
            name='user_request_blocked_dates',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
