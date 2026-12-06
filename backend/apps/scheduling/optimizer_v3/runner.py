"""V3 Build workflow with independently verified, recoverable schedules."""

from copy import copy
from contextlib import contextmanager
from decimal import Decimal
from time import monotonic
import socket

from django.db import OperationalError, transaction
from django.utils import timezone

from .. import optimizer as official
from ..block_user_planning import apply_block_user_plans
from ..models import ContractUserAssignment, OptimizerLaneSearch, OptimizerRun, ScheduleShiftAssignment
from ..optimizer_assignment_snapshot import canonical_assignment_snapshot, prepare_authoritative_requests
from ..optimizer_lineage import completed_optimizer_lineage
from ..optimizer_revisions import configuration_digest, configured_scoring_revision
from ..optimizer_v2_runner import _failure_configuration_snapshot, _stable_configuration_snapshot
from ..run_state import assignments_for_viewed_run
from . import REVISION, RUN_KIND
from .adaptive import Adaptive
from .global_assignment import SearchStopped


class V3CheckpointSaveDeadlocked(Exception):
    """The final transaction rolled back and its verified checkpoint is still durable."""


@contextmanager
def _checkpoint_save_transaction():
    try:
        with transaction.atomic():
            yield
    except OperationalError as exc:
        if getattr(exc.__cause__, 'sqlstate', None) != '40P01':
            raise
        raise V3CheckpointSaveDeadlocked from exc


Mode = OptimizerRun.StartMode


def source_rows(version, source, mode):
    if mode == Mode.ORIGINAL_PUBLISHED_SCHEDULE:
        return version.original_published_snapshot["assignments"]
    rows = assignments_for_viewed_run(version, source)
    if mode == Mode.FRESH_FILL:
        rows = rows.filter(assignment_source="MANUAL", is_locked=True)
    return rows.order_by("shift_instance_id", "physician_id")


def exclusions(version, source, mode):
    if mode == Mode.ORIGINAL_PUBLISHED_SCHEDULE:
        return version.original_published_snapshot.get("locked_open_shift_instance_ids", []), []
    if source is not None:
        return source.locked_open_shift_instance_ids or [], source.suppressed_shift_instance_ids or []
    return list(version.shift_instances.filter(is_locked_open=True).values_list("pk", flat=True)), []


def launch_digest(version, source, mode=Mode.CURRENT_SCHEDULE):
    snapshot = _stable_configuration_snapshot(_failure_configuration_snapshot(version))
    snapshot["block_user_plans"] = version.schedule_block.user_planning_settings
    rows = source_rows(version, source, mode)
    snapshot["source_assignments"] = rows if mode == Mode.ORIGINAL_PUBLISHED_SCHEDULE else list(
        rows.values("shift_instance_id", "physician_id", "assignment_source", "is_locked"))
    locked_open, suppressed = exclusions(version, source, mode)
    snapshot["locked_open"] = sorted(locked_open)
    snapshot["suppressed"] = sorted(suppressed)
    if mode != Mode.CURRENT_SCHEDULE:
        snapshot["start_mode"] = mode
    return configuration_digest(snapshot)


class SearchShifts(list):
    """Search capacities and the original capacities used by the official scorer."""

    def __init__(self, shifts, excluded):
        super().__init__(copy(s) if s.id in excluded else s for s in shifts)
        self.for_scoring = shifts
        self.expected_coverage = 0
        for shift in self:
            if shift.id in excluded:
                self.expected_coverage += shift.required_staffing * official.COVERAGE_PENALTY
                shift.required_staffing = 0


def load_context(version, source, mode=Mode.CURRENT_SCHEDULE):
    shifts = list(official._version_shift_instances_queryset(version).select_related(
        "facility", "shift_template",
    ).order_by("date", "facility__name", "start_datetime", "id"))
    rows = list(source_rows(version, source, mode))
    if mode == Mode.ORIGINAL_PUBLISHED_SCHEDULE:
        rows = [ScheduleShiftAssignment(
            shift_instance_id=row["shift_instance_id"], physician_id=row["physician_id"],
            assignment_source=row.get("assignment_source", "OPTIMIZER"), is_locked=row.get("is_locked", False),
        ) for row in rows]
    locked_open, suppressed = exclusions(version, source, mode)
    excluded = set(locked_open) | set(suppressed)
    contracts = list(ContractUserAssignment.objects.filter(
        domain=version.domain, contract__active=True, physician__active=True,
    ).select_related("physician__user", "contract").prefetch_related("contract__facilities").order_by(
        "physician__display_name", "physician__user__last_name", "physician__user__first_name", "physician_id",
    ))
    contracts = apply_block_user_plans(contracts, version.schedule_block)
    people = [row.physician for row in contracts]
    contract_map = {row.physician_id: row.contract for row in contracts}
    official._attach_published_boundary_context(
        version, shifts, {p: c for p, c in contract_map.items() if not c.manual_assignment_only},
    )
    divisor = Decimal(len(people) or 1)
    hours = sum(official._shift_hours(s) * s.required_staffing for s in shifts) / divisor
    slots = sum(s.required_staffing for s in shifts) / divisor
    targets = {p: official._version_contract_target(version, p, c, hours, slots)
               for p, c in contract_map.items()}
    for p, contract in contract_map.items():
        if contract.manual_assignment_only:
            targets[p] = dict(units="HOURS", target=Decimal(0), minimum=Decimal(0), maximum=Decimal(0), rules=[])
    manual_only = {p for p, contract in contract_map.items() if contract.manual_assignment_only}
    shift_ids = {s.id for s in shifts}
    if any(row.shift_instance_id not in shift_ids for row in rows):
        raise ValueError("The selected source references a shift outside this block.")
    source_locks = {(row.shift_instance_id, row.physician_id) for row in rows if row.is_locked}
    if any(i in excluded for i, _ in source_locks):
        raise ValueError("A locked assignment occupies a shift that must stay open.")
    active = [s for s in shifts if s.id not in excluded]
    input_pairs = {(row.shift_instance_id, row.physician_id) for row in rows}
    rows, normalization = canonical_assignment_snapshot(rows, active, source, manual_only)
    rows = [row for row in rows if row.physician_id in contract_map and
            (row.physician_id not in manual_only or row.assignment_source == "MANUAL")]
    state = {s.id: [] for s in shifts}
    for row in rows:
        state[row.shift_instance_id].append(row.physician_id)
    locks = {(row.shift_instance_id, row.physician_id) for row in rows if row.is_locked}
    if locks != source_locks:
        raise ValueError("The selected source has conflicting locked assignments.")
    manual = {(row.shift_instance_id, row.physician_id) for row in rows if row.assignment_source == "MANUAL"}
    protected = locks | {(i, p) for i, p in manual if p in manual_only}
    prepared = prepare_authoritative_requests(
        version, instances=active, state=state, manual_pairs=protected, assignments=rows,
        manual_assignment_only_physician_ids=manual_only, optimizer_run=None,
        created_by=None, persist_new_rows=False,
    )
    if prepared.manual_only_request_conflicts:
        raise ValueError(f"Manual-only Shift On conflict: {prepared.manual_only_request_conflicts[0]}")
    seeded = {(row.shift_instance_id, row.physician_id) for row in prepared.manual_only_request_assignment_rows}
    locks.update(seeded)
    manual.update(seeded)
    requests = prepared.requests_by_physician_date
    shifts = SearchShifts(shifts, excluded)
    shifts.source_reconciled = (normalization["duplicate_rows_discarded"] > 0 or
                                input_pairs != {(i, p) for i, owners in state.items() for p in owners})
    ctx = (shifts, people, state, targets, contract_map, requests, official._eligibility_map(contracts),
           {p: official._minimum_rest_hours(c) for p, c in contract_map.items()})
    return ctx, locks, manual


def unpack(pairs, shifts):
    state = {s.id: [] for s in shifts}
    for i, p in pairs:
        state[i].append(p)
    return state


def fill_source_vacancies(engine, deadline):
    """Try to complete the selected source without moving its existing assignments."""
    state = dict(engine.source)
    missing_days = sorted({s.date for s in engine.shifts if len(state[s.id]) < s.required_staffing})
    for day in missing_days:
        if engine.interrupted() or monotonic() >= deadline:
            return None
        adjacent = {}
        for shift in engine.shifts:
            if shift.date != day and abs((shift.date - day).days) <= 1:
                for owner in state[shift.id]:
                    adjacent.setdefault(owner, []).append(shift)
        result = engine.daily(day, adjacent, True, min(2, deadline-monotonic()), keep_source=True)
        if result is None:
            return None
        owners_by_shift = result[0]
        if any(not set(state[i]).issubset(owners) for i, owners in owners_by_shift.items()):
            return None
        state.update(owners_by_shift)
    return state


def ensure_counts(state, shifts):
    if any(len(state[s.id]) != s.required_staffing or len(set(state[s.id])) != len(state[s.id]) for s in shifts):
        raise ValueError("The verified V3 schedule does not have the required staffing.")


def score_key(metric):
    return [str(metric["score"]), str(official._spread_priority_value(metric)),
            str(official._proportionality_priority_value(metric))]


def run_v3(control, stop_requested, progress_callback):
    run, source, version = control.optimizer_run, control.source_run, control.schedule_version
    legacy_final_save = run.optimizer_revision in ("v3.local-adaptive.2", "v3.local-adaptive.3") and (
        run.optimizer_debug or {}).get("v3_pending_save")
    if (run.run_kind != RUN_KIND
            or (run.optimizer_revision != REVISION and not legacy_final_save) or run.scoring_revision != configured_scoring_revision()):
        raise ValueError("This worker cannot execute the pinned V3 revision.")
    mode = run.start_mode
    if (mode == Mode.CURRENT_SCHEDULE and source is None) or (source and (
        source.status != OptimizerRun.Status.COMPLETED or source.schedule_version_id != version.pk
    )):
        raise ValueError("Select a completed Run in this block for the V3 continuation.")
    if mode not in Mode.values or launch_digest(version, source, mode) != run.configuration_digest:
        raise ValueError("The source or scoring inputs changed after this V3 lane was queued.")
    ctx, locks, manual = load_context(version, source, mode)
    clock_start = monotonic()
    elapsed_before = max(0, (timezone.now() - control.started_at).total_seconds())
    start = clock_start - elapsed_before
    engine = Adaptive(ctx, locks, run.seed)
    engine.focus = run.optimization_focus
    engine.interrupted = stop_requested
    continue_source = mode != Mode.FRESH_FILL and all(len(ctx[2][s.id]) == s.required_staffing for s in ctx[0])
    source_report = official.build_violation_report(version, source) if mode == Mode.CURRENT_SCHEDULE else None
    if mode == Mode.ORIGINAL_PUBLISHED_SCHEDULE:
        published = unpack(((row["shift_instance_id"], row["physician_id"])
                            for row in source_rows(version, source, mode)), ctx[0])
        metric = official._score_schedule(ctx[0].for_scoring, ctx[1], published, *ctx[3:])
        source_report = {"total_score": float(metric["score"]),
                         "score_breakdown": {k:float(v) for k,v in metric["breakdown"].items()}}
    rebuild_invalid_source = source_report and (
        source_report["score_breakdown"]["overlap_score"] or source_report["score_breakdown"]["invalid_assignment_score"])
    if rebuild_invalid_source:
        continue_source = False
    debug = run.optimizer_debug or {}
    checkpoint = debug.get("v3_checkpoint")
    pending_save = debug.get("v3_pending_save")
    if pending_save is not None and checkpoint is None:
        raise ValueError("A pending V3 save is missing its verified checkpoint.")
    boundary = configuration_digest({"boundary": sorted(
        (p, s.id, s.start_datetime.isoformat(), s.end_datetime.isoformat()) for p, history in
        official._published_boundary_context(ctx[0]).items() for s in history)})
    state = unpack(checkpoint["pairs"], ctx[0]) if checkpoint else ctx[2]
    topped_up = False
    if not checkpoint and not continue_source and mode != Mode.FRESH_FILL and not rebuild_invalid_source:
        completed = fill_source_vacancies(engine, start + run.max_runtime_seconds)
        if completed is not None:
            state, continue_source, topped_up = completed, True, True
    saved = engine.authoritative(state) if checkpoint or continue_source else None
    if source_report and continue_source and not checkpoint and not topped_up and not ctx[0].source_reconciled:
        if (float(saved["score"]) != source_report["total_score"] or
                {k:float(v) for k,v in saved["breakdown"].items()} != source_report["score_breakdown"]):
            raise ValueError("V3 source certification disagrees with the ATLAS violation report.")
    if saved is not None:
        ensure_counts(state, ctx[0])
    if checkpoint and (checkpoint["rank"] != score_key(saved) or checkpoint["boundary"] != boundary):
        raise ValueError("V3 could not reproduce the pre-restart checkpoint.")
    rank = tuple(map(Decimal, score_key(saved))) if saved else None
    baseline = checkpoint.get("initial") if checkpoint else None
    if checkpoint and baseline is None:
        # A revision 2 checkpoint always started from a complete saved Run.
        if not continue_source:
            raise ValueError("The V3 checkpoint is missing its initial verified score.")
        initial = engine.authoritative(ctx[2])
        baseline = dict(rank=score_key(initial), breakdown={k:float(v) for k,v in initial["breakdown"].items()})
    restarts = int(debug.get("restart_count", 0)) + int(checkpoint is not None)
    takeover = ({"elapsed_seconds": monotonic()-start, "score":float(saved["score"]),
                 "assignment_digest":configuration_digest({"pairs":checkpoint["pairs"]})}
                if checkpoint else None)
    resumed = [*(debug.get("resumed") or []), *([takeover] if takeover else [])]
    pending = [saved]
    evaluations = checkpoint.get("evaluations", 0) if checkpoint else 0
    improvements = checkpoint.get("improvements", 0) if checkpoint else 0
    def checkpoint_state(point, candidate, initial=False):
        nonlocal checkpoint, rank, baseline, improvements
        metric = pending[0]
        key = score_key(metric)
        value = tuple(map(Decimal, key))
        if checkpoint and value >= rank:
            return
        ensure_counts(candidate, ctx[0])
        pairs = sorted((i,p) for i,owners in candidate.items() for p in owners)
        first = baseline is None
        if first:
            baseline = dict(rank=key, breakdown={k:float(v) for k,v in metric["breakdown"].items()})
        seconds = round(monotonic() - start, 3)
        score_seconds = seconds
        if checkpoint:
            if value[0] < rank[0]:
                improvements += 1
            else:
                score_seconds = checkpoint.get("score_seconds", checkpoint["seconds"])
        checkpoint = dict(pairs=pairs, rank=key, initial=baseline, seconds=seconds, boundary=boundary,
                          score_seconds=score_seconds, evaluations=evaluations, improvements=improvements)
        rank = value
        OptimizerRun.objects.filter(pk=run.pk,status="RUNNING").update(
            initial_score=source_report["total_score"] if source_report else Decimal(baseline["rank"][0]),
            optimizer_debug={"v3_checkpoint":checkpoint,
            "restart_count":restarts, "resumed":resumed, "worker":socket.gethostname()})
        progress_callback(metric["score"], force=first or initial)
    if checkpoint:
        OptimizerRun.objects.filter(pk=run.pk).update(optimizer_debug={**debug,"restart_count":restarts,
            "resumed":resumed,"worker":socket.gethostname()})
        progress_callback(saved["score"], force=True)
    elif continue_source:
        checkpoint_state(None, state, initial=True)
    engine.source=state
    def record_metric(metric, candidate):
        nonlocal evaluations
        evaluations += 1
        pending[0]=metric
    engine.on_candidate=record_metric
    engine.on_improvement=checkpoint_state
    if pending_save is None:
        try:
            engine.run(run.max_runtime_seconds, continuation=continue_source or checkpoint is not None, clock_start=start)
        except SearchStopped:
            pass
    if checkpoint is None:
        raise ValueError("V3 stopped before it found a complete legal schedule.")
    first_complete_score = Decimal(baseline["rank"][0])
    initial_score = Decimal(str(source_report["total_score"])) if source_report else first_complete_score
    final_state = unpack(checkpoint["pairs"], ctx[0])
    final_metric = engine.authoritative(final_state)
    if score_key(final_metric) != checkpoint["rank"] or final_metric["score"] > first_complete_score:
        raise ValueError("The final V3 schedule failed checkpoint verification.")
    if pending_save is None:
        elapsed = monotonic() - start
        reason = ("score_zero" if final_metric["score"] == 0 else "runtime_limit" if elapsed >= run.max_runtime_seconds - 1
                  else "user_requested" if stop_requested() else "search_finished")
        pending_save = {
            "runtime_seconds": elapsed,
            "stopped_reason": reason,
            "evaluations": evaluations,
            "improvements": improvements,
            "distribution_attempts": engine.stats.get("distribution_attempts", 0),
            "distribution_neutral_improvements": engine.stats.get("distribution_neutral_improvements", 0),
        }
        # Commit the checkpoint and its finish metadata before starting the
        # assignment transaction. Both survive a rollback or worker restart.
        OptimizerRun.objects.filter(pk=run.pk, status="RUNNING").update(optimizer_debug={
            **debug, "v3_checkpoint": checkpoint, "v3_pending_save": pending_save,
            "restart_count": restarts, "resumed": resumed, "worker": socket.gethostname(),
        })
    elapsed = pending_save["runtime_seconds"]
    reason = pending_save["stopped_reason"]
    with _checkpoint_save_transaction():
        run = OptimizerRun.objects.select_for_update().get(pk=run.pk)
        version.refresh_from_db()
        if source is not None:
            source.refresh_from_db()
        if launch_digest(version, source, mode) != run.configuration_digest:
            raise ValueError("The tested inputs changed. The lane cannot certify its schedule against the new data.")
        new_rows = [ScheduleShiftAssignment(
            shift_instance_id=i, physician_id=p, optimizer_run=run, created_by_id=run.created_by_id,
            assignment_source="MANUAL" if (i,p) in manual else "OPTIMIZER", is_locked=(i,p) in locks,
        ) for i,p in checkpoint["pairs"]]
        ScheduleShiftAssignment.objects.bulk_create(new_rows, batch_size=500)
        summary, report = official.recalculate_schedule_version_score(version, run)
        if (report["total_score"] != float(final_metric["score"]) or
            report["score_breakdown"] != {k:float(v) for k,v in final_metric["breakdown"].items()}):
            raise ValueError("Reopening the V3 assignments produced a different official score.")
        run.refresh_from_db()
        score_seconds = checkpoint.get("score_seconds", checkpoint["seconds"])
        lineage=completed_optimizer_lineage(run, runtime_seconds=elapsed,initial_score=initial_score,
            final_score=final_metric["score"],stopped_reason=reason,search_started_elapsed_seconds=0,
            search_result={"best_authoritative_checkpoint":{"elapsed_seconds":score_seconds}})
        if run.start_mode == Mode.FRESH_FILL and run.is_internal_lane:
            lineage["lineage_fresh_fill_run_number"] = OptimizerLaneSearch.objects.values_list(
                "public_run_number", flat=True).get(pk=run.telemetry_group_id)
        summary.update(optimizer_engine="V3", start_mode=mode, optimizer_revision=run.optimizer_revision, optimizer_run_id=run.pk,
            optimizer_run_number=run.run_number, source_run_id=run.started_from_run_id,source_run_number=run.started_from_run_number,
            source_rescored_score=source_report["total_score"] if source_report else None,
            initial_score=float(initial_score),optimization_focus=run.optimization_focus,
            initial_score_breakdown=source_report["score_breakdown"] if source_report else baseline["breakdown"],
            first_complete_score=float(first_complete_score),runtime_seconds=elapsed,stopped_reason=reason,
            assignments_made=len(new_rows), iterations_run=pending_save.get("evaluations"),
            improvement_count=pending_save.get("improvements"),
            best_verified_seconds=score_seconds,best_rank_seconds=checkpoint["seconds"],restart_count=restarts,resumed=resumed,
            best_rank=checkpoint["rank"], first_complete_rank=baseline["rank"],
            source_rank=baseline["rank"] if (continue_source and not topped_up and not ctx[0].source_reconciled) else None,
            distribution_attempts=pending_save["distribution_attempts"],
            distribution_neutral_improvements=pending_save["distribution_neutral_improvements"])
        for k,v in lineage.items():
            setattr(run,k,v)
        run.optimizer_summary=summary
        run.optimizer_debug={}
        run.completion_score=run.final_score
        run.completion_score_breakdown=run.score_breakdown
        run.completion_scoring_revision=run.scoring_revision
        run.status=OptimizerRun.Status.COMPLETED
        run.save(update_fields=["optimizer_summary","optimizer_debug","completion_score","completion_score_breakdown",
                                "completion_scoring_revision","status",*lineage])
