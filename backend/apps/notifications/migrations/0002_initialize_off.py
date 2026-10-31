from django.db import migrations


def initialize(apps, schema_editor):
    apps.get_model('notifications', 'NotificationControl').objects.get_or_create(pk=1, defaults={'mode': 'OFF'})


class Migration(migrations.Migration):
    dependencies = [('notifications', '0001_initial')]
    operations = [migrations.RunPython(initialize, migrations.RunPython.noop)]
