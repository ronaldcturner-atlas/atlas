from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0067_schedule_import_month_range'),
    ]

    operations = [
        migrations.AddField(
            model_name='scheduleimportbatch',
            name='source_layout',
            field=models.CharField(default='flat_table', max_length=24),
        ),
    ]
