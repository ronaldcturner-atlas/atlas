from django.db import migrations


def remove_inactive_domain_contract_assignments(apps, schema_editor):
    ContractUserAssignment = apps.get_model(
        'scheduling', 'ContractUserAssignment',
    )
    DomainMembership = apps.get_model('domains', 'DomainMembership')

    stale_ids = []
    assignments = ContractUserAssignment.objects.select_related(
        'physician__user',
    ).all()
    for assignment in assignments.iterator():
        has_clinical_access = DomainMembership.objects.filter(
            domain_id=assignment.domain_id,
            user_id=assignment.physician.user_id,
            active=True,
            clinically_active=True,
        ).exists()
        if not has_clinical_access:
            stale_ids.append(assignment.id)

    if stale_ids:
        ContractUserAssignment.objects.filter(id__in=stale_ids).delete()


class Migration(migrations.Migration):
    dependencies = [
        ('domains', '0009_organization_setup_fields'),
        ('scheduling', '0070_shifttemplate_date_specific'),
    ]

    operations = [
        migrations.RunPython(
            remove_inactive_domain_contract_assignments,
            migrations.RunPython.noop,
        ),
    ]
