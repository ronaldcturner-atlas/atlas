from django.db.models.signals import post_save, pre_delete
from django.dispatch import receiver

from .models import DomainMembership


def _remove_contract_assignment_for_membership(membership):
    """Remove only the contract belonging to this exact domain membership."""
    from apps.scheduling.models import ContractUserAssignment

    ContractUserAssignment.objects.filter(
        domain_id=membership.domain_id,
        physician__user_id=membership.user_id,
    ).delete()


@receiver(post_save, sender=DomainMembership)
def remove_contract_when_clinical_access_ends(
    sender, instance, raw=False, **kwargs,
):
    if raw or (instance.active and instance.clinically_active):
        return
    _remove_contract_assignment_for_membership(instance)


@receiver(pre_delete, sender=DomainMembership)
def remove_contract_when_domain_access_is_deleted(sender, instance, **kwargs):
    _remove_contract_assignment_for_membership(instance)
