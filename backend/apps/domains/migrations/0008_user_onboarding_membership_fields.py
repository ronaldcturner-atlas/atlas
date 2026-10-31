from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ('domains', '0007_fixed_request_permission'),
    ]

    operations = [
        migrations.AddField(
            model_name='organizationmembership',
            name='display_name',
            field=models.CharField(blank=True, max_length=255),
        ),
        migrations.AddField(
            model_name='organizationmembership',
            name='organization_user_id',
            field=models.CharField(blank=True, max_length=100),
        ),
        migrations.AddField(
            model_name='organizationmembership',
            name='onboarding_status',
            field=models.CharField(
                choices=[('active', 'Active'), ('pending_setup', 'Pending setup')],
                default='active',
                max_length=30,
            ),
        ),
        migrations.AddField(
            model_name='domainmembership',
            name='clinical_activation_requested',
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name='organizationmembership',
            constraint=models.UniqueConstraint(
                condition=~models.Q(organization_user_id=''),
                fields=('organization', 'organization_user_id'),
                name='unique_org_user_id_per_organization',
            ),
        ),
    ]
