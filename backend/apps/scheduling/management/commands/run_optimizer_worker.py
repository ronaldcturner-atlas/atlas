import time
import signal
import os
import socket
import subprocess
import sys
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from time import monotonic

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import close_old_connections, connection, transaction
from django.db.models import Q
from django.utils import timezone

from apps.scheduling.models import (
    OptimizerControl,
    OptimizerLaneSearch,
    OptimizerRun,
    ScheduleRequestBulkOperation,
    ScheduleShiftAssignment,
    ScheduleShiftInstance,
)
from apps.scheduling.optimizer import optimize_schedule_version
from apps.scheduling.optimizer_v2_runner import (
    V2_RUN_KINDS,
    _failure_configuration_snapshot,
    optimize_schedule_version_v2,
)
from apps.scheduling.trade_lifecycle import expire_started_trade_activity


DEFAULT_JOB_TIMEOUT_SECONDS = 16 * 60
_HELD_CONTROL_LOCKS = set()
LANE_RACE_SIZE = 6
LANE_PRUNE_CHECKPOINTS = {
    6: 15,
    5: 20,
    4: 40,
    3: 70,
}


def _maybe_prune_optimizer_lane_group(control_id, *, now=None):
    """Stop at most one current worst lane at the next proven checkpoint."""
    group_id = OptimizerRun.objects.filter(
        control__pk=control_id,
    ).values_list('telemetry_group_id', flat=True).first()
    if group_id is None:
        return None
    now = now or timezone.now()
    with transaction.atomic():
        controls = list(
            OptimizerControl.objects.select_for_update(
                of=('self',), skip_locked=True,
            )
            .select_related('optimizer_run')
            .filter(
                optimizer_run__telemetry_group_id=group_id,
                optimizer_run__status=OptimizerRun.Status.RUNNING,
                stop_requested=False,
            )
            .order_by('optimizer_run__run_number')
        )
        if OptimizerRun.objects.filter(
            telemetry_group_id=group_id,
        ).count() != LANE_RACE_SIZE:
            return None
        active_control_count = OptimizerControl.objects.filter(
            optimizer_run__telemetry_group_id=group_id,
            optimizer_run__status=OptimizerRun.Status.RUNNING,
            stop_requested=False,
        ).count()
        if len(controls) != active_control_count:
            return None
        checkpoint_minutes = LANE_PRUNE_CHECKPOINTS.get(len(controls))
        if checkpoint_minutes is None:
            return None
        checkpoint_seconds = checkpoint_minutes * 60
        if any(
            control.started_at is None
            or (now - control.started_at).total_seconds() < checkpoint_seconds
            for control in controls
        ):
            return None
        worst = max(
            controls,
            key=lambda control: (
                control.live_best_score is None,
                control.live_best_score or 0,
                control.optimizer_run.run_number,
            ),
        )
        worst.stop_requested = True
        worst.save(update_fields=['stop_requested'])
        OptimizerRun.objects.filter(pk=worst.optimizer_run_id).update(
            lane_prune_checkpoint_minutes=checkpoint_minutes,
        )
        return worst.optimizer_run_id


def _finalize_optimizer_lane_group(group_id):
    """Promote only the best lane and collapse the rest into audit telemetry."""
    if group_id is None:
        return None
    with transaction.atomic():
        search = (
            OptimizerLaneSearch.objects.select_for_update()
            .filter(pk=group_id)
            .first()
        )
        if search is None:
            # Compatibility for searches queued before the internal-lane
            # migration was applied. Those historical lanes retain the old
            # non-destructive finalization behavior.
            return _finalize_legacy_optimizer_lane_group(group_id)
        if search.status != OptimizerLaneSearch.Status.RUNNING:
            return search.winner_id
        runs = list(
            OptimizerRun.objects.select_for_update()
            .select_related('schedule_version__schedule_block')
            .filter(telemetry_group_id=group_id)
            .order_by('lane_index', 'run_number')
        )
        if len(runs) != search.lane_count or any(
            run.status == OptimizerRun.Status.RUNNING for run in runs
        ):
            return None
        search.lane_telemetry = [
            {
                'lane': run.lane_index,
                'seed': run.seed,
                'status': run.status,
                'initial_score': (
                    float(run.initial_score)
                    if run.initial_score is not None else None
                ),
                'final_score': (
                    float(run.final_score)
                    if run.final_score is not None else None
                ),
                'runtime_seconds': (run.optimizer_summary or {}).get(
                    'runtime_seconds'
                ),
                'pruned_at_minutes': run.lane_prune_checkpoint_minutes,
                'stopped_reason': (
                    'lane_pruned'
                    if run.lane_prune_checkpoint_minutes is not None
                    else (
                        (run.optimizer_summary or {}).get('stopped_reason')
                        or ((run.optimizer_summary or {}).get('v2_search') or {}).get(
                            'stopped_reason'
                        )
                    )
                ),
                'trajectory': run.trajectory_telemetry or [],
                'failure': run.notes if run.status == OptimizerRun.Status.FAILED else '',
            }
            for run in runs
        ]
        eligible = [
            run for run in runs
            if run.status == OptimizerRun.Status.COMPLETED
            and run.final_score is not None
        ]
        if not eligible:
            run_ids = [run.id for run in runs]
            ScheduleShiftAssignment.objects.filter(
                optimizer_run_id__in=run_ids,
            ).delete()
            OptimizerRun.objects.filter(id__in=run_ids).delete()
            search.status = OptimizerLaneSearch.Status.FAILED
            search.completed_at = timezone.now()
            search.save(update_fields=[
                'status', 'lane_telemetry', 'completed_at',
            ])
            return None
        winner = min(
            eligible,
            key=lambda run: (run.final_score, run.lane_index or run.run_number),
        )
        version = winner.schedule_version
        OptimizerRun.objects.filter(
            schedule_version=version,
            is_active=True,
        ).update(is_active=False)
        losing_run_ids = [run.id for run in runs if run.id != winner.id]
        ScheduleShiftAssignment.objects.filter(
            optimizer_run_id__in=losing_run_ids,
        ).delete()
        OptimizerRun.objects.filter(id__in=losing_run_ids).delete()
        winner.run_number = search.public_run_number
        winner.optimizer_summary = dict(winner.optimizer_summary or {})
        winner.optimizer_summary['optimizer_run_number'] = search.public_run_number
        winner.is_active = True
        winner.lane_group_winner = True
        winner.is_internal_lane = False
        winner.lane_index = None
        winner.save(update_fields=[
            'run_number', 'optimizer_summary', 'is_active', 'lane_group_winner',
            'is_internal_lane', 'lane_index',
        ])
        ScheduleShiftInstance.objects.filter(
            schedule_version=version,
        ).update(is_locked_open=False)
        ScheduleShiftInstance.objects.filter(
            schedule_version=version,
            id__in=winner.locked_open_shift_instance_ids or [],
        ).update(is_locked_open=True)
        version.optimizer_summary = winner.optimizer_summary
        version.score_is_stale = winner.score_is_stale
        version.save(update_fields=[
            'optimizer_summary', 'score_is_stale', 'updated_at',
        ])
        search.status = OptimizerLaneSearch.Status.COMPLETED
        search.winner = winner
        search.completed_at = timezone.now()
        search.save(update_fields=[
            'status', 'lane_telemetry', 'winner', 'completed_at',
        ])
        return winner.id


def _finalize_legacy_optimizer_lane_group(group_id):
    """Finish a grouped search queued before internal lanes were introduced."""
    runs = list(
        OptimizerRun.objects.select_for_update()
        .select_related('schedule_version__schedule_block')
        .filter(telemetry_group_id=group_id)
        .order_by('run_number')
    )
    if len(runs) != LANE_RACE_SIZE or any(
        run.status == OptimizerRun.Status.RUNNING for run in runs
    ):
        return None
    if any(run.lane_group_winner for run in runs):
        return next(run.id for run in runs if run.lane_group_winner)
    eligible = [
        run for run in runs
        if run.status == OptimizerRun.Status.COMPLETED
        and run.final_score is not None
    ]
    if not eligible:
        return None
    winner = min(eligible, key=lambda run: (run.final_score, run.run_number))
    version = winner.schedule_version
    OptimizerRun.objects.filter(
        schedule_version=version, is_active=True,
    ).update(is_active=False)
    winner.is_active = True
    winner.lane_group_winner = True
    winner.save(update_fields=['is_active', 'lane_group_winner'])
    ScheduleShiftInstance.objects.filter(
        schedule_version=version,
    ).update(is_locked_open=False)
    ScheduleShiftInstance.objects.filter(
        schedule_version=version,
        id__in=winner.locked_open_shift_instance_ids or [],
    ).update(is_locked_open=True)
    version.optimizer_summary = winner.optimizer_summary
    version.score_is_stale = winner.score_is_stale
    version.save(update_fields=[
        'optimizer_summary', 'score_is_stale', 'updated_at',
    ])
    return winner.id


def _code_release_identifier():
    return next((
        value for value in (
            os.environ.get('ATLAS_RELEASE'),
            os.environ.get('RAILWAY_GIT_COMMIT_SHA'),
            os.environ.get('SOURCE_VERSION'),
            os.environ.get('GIT_COMMIT'),
        ) if value
    ), 'development')


class OptimizerJobTimeout(TimeoutError):
    pass


class Command(BaseCommand):
    help = 'Run queued optimizer jobs independently from web requests.'

    def add_arguments(self, parser):
        parser.add_argument('--once', action='store_true')
        parser.add_argument('--poll-seconds', type=float, default=1.0)
        parser.add_argument(
            '--parallel-workers', type=int, default=1,
            help=(
                'Run as a lightweight supervisor that starts this many '
                'single-job worker processes only while optimizer jobs exist.'
            ),
        )
        parser.add_argument(
            '--job-timeout-seconds', type=float,
            default=None,
        )

    @staticmethod
    def _child_worker_command(options):
        command = [
            sys.executable,
            str(settings.BASE_DIR / 'manage.py'),
            'run_optimizer_worker',
            '--once',
            '--poll-seconds',
            str(max(float(options['poll_seconds']), 0.1)),
        ]
        if options['job_timeout_seconds'] is not None:
            command.extend([
                '--job-timeout-seconds',
                str(float(options['job_timeout_seconds'])),
            ])
        return command

    def _run_parallel_supervisor(self, options):
        """Start isolated workers only while queued optimizer jobs exist."""
        maximum_workers = max(int(options['parallel_workers']), 1)
        children = {}
        stop_requested = [False]

        def request_stop(_signum, _frame):
            stop_requested[0] = True

        previous_handlers = {}
        for signal_name in ('SIGTERM', 'SIGINT'):
            supervisor_signal = getattr(signal, signal_name, None)
            if supervisor_signal is None:
                continue
            previous_handlers[supervisor_signal] = signal.getsignal(
                supervisor_signal,
            )
            signal.signal(supervisor_signal, request_stop)

        try:
            while not stop_requested[0]:
                for process_id, child in tuple(children.items()):
                    if child.poll() is not None:
                        children.pop(process_id, None)

                queued_jobs = OptimizerControl.objects.filter(
                    optimizer_run__status=OptimizerRun.Status.RUNNING,
                ).count()
                desired_workers = min(maximum_workers, queued_jobs)
                while len(children) < desired_workers:
                    child = subprocess.Popen(
                        self._child_worker_command(options),
                        close_fds=True,
                    )
                    children[child.pid] = child

                if options['once'] and not children:
                    return
                time.sleep(max(float(options['poll_seconds']), 0.1))
        finally:
            for supervisor_signal, previous_handler in previous_handlers.items():
                signal.signal(supervisor_signal, previous_handler)
            for child in children.values():
                if child.poll() is None:
                    child.terminate()
            for child in children.values():
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=5)

    @staticmethod
    def _advisory_lock_key(control_id):
        # PostgreSQL advisory locks are released automatically when a worker
        # process or database connection disappears. This makes a started job
        # reclaimable after a local service restart without tying it to a web
        # session or browser connection.
        return control_id.int & ((1 << 63) - 1)

    def _try_control_lock(self, control_id):
        if control_id in _HELD_CONTROL_LOCKS:
            return False
        if connection.vendor == 'postgresql':
            with connection.cursor() as cursor:
                cursor.execute(
                    'SELECT pg_try_advisory_lock(%s)',
                    [self._advisory_lock_key(control_id)],
                )
                acquired = bool(cursor.fetchone()[0])
        else:
            acquired = True
        if acquired:
            _HELD_CONTROL_LOCKS.add(control_id)
        return acquired

    def _release_control_lock(self, control_id):
        if control_id not in _HELD_CONTROL_LOCKS:
            return
        try:
            if connection.vendor == 'postgresql':
                with connection.cursor() as cursor:
                    cursor.execute(
                        'SELECT pg_advisory_unlock(%s)',
                        [self._advisory_lock_key(control_id)],
                    )
        finally:
            _HELD_CONTROL_LOCKS.discard(control_id)

    def _claim_next(self):
        with transaction.atomic():
            controls = list(
                OptimizerControl.objects.select_for_update(skip_locked=True)
                .filter(optimizer_run__status=OptimizerRun.Status.RUNNING)
                .order_by('started_at', 'created_at')
            )
            for control in controls:
                if not self._try_control_lock(control.pk):
                    continue
                if control.started_at is None:
                    control.started_at = timezone.now()
                    control.save(update_fields=['started_at'])
                return control.pk
            return None

    @staticmethod
    def _store_live_best_score(control_id, score):
        """Commit a monotonically improving best score outside the search transaction."""
        close_old_connections()
        try:
            OptimizerControl.objects.filter(pk=control_id).filter(
                Q(live_best_score__isnull=True) | Q(live_best_score__gt=score)
            ).update(
                live_best_score=score,
                progress_updated_at=timezone.now(),
            )
        finally:
            close_old_connections()

    @staticmethod
    def _check_lane_pruning(control_id):
        """Run pruning on its own short database transaction and connection."""
        close_old_connections()
        try:
            return _maybe_prune_optimizer_lane_group(control_id)
        finally:
            close_old_connections()

    def _run_control(self, control_id, *, job_timeout_seconds=None):
        control = OptimizerControl.objects.select_related(
            'schedule_version__schedule_block', 'schedule_version__domain',
            'optimizer_run__created_by', 'source_run',
        ).get(pk=control_id)
        lane_group_id = control.optimizer_run.telemetry_group_id
        wall_started_at = control.started_at or timezone.now()
        optimizer_wall_deadline = wall_started_at + timedelta(
            seconds=float(control.optimizer_run.max_runtime_seconds),
        )
        recorded_runtime_seconds = max(
            (timezone.now() - wall_started_at).total_seconds(),
            0.0,
        )
        remaining_wall_seconds = max(
            (optimizer_wall_deadline - timezone.now()).total_seconds(),
            0.0,
        )
        effective_job_timeout_seconds = min(
            float(job_timeout_seconds)
            if job_timeout_seconds is not None
            else remaining_wall_seconds + 60,
            remaining_wall_seconds + 60,
        )
        optimizer_runtime_deadline = monotonic() + max(
            float(control.optimizer_run.max_runtime_seconds)
            - recorded_runtime_seconds,
            0.0,
        )
        last_poll = [0.0]
        stopped = [False]
        progress_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix='optimizer-progress',
        )
        pruning_executor = ThreadPoolExecutor(
            max_workers=1,
            thread_name_prefix='optimizer-pruning',
        )
        pruning_future = [None]
        last_pruning_check = [0.0]
        latest_live_score = [None]
        submitted_live_score = [None]
        last_progress_publish = [0.0]
        trajectory_started = monotonic()
        trajectory_samples = []
        last_trajectory_sample_seconds = [None]

        def sample_verified_best(score, *, force=False):
            """Retain a bounded best-score trajectory without touching search."""
            if score is None:
                return
            elapsed = max(monotonic() - trajectory_started, 0.0)
            last_elapsed = last_trajectory_sample_seconds[0]
            if (
                not force
                and last_elapsed is not None
                and elapsed - last_elapsed < 30.0
            ):
                return
            row = {
                'elapsed_seconds': round(float(elapsed), 3),
                'best_verified_score': float(score),
            }
            if trajectory_samples and trajectory_samples[-1] == row:
                return
            trajectory_samples.append(row)
            last_trajectory_sample_seconds[0] = elapsed

        def publish_progress(score, *, force=False):
            if score is None:
                return
            latest_live_score[0] = score
            sample_verified_best(score, force=force)
            now = monotonic()
            if not force and now - last_progress_publish[0] < 0.75:
                return
            if not force and score == submitted_live_score[0]:
                return
            last_progress_publish[0] = now
            submitted_live_score[0] = score
            progress_executor.submit(
                self._store_live_best_score,
                control_id,
                score,
            )

        def stop_requested():
            now = monotonic()
            # ``monotonic()`` pauses while the Windows-hosted Docker VM is
            # suspended. Enforce the persisted wall-clock deadline as well so
            # a three-hour Run cannot become an overnight Run after sleep.
            if (
                timezone.now() >= optimizer_wall_deadline
                or now >= optimizer_runtime_deadline
            ):
                stopped[0] = True
                return True
            if now - last_poll[0] >= 0.5:
                current_pruning_future = pruning_future[0]
                if (
                    now - last_pruning_check[0] >= 5.0
                    and (
                        current_pruning_future is None
                        or current_pruning_future.done()
                    )
                ):
                    pruning_future[0] = pruning_executor.submit(
                        self._check_lane_pruning,
                        control_id,
                    )
                    last_pruning_check[0] = now
                stopped[0] = OptimizerControl.objects.filter(
                    pk=control_id, stop_requested=True,
                ).exists()
                last_poll[0] = now
            return stopped[0]

        alarm_supported = hasattr(signal, 'SIGALRM') and hasattr(signal, 'setitimer')
        previous_handler = None
        if alarm_supported and effective_job_timeout_seconds > 0:
            previous_handler = signal.getsignal(signal.SIGALRM)

            def timeout_handler(_signum, _frame):
                raise OptimizerJobTimeout(
                    f'Optimizer exceeded the worker safety limit of '
                    f'{effective_job_timeout_seconds:g} seconds.'
                )

            signal.signal(signal.SIGALRM, timeout_handler)
            signal.setitimer(signal.ITIMER_REAL, effective_job_timeout_seconds)
        try:
            if control.optimizer_run.run_kind in V2_RUN_KINDS:
                optimize_schedule_version_v2(
                    control.schedule_version,
                    created_by=control.optimizer_run.created_by,
                    optimizer_run=control.optimizer_run,
                    source_run=control.source_run,
                    stop_requested=stop_requested,
                    progress_callback=publish_progress,
                )
            else:
                optimize_schedule_version(
                    control.schedule_version,
                    created_by=control.optimizer_run.created_by,
                    optimizer_run=control.optimizer_run,
                    seed=control.optimizer_run.seed,
                    start_mode=control.optimizer_run.start_mode,
                    source_run=control.source_run,
                    max_runtime_seconds=control.optimizer_run.max_runtime_seconds,
                    optimization_focus=control.optimizer_run.optimization_focus,
                    adaptive_runtime=True,
                    stop_requested=stop_requested,
                    progress_callback=publish_progress,
                    isolated_run=bool(
                        getattr(settings, 'OPTIMIZER_ENABLE_PARALLEL_ISOLATION', False)
                    ),
                )
        except Exception as exc:
            failure_traceback = traceback.format_exc()
            self.stderr.write(failure_traceback)
            failed_run = OptimizerRun.objects.get(id=control.optimizer_run_id)
            debug = dict(failed_run.optimizer_debug or {})
            failure_diagnostic = dict(debug.get('failure_diagnostic') or {})
            failure_diagnostic.update({
                'terminal_status': OptimizerRun.Status.FAILED,
                'failed_at': timezone.now().isoformat(),
                'runtime_seconds': (
                    (timezone.now() - control.started_at).total_seconds()
                    if control.started_at is not None else None
                ),
                'exception_type': type(exc).__name__,
                'exception_message': str(exc),
                'traceback': failure_traceback,
                'optimizer_control_id': str(control.pk),
                'worker_hostname': socket.gethostname(),
                'worker_process_id': os.getpid(),
                'code_release': _code_release_identifier(),
                'last_reported_best_score': (
                    float(latest_live_score[0])
                    if latest_live_score[0] is not None else None
                ),
            })
            if 'configuration_snapshot' not in failure_diagnostic:
                try:
                    failure_diagnostic['configuration_snapshot'] = (
                        _failure_configuration_snapshot(
                            control.schedule_version
                        )
                    )
                except Exception as snapshot_exc:
                    failure_diagnostic['configuration_snapshot_error'] = {
                        'exception_type': type(snapshot_exc).__name__,
                        'exception_message': str(snapshot_exc),
                    }
            debug.update({
                'optimizer_engine': (
                    'V2' if failed_run.run_kind in V2_RUN_KINDS else 'V1'
                ),
                'failure_diagnostic': failure_diagnostic,
            })
            failed_run.status = OptimizerRun.Status.FAILED
            failed_run.is_active = False
            failed_run.optimizer_debug = debug
            failed_run.notes = (
                f'Background optimizer failed: {type(exc).__name__}: {exc}'
            )
            failed_run.save(update_fields=[
                'status', 'is_active', 'optimizer_debug', 'notes',
            ])
            self.stderr.write(self.style.ERROR(
                f'Optimizer Run {control.optimizer_run_id} failed: {exc}'
            ))
        finally:
            if latest_live_score[0] != submitted_live_score[0]:
                publish_progress(latest_live_score[0], force=True)
            else:
                sample_verified_best(latest_live_score[0], force=True)
            progress_executor.shutdown(wait=True)
            pruning_executor.shutdown(wait=True)
            OptimizerRun.objects.filter(pk=control.optimizer_run_id).update(
                trajectory_telemetry=trajectory_samples,
            )
            if alarm_supported and effective_job_timeout_seconds > 0:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous_handler)
            OptimizerControl.objects.filter(pk=control_id).delete()
            _finalize_optimizer_lane_group(lane_group_id)

    def handle(self, *args, **options):
        if int(options['parallel_workers']) > 1:
            return self._run_parallel_supervisor(options)
        next_trade_cleanup = 0.0
        next_request_audit_cleanup = 0.0
        while True:
            now = monotonic()
            if now >= next_trade_cleanup:
                expire_started_trade_activity()
                next_trade_cleanup = now + 30.0
            if now >= next_request_audit_cleanup:
                ScheduleRequestBulkOperation.objects.filter(
                    expires_after__lt=timezone.localdate(),
                ).delete()
                next_request_audit_cleanup = now + 3600.0
            control_id = self._claim_next()
            if control_id is not None:
                self.stdout.write(f'Running or resuming optimizer job {control_id}')
                try:
                    self._run_control(
                        control_id,
                        job_timeout_seconds=options['job_timeout_seconds'],
                    )
                finally:
                    self._release_control_lock(control_id)
                if options['once']:
                    return
                continue
            if options['once']:
                return
            time.sleep(max(options['poll_seconds'], 0.1))
