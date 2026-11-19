from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0077_alter_sharedrule_period_type_label'),
    ]

    operations = [
        migrations.AddField(
            model_name='shifttemplate',
            name='availability_end_date',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='shifttemplate',
            name='availability_start_date',
            field=models.DateField(blank=True, null=True),
        ),
    ]
