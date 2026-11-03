import django.db.models.deletion
from django.db import migrations, models


def copy_existing_block_dates(apps, schema_editor):
    ScheduleImportBatch = apps.get_model('scheduling', 'ScheduleImportBatch')
    for batch in ScheduleImportBatch.objects.select_related('schedule_block').all():
        if batch.schedule_block_id:
            batch.import_start_date = batch.schedule_block.start_date
            batch.import_end_date = batch.schedule_block.end_date
            batch.save(update_fields=['import_start_date', 'import_end_date'])


class Migration(migrations.Migration):

    dependencies = [
        ('scheduling', '0066_schedule_import_models'),
    ]

    operations = [
        migrations.AlterField(
            model_name='scheduleimportbatch',
            name='schedule_block',
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name='schedule_import_batches',
                to='scheduling.scheduleblock',
            ),
        ),
        migrations.AddField(
            model_name='scheduleimportbatch',
            name='import_start_date',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='scheduleimportbatch',
            name='import_end_date',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.RunPython(copy_existing_block_dates, migrations.RunPython.noop),
        migrations.AlterField(
            model_name='scheduleimportbatch',
            name='import_start_date',
            field=models.DateField(),
        ),
        migrations.AlterField(
            model_name='scheduleimportbatch',
            name='import_end_date',
            field=models.DateField(),
        ),
    ]
