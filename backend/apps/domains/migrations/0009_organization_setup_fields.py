from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('domains', '0008_user_onboarding_membership_fields'),
    ]

    operations = [
        migrations.AddField(
            model_name='organization',
            name='setup_contact_email',
            field=models.EmailField(blank=True, max_length=254),
        ),
        migrations.AlterModelOptions(
            name='organization',
            options={
                'ordering': ['name'],
                'permissions': [
                    ('manage_org_setup', 'Can manage Atlas organization setup'),
                ],
            },
        ),
    ]
