from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0069_shifttemplate_one_off'),
    ]

    operations = [
        migrations.AddField(
            model_name='shifttemplate',
            name='availability_type',
            field=models.CharField(
                choices=[('RECURRING', 'Recurring'), ('DATE_SPECIFIC', 'Date specific')],
                db_index=True,
                default='RECURRING',
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name='shifttemplate',
            name='date_specific_weekend',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='shifttemplate',
            name='specific_dates',
            field=models.JSONField(blank=True, default=list),
        ),
    ]
