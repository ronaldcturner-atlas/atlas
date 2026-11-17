from django.db.models.signals import post_delete, post_save, pre_delete, pre_save
from django.dispatch import receiver

from apps.scheduling.models import ScheduleBlock, ScheduleShiftAssignment, ScheduleShiftInstance

from .service import enqueue_user_sync


def _enqueue(user_ids, reason):
    ids = {user_id for user_id in user_ids if user_id}
    # Signal handlers execute inside the scheduling transaction. Creating the
    # outbox row here means a committed schedule mutation cannot lose its sync
    # request; a rolled-back mutation rolls the job back too.
    for user_id in ids:
        enqueue_user_sync(user_id, reason)


@receiver(pre_save, sender=ScheduleShiftAssignment)
def assignment_before_save(sender, instance, **kwargs):
    instance._calendar_previous_user_id = None
    if instance.pk:
        instance._calendar_previous_user_id = sender.objects.filter(pk=instance.pk).values_list('physician__user_id', flat=True).first()


@receiver(post_save, sender=ScheduleShiftAssignment)
def assignment_after_save(sender, instance, **kwargs):
    current_user_id = getattr(instance.physician, 'user_id', None)
    _enqueue([getattr(instance, '_calendar_previous_user_id', None), current_user_id], 'assignment-change')


@receiver(pre_delete, sender=ScheduleShiftAssignment)
def assignment_before_delete(sender, instance, **kwargs):
    instance._calendar_deleted_user_id = getattr(instance.physician, 'user_id', None)


@receiver(post_delete, sender=ScheduleShiftAssignment)
def assignment_after_delete(sender, instance, **kwargs):
    _enqueue([getattr(instance, '_calendar_deleted_user_id', None)], 'assignment-delete')


@receiver(post_save, sender=ScheduleShiftInstance)
def shift_instance_after_save(sender, instance, **kwargs):
    user_ids = sender.objects.none()
    if instance.schedule_block.published_at:
        user_ids = instance.assignments.filter(
            optimizer_run_id=instance.schedule_version.published_optimizer_run_id,
        ).values_list('physician__user_id', flat=True)
    _enqueue(user_ids, 'shift-time-change')


@receiver(pre_save, sender=ScheduleBlock)
def block_before_save(sender, instance, **kwargs):
    instance._calendar_was_published = bool(instance.pk and sender.objects.filter(pk=instance.pk, published_at__isnull=False).exists())
    instance._calendar_preview_run_id = instance.preview_optimizer_run_id


@receiver(post_save, sender=ScheduleBlock)
def block_after_save(sender, instance, **kwargs):
    if bool(instance.published_at) == getattr(instance, '_calendar_was_published', False):
        return
    run_ids = set(instance.schedule_versions.values_list('published_optimizer_run_id', flat=True))
    if getattr(instance, '_calendar_preview_run_id', None):
        run_ids.add(instance._calendar_preview_run_id)
    user_ids = ScheduleShiftAssignment.objects.filter(
        shift_instance__schedule_block=instance,
        optimizer_run_id__in={run_id for run_id in run_ids if run_id},
    ).values_list('physician__user_id', flat=True)
    _enqueue(user_ids, 'publication-change')
