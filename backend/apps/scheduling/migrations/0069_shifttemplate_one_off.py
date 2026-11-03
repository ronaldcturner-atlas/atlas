from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0068_scheduleimportbatch_source_layout'),
    ]

    operations = [
        migrations.AddField(
            model_name='shifttemplate',
            name='is_one_off',
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.AddField(
            model_name='shifttemplate',
            name='source_template',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='one_off_copies',
                to='scheduling.shifttemplate',
            ),
        ),
    ]
