from datetime import timedelta
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone

from .management.commands.benchmark_optimizer_scale import (
    Command as FixtureCommand,
    SCALE_PROFILES,
)
from .management.commands.run_optimizer_worker import (
    Command as WorkerCommand,
    _finalize_optimizer_lane_group,
    _maybe_prune_optimizer_lane_group,
)
from .models import OptimizerControl, OptimizerLaneSearch, OptimizerRun
from .optimizer_v3 import RUN_KIND as V3_RUN_KIND


class OptimizerLanePruningTests(TestCase):
    def setUp(self):
        self.version = FixtureCommand()._build_fixture(
            SCALE_PROFILES[0], shifts_per_day=1,
        )
        self.user = User.objects.create_user('lane-owner', is_staff=True)
        self.group_id = uuid4()
        self.search = OptimizerLaneSearch.objects.create(
            id=self.group_id,
            schedule_version=self.version,
            created_by=self.user,
            public_run_number=1,
            lane_count=6,
        )
        self.runs = []
        self.controls = []
        for index, score in enumerate((100, 200, 300, 400, 500, 600), start=1):
            run = OptimizerRun.objects.create(
                schedule_version=self.version,
                run_number=index,
                created_by=self.user,
                status=OptimizerRun.Status.RUNNING,
                telemetry_group_id=self.group_id,
                is_internal_lane=True,
                lane_index=index,
            )
            control = OptimizerControl.objects.create(
                token=uuid4(),
                schedule_version=self.version,
                created_by=self.user,
                optimizer_run=run,
                started_at=timezone.now() - timedelta(minutes=16),
                live_best_score=score,
            )
            self.runs.append(run)
            self.controls.append(control)

    def test_prunes_only_current_worst_lane_at_each_checkpoint(self):
        pruned_id = _maybe_prune_optimizer_lane_group(
            self.controls[0].pk,
        )

        self.assertEqual(pruned_id, self.runs[-1].id)
        self.controls[-1].refresh_from_db()
        self.runs[-1].refresh_from_db()
        self.assertTrue(self.controls[-1].stop_requested)
        self.assertEqual(self.runs[-1].lane_prune_checkpoint_minutes, 15)
        self.assertEqual(
            OptimizerControl.objects.filter(stop_requested=True).count(),
            1,
        )

        OptimizerControl.objects.filter(pk=self.controls[-1].pk).delete()
        OptimizerRun.objects.filter(pk=self.runs[-1].pk).update(
            status=OptimizerRun.Status.COMPLETED,
            final_score=600,
        )
        OptimizerControl.objects.filter(
            optimizer_run__telemetry_group_id=self.group_id,
        ).update(started_at=timezone.now() - timedelta(minutes=21))

        second_pruned_id = _maybe_prune_optimizer_lane_group(
            self.controls[0].pk,
        )
        self.assertEqual(second_pruned_id, self.runs[-2].id)

    def test_does_not_prune_before_every_remaining_lane_reaches_checkpoint(self):
        self.controls[0].started_at = timezone.now() - timedelta(minutes=14)
        self.controls[0].save(update_fields=['started_at'])

        self.assertIsNone(
            _maybe_prune_optimizer_lane_group(self.controls[1].pk),
        )
        self.assertFalse(
            OptimizerControl.objects.filter(stop_requested=True).exists(),
        )

    def test_finalizer_promotes_only_lowest_penalty_terminal_lane(self):
        OptimizerControl.objects.filter(
            optimizer_run__telemetry_group_id=self.group_id,
        ).delete()
        for index, run in enumerate(self.runs):
            OptimizerRun.objects.filter(pk=run.pk).update(
                status=OptimizerRun.Status.COMPLETED,
                final_score=1000 - index * 100,
                optimizer_summary={
                    'lane': index + 1,
                    'optimizer_run_number': run.run_number,
                    'stopped_reason': 'runtime_limit',
                },
            )
        OptimizerRun.objects.filter(pk=self.runs[0].pk).update(
            lane_prune_checkpoint_minutes=15,
        )

        winner_id = _finalize_optimizer_lane_group(self.group_id)

        winner = OptimizerRun.objects.get(pk=winner_id)
        self.search.refresh_from_db()
        self.version.refresh_from_db()
        self.assertEqual(winner.id, self.runs[-1].id)
        self.assertEqual(winner.run_number, 1)
        self.assertTrue(winner.is_active)
        self.assertTrue(winner.lane_group_winner)
        self.assertFalse(winner.is_internal_lane)
        self.assertIsNone(winner.lane_index)
        self.assertEqual(self.search.winner_id, winner.id)
        self.assertEqual(
            self.search.status,
            OptimizerLaneSearch.Status.COMPLETED,
        )
        self.assertEqual(len(self.search.lane_telemetry), 6)
        self.assertEqual(self.version.optimizer_summary['lane'], 6)
        self.assertEqual(self.version.optimizer_summary['optimizer_run_number'], 1)
        self.assertEqual(
            self.search.lane_telemetry[0]['stopped_reason'],
            'lane_pruned',
        )
        self.assertEqual(
            self.search.lane_telemetry[-1]['stopped_reason'],
            'runtime_limit',
        )
        self.assertEqual(
            OptimizerRun.objects.filter(
                telemetry_group_id=self.group_id,
            ).count(),
            1,
        )

    def test_idle_worker_recovers_v3_once_after_restart(self):
        lanes = OptimizerRun.objects.filter(telemetry_group_id=self.group_id)
        lanes.update(run_kind=V3_RUN_KIND, status=OptimizerRun.Status.COMPLETED, final_score=100)
        lanes.filter(pk=self.runs[2].pk).update(final_score=50)
        # The winning worker died after its lane save, before releasing its control.
        OptimizerControl.objects.exclude(pk=self.controls[2].pk).delete()
        for _ in range(2):
            WorkerCommand().handle(once=True, parallel_workers=1, poll_seconds=0.1)
        self.search.refresh_from_db()
        self.assertEqual(self.search.status, OptimizerLaneSearch.Status.COMPLETED)
        self.assertEqual(self.search.winner_id, self.runs[2].pk)
        self.assertEqual(lanes.count(), 1)
        self.assertFalse(OptimizerControl.objects.exists())
        self.assertEqual(len(self.search.lane_telemetry), 6)

    def test_idle_recovery_requires_all_terminal_v3_lanes(self):
        lanes = OptimizerRun.objects.filter(telemetry_group_id=self.group_id)
        OptimizerControl.objects.all().delete()
        lanes.update(run_kind='OPTIMIZER_V2', status=OptimizerRun.Status.COMPLETED, final_score=100)
        WorkerCommand().handle(once=True, parallel_workers=1, poll_seconds=0.1)
        lanes.update(run_kind=V3_RUN_KIND)
        lanes.filter(pk=self.runs[-1].pk).update(status=OptimizerRun.Status.RUNNING)
        WorkerCommand().handle(once=True, parallel_workers=1, poll_seconds=0.1)
        self.search.refresh_from_db()
        self.assertEqual(self.search.status, OptimizerLaneSearch.Status.RUNNING)
        self.assertIsNone(self.search.winner_id)
        self.assertEqual(lanes.count(), 6)

    @override_settings(ATLAS_DEFAULT_OPTIMIZER_ENGINE='V2')
    def test_v2_rollback_still_recovers_finished_v3_lanes(self):
        OptimizerControl.objects.all().delete()
        OptimizerRun.objects.filter(telemetry_group_id=self.group_id).update(
            run_kind=V3_RUN_KIND, status=OptimizerRun.Status.COMPLETED, final_score=100,
        )
        WorkerCommand().handle(once=True, parallel_workers=1, poll_seconds=0.1)
        self.search.refresh_from_db()
        self.assertEqual(self.search.status, OptimizerLaneSearch.Status.COMPLETED)
        self.assertEqual(self.search.winner_id, self.runs[0].pk)

    @skipUnless(connection.vendor == 'postgresql', 'Checks a PostgreSQL transaction abort.')
    def test_v3_promotion_rollback_keeps_every_finalist_for_idle_retry(self):
        lanes = OptimizerRun.objects.filter(telemetry_group_id=self.group_id)
        lanes.update(run_kind=V3_RUN_KIND, status=OptimizerRun.Status.COMPLETED, final_score=100)
        OptimizerControl.objects.all().delete()

        def abort_group_completion(*args, **kwargs):
            with connection.cursor() as cursor:
                cursor.execute("DO $$ BEGIN RAISE EXCEPTION 'test rollback' USING ERRCODE='40P01'; END $$")

        with patch.object(OptimizerLaneSearch, 'save', side_effect=abort_group_completion):
            WorkerCommand().handle(once=True, parallel_workers=1, poll_seconds=0.1)
        self.search.refresh_from_db()
        self.assertIsNone(self.search.winner_id)
        self.assertEqual(self.search.status, OptimizerLaneSearch.Status.RUNNING)
        self.assertEqual(lanes.filter(is_internal_lane=True).count(), 6)

        WorkerCommand().handle(once=True, parallel_workers=1, poll_seconds=0.1)
        self.search.refresh_from_db()
        self.assertEqual(self.search.status, OptimizerLaneSearch.Status.COMPLETED)
        self.assertEqual(self.search.winner_id, self.runs[0].pk)
        self.assertEqual(lanes.count(), 1)

    def test_finalizer_removes_all_internal_lanes_when_none_is_valid(self):
        OptimizerControl.objects.filter(
            optimizer_run__telemetry_group_id=self.group_id,
        ).delete()
        OptimizerRun.objects.filter(
            telemetry_group_id=self.group_id,
        ).update(status=OptimizerRun.Status.FAILED)

        winner_id = _finalize_optimizer_lane_group(self.group_id)

        self.assertIsNone(winner_id)
        self.search.refresh_from_db()
        self.assertEqual(self.search.status, OptimizerLaneSearch.Status.FAILED)
        self.assertEqual(len(self.search.lane_telemetry), 6)
        self.assertFalse(
            OptimizerRun.objects.filter(telemetry_group_id=self.group_id).exists()
        )
