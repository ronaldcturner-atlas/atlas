from collections import Counter, OrderedDict, defaultdict, deque
from bisect import bisect_left, bisect_right
from contextvars import ContextVar
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
from datetime import time as datetime_time, timedelta
from itertools import islice
from heapq import nsmallest
from functools import lru_cache
import random
from time import monotonic
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from ortools.sat.python import cp_model
from .search_budget import SearchBudget
from .block_user_planning import apply_block_user_plans, block_workload_override

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    ContractUserAssignment,
    OptimizerRun,
    ScheduleBlock,
    ScheduleRequest,
    ScheduleShiftAssignment,
    ScheduleShiftInstance,
    ScheduleVersion,
)
from .run_state import assignments_for_viewed_run
from .optimizer_assignment_snapshot import (
    canonical_assignment_snapshot,
    prepare_assignment_snapshot,
    prepare_authoritative_requests,
    state_from_assignments as _state_from_assignments,
    version_shift_instances_queryset as _version_shift_instances_queryset,
)
from .optimizer_run_context import prepare_optimizer_run
from .optimizer_revisions import configured_scoring_revision
from .optimizer_v1_constructor import (
    build_night_blocks as build_night_blocks_v1,
    fill_open_instances as fill_open_instances_v1,
)


_FULL_SCORE_EVALUATIONS = ContextVar('optimizer_full_score_evaluations', default=0)
_SCORE_CACHE = ContextVar('optimizer_score_cache', default=None)
_SCORE_CACHE_HITS = ContextVar('optimizer_score_cache_hits', default=0)
_SCORE_CACHE_MISSES = ContextVar('optimizer_score_cache_misses', default=0)
_SCORE_CACHE_EVICTIONS = ContextVar('optimizer_score_cache_evictions', default=0)


COVERAGE_PENALTY = 1000
REST_VIOLATION_PENALTY = 10000
OVERLAP_VIOLATION_PENALTY = 10000
FACILITY_ELIGIBILITY_PENALTY = 10000
INACTIVE_PHYSICIAN_PENALTY = 10000
DEFAULT_MIN_REST_HOURS = Decimal('10')
DEFAULT_MAX_CONSECUTIVE_DAYS = 5
DEFAULT_CONSECUTIVE_DAYS_PENALTY = Decimal('500')
DEFAULT_MAX_SAME_SHIFT_STREAK = 2
DEFAULT_SAME_SHIFT_PENALTY = Decimal('2000')
DEFAULT_MAX_CONSECUTIVE_NIGHTS = 4
DEFAULT_CONSECUTIVE_NIGHTS_PENALTY = Decimal('500')
DEFAULT_NIGHT_BALANCE_PENALTY = Decimal('100')
DEFAULT_NIGHT_BLOCK_EXTENSION_BONUS = Decimal('2000')
DEFAULT_NIGHT_MINIMUM_PRIORITY_BONUS = Decimal('50000')
DEFAULT_WORKLOAD_RULE_PENALTY = Decimal('100')
DEFAULT_WEEKEND_BALANCE_PENALTY = Decimal('100')
DEFAULT_FACILITY_PROPORTIONALITY_WEIGHT = Decimal('50')
DEFAULT_TIME_PROPORTIONALITY_WEIGHT = Decimal('50')
FACILITY_PROPORTIONALITY_PRIORITY_WEIGHT = Decimal('0.40')
TIME_PROPORTIONALITY_PRIORITY_WEIGHT = Decimal('0.60')
PROPORTIONALITY_TARGET_QUALITY = Decimal('0.85')
PROPORTIONALITY_REASONABLE_QUALITY = Decimal('0.70')
ZERO_SHIFT_UNDERUTILIZATION_PENALTY = Decimal('5000')
DEFAULT_REQUEST_WEIGHTS = {
    ScheduleRequest.Weight.LOW: 10,
    ScheduleRequest.Weight.MEDIUM: 30,
    ScheduleRequest.Weight.HIGH: 90,
    ScheduleRequest.Weight.FIXED: 250,
}
MAX_PHASE_PASSES = 25
MAX_CANDIDATES_PER_REPAIR = 250
MAX_GENERAL_SWAPS = 25000
SAFE_BASELINE_PHASE_PASSES = 1
SAFE_BASELINE_CANDIDATES_PER_REPAIR = 40
SAFE_BASELINE_GENERAL_SWAPS = 50
MAX_RUNTIME_SECONDS = 120 * 60
ZERO_GAIN_PIPELINE_EPOCHS_BEFORE_DEEP_RESTART = 2
ZERO_GAIN_PIPELINE_EPOCHS_BEFORE_STOP = 4
MAX_DEEP_PIPELINE_EPOCH_RESTARTS = 2
STRUCTURAL_DEEP_RESTART_MIN_REMAINING_SECONDS = 15 * 60
STRUCTURAL_DEEP_RESTART_MIN_REMAINING_RATIO = 0.25
STRUCTURAL_DEEP_RESTART_MIN_REPAIRABLE_PENALTY = Decimal('10000')
REPAIRABLE_SCORE_COMPONENTS = (
    'workload_score',
    'request_score',
    'circadian_score',
    'same_shift_score',
    'shift_rule_score',
    'night_score',
    'weekend_score',
    'consecutive_days_score',
)
NIGHT_BLOCK_BUILDER_ENABLED = False
NIGHT_BLOCK_BUILDER_DISABLED_REASON = 'Disabled after runtime regression'
# Keep the inexpensive structural guidance even while the exhaustive block
# constructor is disabled.  A fresh fill otherwise treats hundreds of night
# slots as unrelated assignments and leaves local search with a prohibitively
# large number of broken night blocks to repair.
NIGHT_CONSTRUCTION_HEURISTICS_ENABLED = True
SCORE_CACHE_MAX_ENTRIES = 128


def _score_cache_key(state, include_internal_night_heuristics=False):
    """Encode an assignment state exactly and independently of dict/list order.

    The cache is scoped to one optimizer invocation, where instances, rules,
    contracts, requests, and eligibility are immutable. Keeping the complete
    encoded state in the key avoids relying on a hash collision assumption.
    """
    encoded = bytearray()
    for instance_id, physician_ids in sorted(state.items()):
        encoded.extend(int(instance_id).to_bytes(8, 'big', signed=False))
        normalized_physician_ids = sorted(int(value) for value in physician_ids)
        encoded.extend(len(normalized_physician_ids).to_bytes(4, 'big', signed=False))
        for physician_id in normalized_physician_ids:
            encoded.extend(physician_id.to_bytes(8, 'big', signed=False))
    return bool(include_internal_night_heuristics), bytes(encoded)


def _next_exhausted_pipeline_epoch_count(current_count, *, productive):
    """Reset exhaustion evidence on progress; otherwise add one full epoch."""
    return 0 if productive else int(current_count) + 1


def _pipeline_epoch_transition(current_count, *, productive, epoch_kind):
    """Choose a soft restart, deep restart, or stop from retained progress.

    Ordinary seed epochs preserve useful portfolio learning. Two consecutive
    zero-gain epochs justify a deeper reset of seed-local strategy evidence.
    Two independently seeded deep epochs must also fail before the search is
    declared productively exhausted. This prevents two soft stalls from
    causing the first deep restart to be the final attempt.
    """
    exhausted_count = _next_exhausted_pipeline_epoch_count(
        current_count, productive=productive,
    )
    if productive:
        return exhausted_count, 'soft_restart'
    if epoch_kind in ('deep', 'structural_deep'):
        return exhausted_count, (
            'stop'
            if exhausted_count >= ZERO_GAIN_PIPELINE_EPOCHS_BEFORE_STOP
            else 'deep_restart'
        )
    if exhausted_count >= ZERO_GAIN_PIPELINE_EPOCHS_BEFORE_DEEP_RESTART:
        return exhausted_count, 'deep_restart'
    return exhausted_count, 'soft_restart'


def _pipeline_epoch_is_productive(
    *, primary_improvements, proportionality_improvements, distribution_focus,
):
    """Count score-neutral distribution gains only in distribution-focus mode."""
    return bool(
        int(primary_improvements) > 0
        or (
            distribution_focus
            and int(proportionality_improvements) > 0
        )
    )


def _repairable_official_penalty(scoring):
    """Return configured rule penalties that the search can still rearrange."""
    breakdown = scoring.get('breakdown') or {}
    return sum(
        (
            Decimal(str(breakdown.get(component, 0) or 0))
            for component in REPAIRABLE_SCORE_COMPONENTS
        ),
        Decimal('0'),
    )


def _structural_deep_restart_decision(
    *, search_budget, best_scoring, deep_restart_count,
    primary_improvements, proportionality_improvements,
    distribution_focus, now,
):
    """Explain whether one final, materially different restart is warranted."""
    total_seconds = max(float(search_budget.total_seconds), 0.0)
    elapsed_seconds = max(float(now - search_budget.started_at), 0.0)
    remaining_seconds = max(total_seconds - elapsed_seconds, 0.0)
    required_remaining_seconds = max(
        float(STRUCTURAL_DEEP_RESTART_MIN_REMAINING_SECONDS),
        total_seconds * STRUCTURAL_DEEP_RESTART_MIN_REMAINING_RATIO,
    )
    best_score = Decimal(str(best_scoring.get('score', 0) or 0))
    score_floor = Decimal(str(search_budget.score_floor or 0))
    score_gap = max(best_score - score_floor, Decimal('0'))
    repairable_penalty = _repairable_official_penalty(best_scoring)
    actionable_penalty = min(score_gap, repairable_penalty)
    relevant_improvements = int(primary_improvements or 0)
    if distribution_focus:
        relevant_improvements += int(proportionality_improvements or 0)

    blockers = []
    if int(deep_restart_count) != MAX_DEEP_PIPELINE_EPOCH_RESTARTS - 1:
        blockers.append('requires_exactly_one_prior_deep_restart')
    if remaining_seconds < required_remaining_seconds:
        blockers.append('insufficient_remaining_runtime')
    if score_gap <= 0:
        blockers.append('reached_proven_score_floor')
    if actionable_penalty < STRUCTURAL_DEEP_RESTART_MIN_REPAIRABLE_PENALTY:
        blockers.append('insufficient_repairable_penalty')
    if relevant_improvements <= 0:
        blockers.append('no_prior_relevant_improvement')

    return {
        'allowed': not blockers,
        'blockers': blockers,
        'remaining_seconds': remaining_seconds,
        'required_remaining_seconds': required_remaining_seconds,
        'best_score': float(best_score),
        'proven_score_floor': float(score_floor),
        'score_gap': float(score_gap),
        'repairable_penalty': float(repairable_penalty),
        'actionable_penalty': float(actionable_penalty),
        'relevant_improvements': relevant_improvements,
        'deep_restart_count': int(deep_restart_count),
        'distribution_focus': bool(distribution_focus),
    }


def _reset_adaptive_repair_epoch_state(repair_stats, cycle):
    """Reset epoch-local ROI without forgetting repeatedly failed tactics.

    A new seed changes the schedule being explored, so every repair should get
    another chance. It does not make an expensive repair that repeatedly
    produced no candidates entirely unknown again. Retaining consecutive
    failure evidence lets the new epoch probe it briefly and then restore the
    appropriate backoff instead of relearning the same fact for a full slice.
    """
    for stats in repair_stats.values():
        stats['epoch_calls'] = 0
        stats['recent_runtime_seconds'] = 0.0
        stats['recent_score_improvement'] = 0.0
        stats['cooldown_until_cycle'] = cycle
        stats['deep_epoch_resets'] = int(stats.get('deep_epoch_resets', 0)) + 1


def _reset_adaptive_repair_structural_state(repair_stats, cycle):
    """Fully reopen the repair portfolio for the final structural restart."""
    for stats in repair_stats.values():
        stats['epoch_calls'] = 0
        stats['recent_runtime_seconds'] = 0.0
        stats['recent_score_improvement'] = 0.0
        stats['score_improvement_per_second'] = 0.0
        stats['consecutive_empty_calls'] = 0
        stats['consecutive_no_gain_calls'] = 0
        stats['cooldown_until_cycle'] = cycle
        stats['structural_epoch_resets'] = int(
            stats.get('structural_epoch_resets', 0)
        ) + 1


def _physician_display_name(physician):
    return physician.display_name or physician.user.get_full_name() or physician.user.username


def _decimal_or_none(value):
    if value in (None, ''):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _positive_decimal_or_default(value, default):
    parsed = _decimal_or_none(value)
    if parsed is None or parsed < 0:
        return Decimal(str(default))
    return parsed


def _positive_int_or_default(value, default):
    parsed = _decimal_or_none(value)
    if parsed is None or parsed <= 0:
        return default
    return max(int(parsed), 1)


def _shift_hours(instance):
    seconds = (instance.end_datetime - instance.start_datetime).total_seconds()
    return max(Decimal(str(seconds)) / Decimal('3600'), Decimal('0'))


def _overlaps(instance, assigned_intervals):
    return any(
        row[0] < instance.end_datetime and row[1] > instance.start_datetime
        for row in assigned_intervals
    )


def _minimum_rest_hours(contract):
    settings = contract.workload_settings if isinstance(contract.workload_settings, dict) else {}
    configured = _decimal_or_none(settings.get('min_time_off_hours'))
    if configured is None or configured < 0:
        configured = DEFAULT_MIN_REST_HOURS
    configured_penalty_weight = _decimal_or_none(
        settings.get('min_time_off_penalty_weight')
    )
    penalty_weight = (
        Decimal(REST_VIOLATION_PENALTY)
        if configured_penalty_weight is None
        else max(configured_penalty_weight, Decimal('0'))
    )
    rules = []
    for row in settings.get('end_time_rest_rules') or []:
        if not isinstance(row, dict):
            continue
        start_time = _clock_time_or_none(row.get('start_time'))
        end_time = _clock_time_or_none(row.get('end_time'))
        minimum_hours = _decimal_or_none(row.get('minimum_hours'))
        if (
            start_time is None
            or end_time is None
            or start_time == end_time
            or minimum_hours is None
            or minimum_hours < 0
        ):
            continue
        rules.append((start_time, end_time, minimum_hours))
    return _MinimumRestPolicy(configured, tuple(rules), penalty_weight)


def _clock_time_or_none(value):
    if isinstance(value, datetime_time):
        return value.replace(tzinfo=None)
    if value in (None, ''):
        return None
    try:
        return datetime_time.fromisoformat(str(value)).replace(tzinfo=None)
    except (TypeError, ValueError):
        return None


class _MinimumRestPolicy:
    """Soft base rest plus end-time windows that may require longer recovery."""

    __slots__ = ('base_hours', 'end_time_rules', 'penalty_weight')

    def __init__(self, base_hours, end_time_rules, penalty_weight):
        self.base_hours = Decimal(str(base_hours))
        self.end_time_rules = tuple(end_time_rules)
        self.penalty_weight = Decimal(str(penalty_weight))

    def __float__(self):
        return float(self.base_hours)

    @property
    def maximum_hours(self):
        return max(
            (self.base_hours, *(row[2] for row in self.end_time_rules)),
        )


def _clock_time_in_window(value, start, end):
    """Use inclusive endpoints; crossing-midnight windows are first-class."""
    if start <= end:
        return start <= value <= end
    return value >= start or value <= end


def _instance_local_end_time(instance):
    timezone_name = getattr(getattr(instance, 'facility', None), 'timezone', None) or 'UTC'
    try:
        local_timezone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        local_timezone = ZoneInfo('UTC')
    end_datetime = instance.end_datetime
    if timezone.is_aware(end_datetime):
        end_datetime = end_datetime.astimezone(local_timezone)
    return end_datetime.time().replace(tzinfo=None)


def _required_rest_hours_after(minimum_rest, instance=None, *, end_time=None):
    if minimum_rest is None:
        minimum_rest = DEFAULT_MIN_REST_HOURS
    if not isinstance(minimum_rest, _MinimumRestPolicy):
        return Decimal(str(minimum_rest))
    local_end_time = end_time
    if local_end_time is None and instance is not None:
        local_end_time = _instance_local_end_time(instance)
    local_end_time = _clock_time_or_none(local_end_time)
    required = minimum_rest.base_hours
    if local_end_time is None:
        return required
    for start, end, minimum_hours in minimum_rest.end_time_rules:
        if _clock_time_in_window(local_end_time, start, end):
            required = max(required, minimum_hours)
    return required


def _maximum_rest_hours(minimum_rest):
    if isinstance(minimum_rest, _MinimumRestPolicy):
        return minimum_rest.maximum_hours
    return Decimal(str(minimum_rest))


def _rest_penalty_weight(minimum_rest):
    if isinstance(minimum_rest, _MinimumRestPolicy):
        return minimum_rest.penalty_weight
    return Decimal(REST_VIOLATION_PENALTY)


def _rest_shortfall_hours(required_hours, actual_gap):
    """Return missing recovery in half-hour units, rounded away from zero."""
    actual_hours = max(
        Decimal(str(actual_gap.total_seconds())) / Decimal('3600'),
        Decimal('0'),
    )
    shortfall = max(Decimal(str(required_hours)) - actual_hours, Decimal('0'))
    if shortfall <= 0:
        return Decimal('0')
    return (
        (shortfall * Decimal('2')).to_integral_value(rounding=ROUND_CEILING)
        / Decimal('2')
    )


def _rest_violation_penalty(minimum_rest, required_hours, actual_gap):
    shortfall = _rest_shortfall_hours(required_hours, actual_gap)
    return shortfall, shortfall * _rest_penalty_weight(minimum_rest)


def _rest_violation(instance, assigned_intervals, minimum_rest_hours):
    candidate_rest = timedelta(
        hours=float(_required_rest_hours_after(minimum_rest_hours, instance)),
    )
    for row in assigned_intervals:
        start, end = row[:2]
        existing_hours = (
            row[2]
            if len(row) > 2
            else _required_rest_hours_after(
                minimum_rest_hours,
                end_time=end.timetz() if timezone.is_aware(end) else end.time(),
            )
        )
        existing_rest = timedelta(hours=float(existing_hours))
        if end <= instance.start_datetime:
            if instance.start_datetime - end < existing_rest:
                return True
            continue
        if instance.end_datetime <= start:
            if start - instance.end_datetime < candidate_rest:
                return True
    return False


class _AssignmentIntervalIndex:
    """Exact hard-overlap queries, including overlapping fixed assignments."""

    def __init__(self, minimum_rest_hours=None):
        self.starts = []
        self.ends = []
        self.required_rest_hours = []
        self.prefix_max_ends = []
        self.has_invalid_interval = False
        self.minimum_rest_hours = minimum_rest_hours

    def append(self, interval):
        start, end = interval[:2]
        required_rest_hours = (
            interval[2]
            if len(interval) > 2
            else _required_rest_hours_after(
                self.minimum_rest_hours,
                end_time=end.timetz() if timezone.is_aware(end) else end.time(),
            )
        )
        self.has_invalid_interval |= end <= start
        position = bisect_right(self.starts, start)
        self.starts.insert(position, start)
        self.ends.insert(position, end)
        self.required_rest_hours.insert(position, required_rest_hours)
        self.prefix_max_ends.insert(position, end)
        for index in range(position, len(self.ends)):
            self.prefix_max_ends[index] = (
                max(self.prefix_max_ends[index - 1], self.ends[index])
                if index else self.ends[index]
            )

    def conflicts(self, instance, minimum_rest_hours):
        del minimum_rest_hours
        if self.has_invalid_interval or instance.end_datetime <= instance.start_datetime:
            return _overlaps(instance, list(zip(self.starts, self.ends)))
        position = bisect_left(self.starts, instance.end_datetime)
        return bool(
            position and self.prefix_max_ends[position - 1] > instance.start_datetime
        )


def _contract_target(contract, default_hours_target, default_shift_target):
    settings = contract.workload_settings if isinstance(contract.workload_settings, dict) else {}
    rules = []
    for rule in settings.get('period_rules') or []:
        if not isinstance(rule, dict):
            continue
        min_value = _decimal_or_none(rule.get('min_value'))
        max_value = _decimal_or_none(rule.get('max_value'))
        values = [value for value in [min_value, max_value] if value is not None]
        if not values:
            continue
        units = 'SHIFTS' if rule.get('units') == 'SHIFTS' else 'HOURS'
        rules.append(
            {
                'period_type': rule.get('period_type') or 'SCHEDULE_BLOCK',
                'units': units,
                'min_value': min_value,
                'max_value': max_value,
                'min_penalty_weight': _positive_decimal_or_default(
                    rule.get('min_penalty_weight'),
                    Decimal('0'),
                ),
                'max_penalty_weight': _positive_decimal_or_default(
                    rule.get('max_penalty_weight'),
                    Decimal('0'),
                ),
            }
        )

    if rules:
        primary = rules[0]
        values = [
            value
            for value in [primary['min_value'], primary['max_value']]
            if value is not None
        ]
        target = sum(values) / Decimal(len(values))
        return {
            'units': primary['units'],
            'target': target,
            'rules': rules,
            'contract_id': contract.id,
            'contract_name': contract.name,
        }
    return {
        'units': 'HOURS',
        'target': default_hours_target or default_shift_target,
        'rules': [],
        'contract_id': contract.id,
        'contract_name': contract.name,
    }


def _with_workload_hour_override(target, override):
    """Replace hour rules with one build-only Schedule Block range."""
    if not isinstance(override, dict):
        return target
    minimum = _decimal_or_none(override.get('minimum_hours'))
    maximum = _decimal_or_none(override.get('maximum_hours'))
    if minimum is None and maximum is None:
        return target
    hour_rules = [rule for rule in target.get('rules') or [] if rule['units'] == 'HOURS']
    template = hour_rules[0] if hour_rules else {}
    rule = {
        'period_type': 'SCHEDULE_BLOCK',
        'units': 'HOURS',
        'min_value': minimum,
        'max_value': maximum,
        'min_penalty_weight': template.get('min_penalty_weight', Decimal('0')),
        'max_penalty_weight': template.get('max_penalty_weight', Decimal('0')),
    }
    rules = [rule for rule in target.get('rules') or [] if rule['units'] != 'HOURS'] + [rule]
    values = [value for value in (minimum, maximum) if value is not None]
    return {
        **target,
        'units': 'HOURS',
        'target': sum(values) / Decimal(len(values)),
        'rules': rules,
        'workload_hour_adjustment': {
            'minimum_hours': minimum,
            'maximum_hours': maximum,
            'original_hour_rules': hour_rules,
        },
    }


def _with_block_workload_overrides(target, plan):
    rules = list(target.get('rules') or [])
    applied = {}
    applied_rules = {}
    for units in ('HOURS', 'SHIFTS'):
        override = block_workload_override(plan or {}, units)
        if override is None:
            continue
        matching = [rule for rule in rules if rule.get('units') == units]
        template = next(
            (rule for rule in matching if rule.get('period_type') == 'SCHEDULE_BLOCK'),
            matching[0] if matching else {},
        )
        # Block Hours is a block-scoped override. It must replace only the
        # SCHEDULE_BLOCK rule for these units; MONTH and WEEK contract rules
        # remain independently authoritative.
        rules = [
            rule for rule in rules
            if not (
                rule.get('units') == units
                and rule.get('period_type') == 'SCHEDULE_BLOCK'
            )
        ]
        applied_rule = {
            'period_type': 'SCHEDULE_BLOCK',
            'units': units,
            'min_value': override['minimum'],
            'max_value': override['maximum'],
            'min_penalty_weight': template.get('min_penalty_weight', Decimal('0')),
            'max_penalty_weight': template.get('max_penalty_weight', Decimal('0')),
            'spread_violations': bool(template.get('spread_violations')),
        }
        rules.append(applied_rule)
        applied[units.lower()] = override
        applied_rules[units] = applied_rule
    if not applied:
        return target
    primary = (
        applied_rules.get('HOURS')
        or applied_rules.get('SHIFTS')
        or rules[0]
    )
    values = [value for value in (primary.get('min_value'), primary.get('max_value')) if value is not None]
    block_target_hours = _decimal_or_none((plan or {}).get('target_hours'))
    return {
        **target,
        'units': primary.get('units', target.get('units', 'HOURS')),
        'target': sum(values) / Decimal(len(values)) if values else target.get('target', Decimal('0')),
        'block_target_hours': block_target_hours,
        'rules': rules,
        'block_user_workload_adjustment': applied,
    }


def _version_contract_target(version, physician_id, contract, default_hours_target, default_shift_target):
    target = _contract_target(contract, default_hours_target, default_shift_target)
    overrides = version.workload_hour_overrides if isinstance(version.workload_hour_overrides, dict) else {}
    plan = (version.schedule_block.user_planning_settings or {}).get(str(physician_id), {})
    # Block Hours is authoritative whenever it contains an hour range. Older
    # Schedule Version overrides remain readable for historical versions but
    # must not compete with current block planning.
    if block_workload_override(plan, 'HOURS') is None:
        target = _with_workload_hour_override(target, overrides.get(str(physician_id)))
    return _with_block_workload_overrides(target, plan)


class _EligibilityMap(dict):
    def __init__(self, *args, unavailable_dates_by_physician=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.unavailable_dates_by_physician = unavailable_dates_by_physician or {}


def _eligibility_map(contract_assignments):
    return _EligibilityMap(
        {
            assignment.physician_id: {
                facility.id for facility in assignment.contract.facilities.all()
            }
            for assignment in contract_assignments
        },
        unavailable_dates_by_physician={
            assignment.physician_id: set(
                getattr(assignment.contract, 'block_unavailable_dates', set())
            )
            for assignment in contract_assignments
        },
    )


def _is_instance_eligible(instance, physician_id, eligible_facilities_by_physician):
    if instance.facility_id not in eligible_facilities_by_physician.get(physician_id, set()):
        return False
    unavailable = getattr(
        eligible_facilities_by_physician, 'unavailable_dates_by_physician', {},
    ).get(physician_id, set())
    if not unavailable:
        return True
    return instance.date.isoformat() not in unavailable


def _hour_rule_block_bounds(instances, rules):
    minimum = Decimal('0')
    maximum = Decimal('0')
    has_hour_rule = False
    maximum_unbounded = False
    for rule in rules or []:
        if rule.get('units') != 'HOURS':
            continue
        for window_start, window_end in _period_windows(instances, rule['period_type']):
            effective = _effective_workload_rule(rule, window_start, window_end)
            has_hour_rule = True
            minimum += effective['min_value'] or Decimal('0')
            if effective['max_value'] is None:
                maximum_unbounded = True
            else:
                maximum += effective['max_value']
    if not has_hour_rule:
        return None, None
    return minimum, None if maximum_unbounded else maximum


def _workload_adjustment_context(instances, target):
    adjustment = (target or {}).get('workload_hour_adjustment')
    if not adjustment:
        return None
    original_rules = adjustment.get('original_hour_rules') or []
    reference_rules = [
        rule for rule in original_rules
        if rule.get('period_type') == 'SCHEDULE_BLOCK'
    ] or original_rules
    original_minimum, original_maximum = _hour_rule_block_bounds(
        instances, reference_rules,
    )
    effective_minimum, effective_maximum = _hour_rule_block_bounds(
        instances, (target or {}).get('rules') or [],
    )
    if (
        original_minimum == effective_minimum
        and original_maximum == effective_maximum
    ):
        return None
    return {
        'contract_rules': [
            {
                'period_type': rule['period_type'],
                'units': rule['units'],
                'minimum': (
                    float(rule['min_value'])
                    if rule['min_value'] is not None else None
                ),
                'maximum': (
                    float(rule['max_value'])
                    if rule['max_value'] is not None else None
                ),
            }
            for rule in original_rules
        ],
        'original_block_minimum_hours': (
            float(original_minimum) if original_minimum is not None else None
        ),
        'original_block_maximum_hours': (
            float(original_maximum) if original_maximum is not None else None
        ),
        'effective_block_minimum_hours': (
            float(effective_minimum) if effective_minimum is not None else None
        ),
        'effective_block_maximum_hours': (
            float(effective_maximum) if effective_maximum is not None else None
        ),
        'minimum_adjustment_hours': (
            float(effective_minimum - original_minimum)
            if effective_minimum is not None and original_minimum is not None
            else None
        ),
        'maximum_adjustment_hours': (
            float(effective_maximum - original_maximum)
            if effective_maximum is not None and original_maximum is not None
            else None
        ),
    }


def _request_weight(contract, weight):
    settings = contract.request_settings if isinstance(contract.request_settings, dict) else {}
    configured = _decimal_or_none(settings.get(f'weight_{weight.lower()}'))
    if configured is not None:
        return configured
    return Decimal('0')


def _requests_for_shift(requests_by_physician_date, physician_id, instance):
    """Return only requests that apply to this concrete dated shift instance.

    A Shift Off request may intentionally retain templates that do not run on
    its request date. Those templates are inert: only a template matching the
    current instance can influence construction, scoring, feasibility, or
    repair. Day-level requests continue to apply to every instance that day.
    """
    requests = requests_by_physician_date.get((physician_id, instance.date), [])
    matching = []
    for schedule_request in requests:
        if schedule_request.request_type in {
            ScheduleRequest.RequestType.DAY_OFF,
            ScheduleRequest.RequestType.DAY_ON,
        }:
            matching.append(schedule_request)
            continue
        template_ids = {
            template.id for template in schedule_request.shift_templates.all()
        }
        if instance.shift_template_id in template_ids:
            matching.append(schedule_request)
    return matching


def _request_score(schedule_requests, contract):
    """Return only outstanding penalty contributed by assigned shifts.

    Request-on fulfillment is intentionally zero here. Its preference during
    construction is handled separately, and an unmet request-on penalty is
    added once per request after all assignments have been inspected.
    """
    score = Decimal('0')
    request_violations = 0
    for schedule_request in schedule_requests:
        weight = _request_weight(contract, schedule_request.weight)
        if schedule_request.request_type in {
            ScheduleRequest.RequestType.DAY_OFF,
            ScheduleRequest.RequestType.SHIFT_OFF,
        }:
            score += weight
            request_violations += 1
    return score, request_violations, 0


def _request_candidate_rank(schedule_requests, contract):
    """Preserve request-on preference without subtracting from final score."""
    score, _violations, _rewards = _request_score(schedule_requests, contract)
    for schedule_request in schedule_requests:
        if (
            schedule_request.weight == ScheduleRequest.Weight.FIXED
            and schedule_request.request_type in {
                ScheduleRequest.RequestType.DAY_OFF,
                ScheduleRequest.RequestType.SHIFT_OFF,
            }
        ):
            # FIXED is an optimizer obligation even when the contract has no
            # configured numeric request penalty. Keep it out of the scalar
            # score, but always rank a non-conflicting candidate ahead of it.
            score += Decimal('1E+18')
        if schedule_request.request_type in {
            ScheduleRequest.RequestType.DAY_ON,
            ScheduleRequest.RequestType.SHIFT_ON,
        }:
            score -= _request_weight(contract, schedule_request.weight) / Decimal('2')
    return score


def _request_violation_row(schedule_request, physician, score, instance=None, violation_type=None):
    template_names = [
        template.generated_name()
        for template in schedule_request.shift_templates.all()
    ]
    row_type = violation_type
    if row_type is None:
        if schedule_request.request_type in {
            ScheduleRequest.RequestType.DAY_OFF,
            ScheduleRequest.RequestType.SHIFT_OFF,
        }:
            row_type = f'REQUEST_{schedule_request.request_type}_VIOLATION'
        else:
            row_type = f'REQUEST_{schedule_request.request_type}_REWARD'
    dates = [schedule_request.date.isoformat()]
    shift_instance_ids = [instance.id] if instance is not None else []
    return {
        'physician_id': schedule_request.physician_id,
        'physician': _physician_display_name(physician) if physician is not None else str(schedule_request.physician_id),
        'violation_type': row_type,
        'dates_involved': dates,
        'shift_instance_ids': shift_instance_ids,
        'facility': instance.facility.short_name or instance.facility.name if instance is not None else None,
        'shift_template': instance.shift_template.generated_name() if instance is not None else ', '.join(template_names),
        'request_id': schedule_request.id,
        'request_type': schedule_request.request_type,
        'request_scope': schedule_request.request_scope,
        'request_weight': schedule_request.weight,
        'configured_limit': schedule_request.request_type,
        'actual_value': 'assigned' if instance is not None else 'not assigned',
        'penalty_weight': float(abs(score)),
        'penalty': float(score),
        'explanation': (
            'Assigned shift conflicts with this request.'
            if score >= 0
            else 'Assigned shift satisfied this request and reduced request score.'
        ),
    }


def _request_scoring_rows(
    instances,
    physicians,
    state,
    contract_by_physician,
    requests_by_physician_date,
):
    instances_by_id = {instance.id: instance for instance in instances}
    physicians_by_id = {physician.id: physician for physician in physicians}
    rows = []
    for instance in instances:
        for physician_id in state[instance.id]:
            contract = contract_by_physician.get(physician_id)
            if contract is None:
                continue
            physician = physicians_by_id.get(physician_id)
            for schedule_request in _requests_for_shift(
                requests_by_physician_date,
                physician_id,
                instance,
            ):
                weight = _request_weight(contract, schedule_request.weight)
                if schedule_request.request_type in {
                    ScheduleRequest.RequestType.DAY_OFF,
                    ScheduleRequest.RequestType.SHIFT_OFF,
                }:
                    rows.append(
                        _request_violation_row(
                            schedule_request,
                            physician,
                            weight,
                            instance=instance,
                        )
                    )

    for (physician_id, request_date), schedule_requests in requests_by_physician_date.items():
        physician_instance_ids = [
            instance_id
            for instance_id, physician_ids in state.items()
            if physician_id in physician_ids
        ]
        physician_instances = [
            instances_by_id[instance_id]
            for instance_id in physician_instance_ids
            if instance_id in instances_by_id
        ]
        contract = contract_by_physician.get(physician_id)
        if contract is None:
            continue
        physician = physicians_by_id.get(physician_id)
        for schedule_request in schedule_requests:
            if schedule_request.request_type == ScheduleRequest.RequestType.DAY_ON:
                if not any(instance.date == request_date for instance in physician_instances):
                    rows.append(
                        _request_violation_row(
                            schedule_request,
                            physician,
                            _request_weight(contract, schedule_request.weight),
                            violation_type='REQUEST_DAY_ON_UNMET',
                        )
                    )
            elif schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_ON:
                template_ids = {template.id for template in schedule_request.shift_templates.all()}
                if not any(
                    instance.date == request_date
                    and instance.shift_template_id in template_ids
                    for instance in physician_instances
                ):
                    rows.append(
                        _request_violation_row(
                            schedule_request,
                            physician,
                            _request_weight(contract, schedule_request.weight),
                            violation_type='REQUEST_SHIFT_ON_UNMET',
                        )
                    )
    return rows


def _request_priority_summary(instances, state, requests_by_physician_date):
    """Count submitted and denied requests once per Low/Medium/High request."""
    outcomes = {
        weight: {'made': 0, 'granted': 0, 'denied': 0}
        for weight in (
            ScheduleRequest.Weight.HIGH,
            ScheduleRequest.Weight.MEDIUM,
            ScheduleRequest.Weight.LOW,
        )
    }
    assigned_templates_by_physician_date = defaultdict(set)
    for instance in instances:
        for physician_id in state.get(instance.id, ()):
            assigned_templates_by_physician_date[
                (physician_id, instance.date)
            ].add(instance.shift_template_id)

    for schedule_requests in requests_by_physician_date.values():
        for schedule_request in schedule_requests:
            if schedule_request.weight not in outcomes:
                continue
            outcome = outcomes[schedule_request.weight]
            outcome['made'] += 1
            assigned_template_ids = assigned_templates_by_physician_date.get(
                (schedule_request.physician_id, schedule_request.date),
                set(),
            )
            requested_template_ids = {
                template.id for template in schedule_request.shift_templates.all()
            }
            if schedule_request.request_type == ScheduleRequest.RequestType.DAY_OFF:
                denied = bool(assigned_template_ids)
            elif schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_OFF:
                denied = bool(assigned_template_ids & requested_template_ids)
            elif schedule_request.request_type == ScheduleRequest.RequestType.DAY_ON:
                denied = not bool(assigned_template_ids)
            else:
                denied = not bool(assigned_template_ids & requested_template_ids)
            outcome['denied' if denied else 'granted'] += 1
    return outcomes


def _workload_candidate_score(target, next_hours, next_shifts):
    target_value = target['target'] or Decimal('0')
    if target['units'] == 'SHIFTS':
        workload_value = Decimal(next_shifts)
        projected_total_score = Decimal(next_shifts) * Decimal('50')
    else:
        workload_value = next_hours
        projected_total_score = next_hours * Decimal('20')

    distance = workload_value - target_value
    over_target = max(distance, Decimal('0'))
    underutilized_bonus = (
        -ZERO_SHIFT_UNDERUTILIZATION_PENALTY
        if next_shifts == 1
        else Decimal('0')
    )
    return projected_total_score + (distance * distance * Decimal('5')) + (
        over_target * over_target * Decimal('25')
    ) + underutilized_bonus


def _underutilization_score(physicians, physician_shifts, eligible_facilities_by_physician):
    score = Decimal('0')
    for physician in physicians:
        if physician_shifts[physician.id] == 0 and eligible_facilities_by_physician.get(physician.id):
            score += ZERO_SHIFT_UNDERUTILIZATION_PENALTY
    return score


def _workload_value(target, physician_hours, physician_shifts, physician_id):
    return (
        Decimal(physician_shifts[physician_id])
        if target['units'] == 'SHIFTS'
        else physician_hours[physician_id]
    )


def _workload_schedule_score(target, assigned_hours, assigned_shifts):
    score = Decimal('0')
    for rule in target.get('rules') or []:
        workload_value = (
            Decimal(assigned_shifts)
            if rule['units'] == 'SHIFTS'
            else assigned_hours
        )
        if rule['min_value'] is not None and workload_value < rule['min_value']:
            score += (rule['min_value'] - workload_value) * rule['min_penalty_weight']
        if rule['max_value'] is not None and workload_value > rule['max_value']:
            score += (workload_value - rule['max_value']) * rule['max_penalty_weight']
    return score


def _workload_score_for_instances(all_instances, assigned_instances, target):
    score = Decimal('0')
    for rule in target.get('rules') or []:
        for window_start, window_end in _period_windows(all_instances, rule['period_type']):
            effective_rule = _effective_workload_rule(rule, window_start, window_end)
            window_instances = [
                instance
                for instance in assigned_instances
                if window_start <= instance.date <= window_end
            ]
            assigned_value = (
                Decimal(len(window_instances))
                if effective_rule['units'] == 'SHIFTS'
                else sum((_shift_hours(instance) for instance in window_instances), Decimal('0'))
            )
            if effective_rule['min_value'] is not None and assigned_value < effective_rule['min_value']:
                score += (
                    effective_rule['min_value'] - assigned_value
                ) * effective_rule['min_penalty_weight']
            if effective_rule['max_value'] is not None and assigned_value > effective_rule['max_value']:
                score += (
                    assigned_value - effective_rule['max_value']
                ) * effective_rule['max_penalty_weight']
    return score


def _workload_rule_delta_for_candidate(instances, state, instances_by_id, physician_id, instance, target):
    if not target.get('rules'):
        return Decimal('0')
    assigned_instances = [
        instances_by_id[assigned_instance_id]
        for assigned_instance_id, physician_ids in state.items()
        if physician_id in physician_ids
        and assigned_instance_id in instances_by_id
    ]
    before = _workload_score_for_instances(instances, assigned_instances, target)
    after = _workload_score_for_instances(instances, [*assigned_instances, instance], target)
    return after - before


def _workload_rule_delta_from_totals(range_rows, totals, instance_date, shift_hours):
    """Calculate an initial-fill workload delta from maintained window totals."""
    delta = Decimal('0')
    for row in range_rows:
        if not (row['window_start'] <= instance_date <= row['window_end']):
            continue
        key = (row['window_start'], row['window_end'], row['units'])
        before = totals.get(key, Decimal('0'))
        increment = Decimal('1') if row['units'] == 'SHIFTS' else shift_hours
        after = before + increment

        def penalty(value):
            score = Decimal('0')
            if row['min_value'] is not None and value < row['min_value']:
                score += (row['min_value'] - value) * row['min_penalty_weight']
            if row['max_value'] is not None and value > row['max_value']:
                score += (value - row['max_value']) * row['max_penalty_weight']
            return score

        delta += penalty(after) - penalty(before)
    return delta


def _night_volume_delta_from_totals(range_rows, totals, instance_date):
    """Calculate a night-volume delta from maintained period counts."""
    delta = Decimal('0')
    for row in range_rows:
        if not (row['window_start'] <= instance_date <= row['window_end']):
            continue
        key = (row['window_start'], row['window_end'])
        before = totals.get(key, Decimal('0'))
        after = before + Decimal('1')

        def penalty(value):
            score = Decimal('0')
            if row['min_shifts'] is not None and value < row['min_shifts']:
                score += (row['min_shifts'] - value) * row['min_penalty_weight']
            if row['max_shifts'] is not None and value > row['max_shifts']:
                score += (value - row['max_shifts']) * row['max_penalty_weight']
            return score

        delta += penalty(after) - penalty(before)
    return delta


def _night_volume_pressure_from_totals(range_rows, totals, instance_date):
    """Rank night candidates by proportional use of their configured capacity."""
    applicable = [
        row for row in range_rows
        if row['window_start'] <= instance_date <= row['window_end']
    ]
    if not applicable:
        return Decimal('0')
    pressures = []
    for row in applicable:
        key = (row['window_start'], row['window_end'])
        count = totals.get(key, Decimal('0'))
        if row['max_shifts'] is not None and row['max_shifts'] > 0:
            pressures.append(count / row['max_shifts'])
        else:
            pressures.append(count)
    return max(pressures, default=Decimal('0'))


def _initial_fill_workload_guard(range_rows, totals, shift_hours):
    """Return an ordinal rank and debug details for one initial-fill candidate."""
    applicable = [
        row for row in range_rows
        if row['window_start'] <= totals['date'] <= row['window_end']
    ]
    if not applicable:
        return 1, None

    evaluations = []
    for row in applicable:
        key = (row['window_start'], row['window_end'], row['units'])
        before = totals['values'].get(key, Decimal('0'))
        after = before + (Decimal('1') if row['units'] == 'SHIFTS' else shift_hours)
        evaluations.append((row, before, after))

    above = [item for item in evaluations if item[0]['max_value'] is not None and item[2] > item[0]['max_value']]
    below = [item for item in evaluations if item[0]['min_value'] is not None and item[1] < item[0]['min_value']]
    selected = (above or below or evaluations)[0]
    row, before, after = selected
    penalty = 2 if above else (0 if below else 1)
    return penalty, {
        'before': float(before),
        'after': float(after),
        'effective_range': {
            'period_type': row['period_type'],
            'period_start': row['window_start'].isoformat(),
            'period_end': row['window_end'].isoformat(),
            'units': row['units'],
            'min_value': float(row['min_value']) if row['min_value'] is not None else None,
            'max_value': float(row['max_value']) if row['max_value'] is not None else None,
        },
        'ranking_penalty': penalty,
    }


def _initial_fill_workload_scarcity(range_rows, totals, remaining_opportunities, instance_date):
    """Rank unmet period minima by the fraction of eligible capacity still needed.

    Opportunities are an optimistic upper bound: they respect the configured
    period and facility eligibility, but not future rest conflicts.  The value
    is bounded so an impossible minimum cannot monopolize every open shift.
    """
    urgency = Decimal('0')
    for index, row in enumerate(range_rows):
        minimum = row['min_value']
        if minimum is None or not (row['window_start'] <= instance_date <= row['window_end']):
            continue
        key = (row['window_start'], row['window_end'], row['units'])
        deficit = max(minimum - totals.get(key, Decimal('0')), Decimal('0'))
        opportunity = remaining_opportunities.get(index, Decimal('0'))
        if deficit > 0 and opportunity > 0:
            urgency = max(urgency, min(deficit / opportunity, Decimal('1')))
    return urgency


def _workload_rule_delta_for_reassignment(instances, state, instances_by_id, from_physician_id, to_physician_id, instance_id, targets):
    trial_state = _copy_state(state)
    _replace_in_state(trial_state, instance_id, from_physician_id, to_physician_id)
    score_before = Decimal('0')
    score_after = Decimal('0')
    for physician_id in {from_physician_id, to_physician_id}:
        target = targets.get(physician_id, {})
        if not target.get('rules'):
            continue
        before_instances = [
            instances_by_id[assigned_instance_id]
            for assigned_instance_id, physician_ids in state.items()
            if physician_id in physician_ids
            and assigned_instance_id in instances_by_id
        ]
        after_instances = [
            instances_by_id[assigned_instance_id]
            for assigned_instance_id, physician_ids in trial_state.items()
            if physician_id in physician_ids
            and assigned_instance_id in instances_by_id
        ]
        score_before += _workload_score_for_instances(instances, before_instances, target)
        score_after += _workload_score_for_instances(instances, after_instances, target)
    return score_after - score_before


def _workload_score_rows(physicians, instances, state, physician_hours, physician_shifts, physician_night_shifts, targets):
    rows = []
    assigned_by_physician = defaultdict(list)
    for instance in instances:
        for physician_id in state[instance.id]:
            assigned_by_physician[physician_id].append(instance)

    for physician in physicians:
        target = targets.get(physician.id)
        target_units = target['units'] if target else 'HOURS'
        target_value = target['target'] if target else Decimal('0')
        assigned_hours = physician_hours[physician.id]
        assigned_shifts = physician_shifts[physician.id]
        rule_rows = []
        score = Decimal('0')
        rules = (target or {}).get('rules') or []
        for rule in rules:
            for window_start, window_end in _period_windows(instances, rule['period_type']):
                effective_rule = _effective_workload_rule(rule, window_start, window_end)
                window_instances = [
                    instance
                    for instance in assigned_by_physician[physician.id]
                    if window_start <= instance.date <= window_end
                ]
                assigned_value = (
                    Decimal(len(window_instances))
                    if effective_rule['units'] == 'SHIFTS'
                    else sum((_shift_hours(instance) for instance in window_instances), Decimal('0'))
                )
                deviation = Decimal('0')
                penalty_weight = Decimal('0')
                direction = 'inside_range'
                contribution = Decimal('0')
                if effective_rule['min_value'] is not None and assigned_value < effective_rule['min_value']:
                    deviation = effective_rule['min_value'] - assigned_value
                    penalty_weight = effective_rule['min_penalty_weight']
                    contribution = deviation * penalty_weight
                    direction = 'below_minimum'
                elif effective_rule['max_value'] is not None and assigned_value > effective_rule['max_value']:
                    deviation = assigned_value - effective_rule['max_value']
                    penalty_weight = effective_rule['max_penalty_weight']
                    contribution = deviation * penalty_weight
                    direction = 'above_maximum'
                score += contribution
                rule_rows.append(
                    {
                        'period_type': rule['period_type'],
                        'period_start': window_start.isoformat(),
                        'period_end': window_end.isoformat(),
                        'units': effective_rule['units'],
                        'assigned_value': float(assigned_value),
                        'raw_min_value': float(effective_rule['raw_min_value']) if effective_rule['raw_min_value'] is not None else None,
                        'raw_max_value': float(effective_rule['raw_max_value']) if effective_rule['raw_max_value'] is not None else None,
                        'min_value': float(effective_rule['min_value']) if effective_rule['min_value'] is not None else None,
                        'max_value': float(effective_rule['max_value']) if effective_rule['max_value'] is not None else None,
                        'effective_min_value': float(effective_rule['min_value']) if effective_rule['min_value'] is not None else None,
                        'effective_max_value': float(effective_rule['max_value']) if effective_rule['max_value'] is not None else None,
                        'proration': effective_rule['proration'],
                        'debug_warning': effective_rule['debug_warning'],
                        'deviation': float(deviation),
                        'deviation_direction': direction,
                        'penalty_weight': float(penalty_weight),
                        'score_contribution': float(contribution),
                        'score_contribution_exact': str(contribution),
                        'spread_violations': bool(rule.get('spread_violations')),
                    }
                )
        primary_rule = rule_rows[0] if rule_rows else None
        rows.append(
            {
                'physician_id': physician.id,
                'physician': _physician_display_name(physician),
                'fte': float(getattr(physician, 'fte', 1)),
                'contract_id': target.get('contract_id') if target else None,
                'contract_name': target.get('contract_name') if target else None,
                'assigned_shifts': assigned_shifts,
                'assigned_hours': float(assigned_hours),
                'night_shifts': physician_night_shifts[physician.id],
                'target_units': target_units,
                'target_shifts': None if rules else (float(target_value) if target_units == 'SHIFTS' else None),
                'target_hours': None if rules else (float(target_value) if target_units == 'HOURS' else None),
                'expected_target': float(target_value) if target_value is not None else None,
                'period_type': primary_rule['period_type'] if primary_rule else None,
                'raw_allowed_min': primary_rule['raw_min_value'] if primary_rule else None,
                'raw_allowed_max': primary_rule['raw_max_value'] if primary_rule else None,
                'allowed_min': primary_rule['min_value'] if primary_rule else None,
                'allowed_max': primary_rule['max_value'] if primary_rule else None,
                'allowed_units': primary_rule['units'] if primary_rule else target_units,
                'deviation': float(sum((Decimal(str(row['deviation'])) for row in rule_rows), Decimal('0'))),
                'deviation_direction': (
                    next((row['deviation_direction'] for row in rule_rows if row['deviation_direction'] != 'inside_range'), 'inside_range')
                ),
                'penalty_weight': (
                    next((row['penalty_weight'] for row in rule_rows if row['deviation_direction'] != 'inside_range'), 0)
                ),
                'shift_deviation': None if rules else (
                    float(Decimal(assigned_shifts) - target_value)
                    if target_units == 'SHIFTS'
                    else None
                ),
                'hour_deviation': None if rules else (
                    float(assigned_hours - target_value)
                    if target_units == 'HOURS'
                    else None
                ),
                'score_contribution': float(score),
                'score_contribution_exact': str(score),
                'rule_rows': rule_rows,
                'workload_hour_adjustment': _workload_adjustment_context(
                    instances, target,
                ),
            }
        )
    return rows


def _workload_contract_adjustment_rows(workload_rows):
    groups = {}
    for row in workload_rows:
        adjustment = row.get('workload_hour_adjustment')
        if adjustment is None:
            continue
        key = (
            row.get('contract_id'), row.get('contract_name'), row.get('fte'),
            tuple(
                (
                    rule['period_type'], rule['units'],
                    rule['minimum'], rule['maximum'],
                )
                for rule in adjustment['contract_rules']
            ),
            adjustment['original_block_minimum_hours'],
            adjustment['original_block_maximum_hours'],
            adjustment['effective_block_minimum_hours'],
            adjustment['effective_block_maximum_hours'],
        )
        if key not in groups:
            groups[key] = {
                'contract_id': row.get('contract_id'),
                'contract': row.get('contract_name'),
                'fte': row.get('fte'),
                'user_count': 0,
                **adjustment,
            }
        groups[key]['user_count'] += 1
    return sorted(
        groups.values(),
        key=lambda row: ((row['contract'] or '').lower(), -(row['fte'] or 0)),
    )


def _workload_range_from_rule(rule):
    if not rule:
        return None
    return {
        'period_type': rule['period_type'], 'period_start': rule['period_start'],
        'period_end': rule['period_end'], 'units': rule['units'],
        'raw_min_value': rule['raw_min_value'], 'raw_max_value': rule['raw_max_value'],
        'min_value': rule['effective_min_value'], 'max_value': rule['effective_max_value'],
        'proration': rule['proration'], 'debug_warning': rule['debug_warning'],
    }


def _build_workload_summary(physicians, physician_hours, physician_shifts, physician_night_shifts, targets, workload_score_rows=None):
    summary = []
    workload_rows_by_physician = {
        row['physician_id']: row
        for row in (workload_score_rows or [])
    }
    for physician in physicians:
        target = targets.get(physician.id)
        target_value = target['target'] if target else None
        workload_row = workload_rows_by_physician.get(physician.id)
        primary_rule = (
            workload_row.get('rule_rows', [None])[0]
            if workload_row and workload_row.get('rule_rows')
            else None
        )
        summary.append(
            {
                'physician_id': physician.id,
                'physician_name': _physician_display_name(physician),
                'contract_id': target.get('contract_id') if target else None,
                'contract_name': target.get('contract_name') if target else None,
                'assigned_hours': float(physician_hours[physician.id]),
                'assigned_shifts': physician_shifts[physician.id],
                'night_shifts': physician_night_shifts[physician.id],
                'target_units': target['units'] if target else None,
                'target': float(target_value) if target_value is not None else None,
                'raw_workload_rule': primary_rule,
                'effective_workload_range': _workload_range_from_rule(primary_rule),
                'deviation': workload_row.get('deviation') if workload_row else 0.0,
                'deviation_direction': workload_row.get('deviation_direction') if workload_row else 'inside_range',
                'score_contribution': (
                    workload_row['score_contribution']
                    if workload_row is not None
                    else 0.0
                ),
            }
        )
    return summary


def _unfilled_slot_count(instances, assigned_instance_physicians):
    return sum(
        max(instance.required_staffing - len(assigned_instance_physicians[instance.id]), 0)
        for instance in instances
    )


def _invalid_state_assignment_capacity(instances, state, allowed_overstaff_physician_ids=None):
    allowed_overstaff_physician_ids = set(allowed_overstaff_physician_ids or ())
    issues = []
    for instance in instances:
        physician_ids = state[instance.id]
        duplicate_count = len(physician_ids) - len(set(physician_ids))
        excess_count = max(len(physician_ids) - instance.required_staffing, 0)
        disallowed_excess_count = max(
            len([
                physician_id for physician_id in physician_ids
                if physician_id not in allowed_overstaff_physician_ids
            ]) - instance.required_staffing,
            0,
        )
        if duplicate_count or disallowed_excess_count:
            issues.append({
                'shift_instance_id': instance.id,
                'duplicate_count': duplicate_count,
                'excess_count': excess_count,
                'disallowed_excess_count': disallowed_excess_count,
                'required_staffing': instance.required_staffing,
            })
    return issues


def _intervals_for_physician(
    state, instances_by_id, physician_id, exclude_instance_id=None,
    minimum_rest_hours=None,
):
    intervals = []
    for instance_id, physician_ids in state.items():
        if instance_id == exclude_instance_id:
            continue
        if physician_id not in physician_ids:
            continue
        instance = instances_by_id.get(instance_id)
        if instance is None:
            continue
        interval = (instance.start_datetime, instance.end_datetime)
        if minimum_rest_hours is not None:
            interval += (
                _required_rest_hours_after(minimum_rest_hours, instance),
            )
        intervals.append(interval)
    sample_instance = next(iter(instances_by_id.values()), None)
    if sample_instance is not None:
        for prior in getattr(
            sample_instance, '_published_boundary_context', {}
        ).get(physician_id, ()):
            interval = (prior.start_datetime, prior.end_datetime)
            if minimum_rest_hours is not None:
                interval += (
                    _required_rest_hours_after(minimum_rest_hours, prior),
                )
            intervals.append(interval)
    return intervals


def _can_assign_in_state(
    state,
    instances_by_id,
    instance,
    physician_id,
    eligible_facilities_by_physician,
    minimum_rest_by_physician,
    exclude_instance_id=None,
    assigned_intervals=None,
):
    if physician_id in state[instance.id] and exclude_instance_id != instance.id:
        return False
    if not _is_instance_eligible(instance, physician_id, eligible_facilities_by_physician):
        return False

    intervals = assigned_intervals
    if isinstance(intervals, _AssignmentIntervalIndex):
        return not intervals.conflicts(instance, minimum_rest_by_physician[physician_id])
    if intervals is None:
        intervals = _intervals_for_physician(
            state,
            instances_by_id,
            physician_id,
            exclude_instance_id=exclude_instance_id,
            minimum_rest_hours=minimum_rest_by_physician[physician_id],
        )
    if _overlaps(instance, intervals):
        return False
    return True


def _add_to_state(state, instance_id, physician_id):
    if physician_id in state[instance_id]:
        return False
    state[instance_id].append(physician_id)
    return True


def _replace_in_state(state, instance_id, old_physician_id, new_physician_id):
    if (
        old_physician_id != new_physician_id
        and new_physician_id in state[instance_id]
    ):
        return False
    state[instance_id] = [
        new_physician_id if physician_id == old_physician_id else physician_id
        for physician_id in state[instance_id]
    ]
    return True


def _current_violation_assignment_pairs(violation, state, manual_pairs):
    """Return movable assignments, ignoring immutable boundary-context shifts."""
    physician_id = violation['physician_id']
    return [
        (instance_id, physician_id)
        for instance_id in violation.get('shift_instance_ids') or []
        if physician_id in state.get(instance_id, ())
        and (instance_id, physician_id) not in manual_pairs
    ]


def _validate_schedule(
    instances,
    physicians,
    state,
    eligible_facilities_by_physician,
    minimum_rest_by_physician,
    manual_assignment_only_physician_ids=None,
    details=False,
):
    manual_assignment_only_physician_ids = set(manual_assignment_only_physician_ids or ())
    active_physician_ids = {physician.id for physician in physicians if physician.active}
    instances_by_id = {instance.id: instance for instance in instances}
    intervals_by_physician = defaultdict(list)
    duplicate_violations = 0
    overstaffed_violations = 0
    inactive_physician_violations = 0
    facility_ineligible_violations = 0
    violations = []

    def add_violation(
        violation_type, physician_id, involved_instances, penalty,
        configured_limit=None, actual_value=None, units=None, explanation=None,
        penalty_weight=None, severity_shortfall=None,
    ):
        if not details:
            return
        ordered_instances = sorted(
            involved_instances,
            key=lambda instance: (
                instance.start_datetime, instance.end_datetime, instance.id,
            ),
        )
        violations.append({
            'physician_id': physician_id,
            'violation_type': violation_type,
            'dates_involved': list(dict.fromkeys(
                instance.date.isoformat() for instance in ordered_instances
            )),
            'assignment_details': [
                _assignment_debug_payload(instance)
                for instance in ordered_instances
            ],
            'shift_instance_ids': [
                instance.id for instance in ordered_instances
            ],
            'configured_limit': configured_limit,
            'actual_value': actual_value,
            'units': units,
            'penalty_weight': float(
                penalty if penalty_weight is None else penalty_weight
            ),
            'penalty': float(penalty),
            'severity_shortfall': (
                float(severity_shortfall)
                if severity_shortfall is not None
                else None
            ),
            'explanation': explanation,
        })

    for instance in instances:
        physician_ids = list(state[instance.id])
        seen_physician_ids = set()
        for physician_id in physician_ids:
            if physician_id in seen_physician_ids:
                duplicate_violations += 1
                add_violation(
                    'DUPLICATE_ASSIGNMENT', physician_id, [instance],
                    Decimal(OVERLAP_VIOLATION_PENALTY),
                    configured_limit='One assignment per physician per shift',
                    actual_value=physician_ids.count(physician_id),
                    explanation='Physician is assigned more than once to the same shift.',
                )
            seen_physician_ids.add(physician_id)
        excess_physician_ids = physician_ids[instance.required_staffing:]
        overstaffed_violations += len(excess_physician_ids)
        for physician_id in excess_physician_ids:
            add_violation(
                'OVERSTAFFED_SHIFT', physician_id, [instance],
                Decimal(COVERAGE_PENALTY),
                configured_limit=instance.required_staffing,
                actual_value=len(physician_ids),
                units='ASSIGNMENTS',
                explanation='This assignment exceeds the shift\'s required staffing.',
            )
        for physician_id in physician_ids:
            if physician_id not in active_physician_ids:
                inactive_physician_violations += 1
                add_violation(
                    'INACTIVE_PHYSICIAN_ASSIGNMENT', physician_id, [instance],
                    Decimal(INACTIVE_PHYSICIAN_PENALTY),
                    configured_limit='Active physician',
                    actual_value='Inactive or unavailable physician',
                    explanation='Shift is assigned to a physician who is not active in this scheduling domain.',
                )
            if (
                physician_id not in manual_assignment_only_physician_ids
                and not _is_instance_eligible(instance, physician_id, eligible_facilities_by_physician)
            ):
                facility_ineligible_violations += 1
                add_violation(
                    'FACILITY_INELIGIBLE_ASSIGNMENT', physician_id, [instance],
                    Decimal(FACILITY_ELIGIBILITY_PENALTY),
                    configured_limit='Eligible facility',
                    actual_value=(
                        instance.facility.short_name or instance.facility.name
                    ),
                    explanation='Physician is assigned at a facility not permitted by the Contract.',
                )
            intervals_by_physician[physician_id].append(instance.id)

    overlap_violations = 0
    rest_violations = 0
    rest_penalty = Decimal('0')
    boundary_context = _published_boundary_context(instances)
    for physician_id, instance_ids in intervals_by_physician.items():
        if physician_id in manual_assignment_only_physician_ids:
            continue
        physician_instances = sorted(
            (
                instances_by_id[instance_id]
                for instance_id in instance_ids
                if instance_id in instances_by_id
            ),
            key=lambda instance: (instance.start_datetime, instance.end_datetime, instance.id),
        )
        minimum_rest_policy = minimum_rest_by_physician.get(
            physician_id, DEFAULT_MIN_REST_HOURS,
        )
        for index, left in enumerate(physician_instances):
            for right in physician_instances[index + 1:]:
                if right.start_datetime < left.end_datetime and right.end_datetime > left.start_datetime:
                    overlap_violations += 1
                    add_violation(
                        'OVERLAPPING_ASSIGNMENTS', physician_id, [left, right],
                        Decimal(OVERLAP_VIOLATION_PENALTY),
                        configured_limit='No overlapping assignments',
                        actual_value='Overlapping times',
                        explanation='Physician is assigned to shifts whose times overlap.',
                    )
                    continue
                if left.end_datetime <= right.start_datetime:
                    rest_gap = right.start_datetime - left.end_datetime
                    rest_source = left
                else:
                    rest_gap = left.start_datetime - right.end_datetime
                    rest_source = right
                minimum_rest = timedelta(hours=float(
                    _required_rest_hours_after(
                        minimum_rest_policy, rest_source,
                    )
                ))
                if rest_gap < minimum_rest:
                    rest_violations += 1
                    required_hours = Decimal(str(
                        minimum_rest.total_seconds() / 3600
                    ))
                    shortfall, penalty = _rest_violation_penalty(
                        minimum_rest_policy, required_hours, rest_gap,
                    )
                    rest_penalty += penalty
                    add_violation(
                        'INSUFFICIENT_REST', physician_id, [left, right],
                        penalty,
                        configured_limit=float(
                            minimum_rest.total_seconds() / 3600
                        ),
                        actual_value=float(rest_gap.total_seconds() / 3600),
                        units='HOURS',
                        penalty_weight=_rest_penalty_weight(minimum_rest_policy),
                        severity_shortfall=shortfall,
                        explanation='Physician has less time off between these assignments than configured.',
                    )

        # The prior schedule is immutable context.  Only conflicts involving
        # a current-block assignment are charged to this schedule.
        for current in physician_instances:
            for prior in boundary_context.get(physician_id, ()):
                if (
                    current.start_datetime < prior.end_datetime
                    and current.end_datetime > prior.start_datetime
                ):
                    overlap_violations += 1
                    add_violation(
                        'OVERLAPPING_ASSIGNMENTS', physician_id,
                        [prior, current],
                        Decimal(OVERLAP_VIOLATION_PENALTY),
                        configured_limit='No overlapping assignments',
                        actual_value='Overlapping times',
                        explanation='Current assignment overlaps an assignment in the preceding published block.',
                    )
                    continue
                if prior.end_datetime <= current.start_datetime:
                    rest_gap = current.start_datetime - prior.end_datetime
                    rest_source = prior
                else:
                    rest_gap = prior.start_datetime - current.end_datetime
                    rest_source = current
                minimum_rest = timedelta(hours=float(
                    _required_rest_hours_after(
                        minimum_rest_policy, rest_source,
                    )
                ))
                if rest_gap < minimum_rest:
                    rest_violations += 1
                    required_hours = Decimal(str(
                        minimum_rest.total_seconds() / 3600
                    ))
                    shortfall, penalty = _rest_violation_penalty(
                        minimum_rest_policy, required_hours, rest_gap,
                    )
                    rest_penalty += penalty
                    add_violation(
                        'INSUFFICIENT_REST', physician_id, [prior, current],
                        penalty,
                        configured_limit=float(
                            minimum_rest.total_seconds() / 3600
                        ),
                        actual_value=float(rest_gap.total_seconds() / 3600),
                        units='HOURS',
                        penalty_weight=_rest_penalty_weight(minimum_rest_policy),
                        severity_shortfall=shortfall,
                        explanation='Current assignment provides less recovery time after the preceding published block than configured.',
                    )

    return {
        'final_overlap_violations': overlap_violations,
        'final_rest_violations': rest_violations,
        'final_rest_penalty': float(rest_penalty),
        'final_duplicate_violations': duplicate_violations,
        'final_overstaffed_violations': overstaffed_violations,
        'final_inactive_physician_violations': inactive_physician_violations,
        'final_facility_ineligible_violations': facility_ineligible_violations,
        'violations': violations,
    }


def _streak_excess_score(sorted_dates, max_streak, penalty):
    """Charge once for each adjacent-date streak longer than ``max_streak``."""
    if not sorted_dates:
        return Decimal('0')
    score = Decimal('0')
    streak = 1
    previous_date = sorted_dates[0]
    for current_date in sorted_dates[1:]:
        if current_date == previous_date:
            continue
        if current_date == previous_date + timedelta(days=1):
            streak += 1
        else:
            streak = 1
        if streak == max_streak + 1:
            score += penalty
        previous_date = current_date
    return score


def _streak_shortfall_score(sorted_dates, min_streak, penalty):
    """Charge once for each completed adjacent-date streak below the minimum."""
    ordered_dates = sorted(set(sorted_dates))
    if not ordered_dates:
        return Decimal('0')
    score = Decimal('0')
    streak = 1
    previous_date = ordered_dates[0]
    for current_date in ordered_dates[1:]:
        if current_date == previous_date + timedelta(days=1):
            streak += 1
        else:
            if streak < min_streak:
                score += penalty
            streak = 1
        previous_date = current_date
    if streak < min_streak:
        score += penalty
    return score


def _workload_rule_limit(contract, key, default):
    settings = contract.workload_settings if isinstance(contract.workload_settings, dict) else {}
    return _positive_int_or_default(settings.get(key), default)


def _workload_rule_penalty(contract, key, default):
    settings = contract.workload_settings if isinstance(contract.workload_settings, dict) else {}
    return _positive_decimal_or_default(settings.get(key), default)


def _same_shift_rule(contract):
    settings = contract.workload_settings if isinstance(contract.workload_settings, dict) else {}
    limit = _decimal_or_none(settings.get('max_same_shifts_in_row'))
    penalty = _decimal_or_none(settings.get('max_same_shifts_in_row_penalty_weight'))
    if limit is None or limit <= 0 or penalty is None or penalty <= 0:
        return None
    return max(int(limit), 1), penalty


def _night_rule_limit(contract, key, default):
    settings = contract.night_settings if isinstance(contract.night_settings, dict) else {}
    return _positive_int_or_default(settings.get(key), default)


def _night_rule_penalty(contract, key, default):
    settings = contract.night_settings if isinstance(contract.night_settings, dict) else {}
    return _positive_decimal_or_default(settings.get(key), default)


def _night_settings(contract):
    return contract.night_settings if isinstance(contract.night_settings, dict) else {}


def _contract_rule_identity(contract):
    if contract is None:
        return {
            'contract_id': None,
            'contract_name': None,
        }
    return {
        'contract_id': contract.id,
        'contract_name': contract.name,
    }


def _night_rules_debug_payload(contract):
    settings = _night_settings(contract)
    return {
        'contract_id': contract.id,
        'contract_name': contract.name,
        'period_rules': _unique_night_period_rules(settings),
        'min_consecutive_night_shifts': _configured_positive_int(
            settings,
            'min_consecutive_night_shifts',
        ),
        'min_consecutive_night_shifts_penalty_weight': float(
            _configured_positive_penalty(
                settings,
                'min_consecutive_night_shifts_penalty_weight',
                DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
            )
        ),
        'max_consecutive_night_shifts': _configured_positive_int(
            settings,
            'max_consecutive_night_shifts',
        ),
        'max_consecutive_night_shifts_penalty_weight': float(
            _configured_positive_penalty(
                settings,
                'max_consecutive_night_shifts_penalty_weight',
                DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
            )
        ),
        'days_off_after_night_block': _configured_positive_int(
            settings,
            'days_off_after_night_block',
        ),
        'days_off_after_night_block_penalty_weight': float(
            _configured_positive_penalty(
                settings,
                'days_off_after_night_block_penalty_weight',
                DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
            )
        ),
        'days_off_before_next_night_shift': _configured_positive_int(
            settings,
            'days_off_before_next_night_shift',
        ),
        'days_off_before_next_night_shift_penalty_weight': float(
            _configured_positive_penalty(
                settings,
                'days_off_before_next_night_shift_penalty_weight',
                DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
            )
        ),
    }


def _unique_night_period_rules(settings):
    rules = []
    seen = set()
    for rule in settings.get('period_rules') or []:
        if not isinstance(rule, dict):
            continue
        min_shifts = _decimal_or_none(rule.get('min_shifts'))
        max_shifts = _decimal_or_none(rule.get('max_shifts'))
        if min_shifts is None and max_shifts is None:
            continue
        period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
        min_penalty = _decimal_or_none(rule.get('min_penalty_weight'))
        max_penalty = _decimal_or_none(rule.get('max_penalty_weight'))
        key = (
            period_type,
            str(min_shifts) if min_shifts is not None else '',
            str(max_shifts) if max_shifts is not None else '',
            str(min_penalty) if min_penalty is not None else '',
            str(max_penalty) if max_penalty is not None else '',
        )
        if key in seen:
            continue
        seen.add(key)
        rules.append(rule)
    return rules


def _configured_positive_int(settings, key):
    value = _decimal_or_none(settings.get(key))
    if value is None or value <= 0:
        return None
    return int(value)


def _configured_positive_penalty(settings, key, default):
    value = _decimal_or_none(settings.get(key))
    if value is None or value < 0:
        return Decimal('0')
    return value


def _period_contains_date(period_type, period_start, period_end, current_date):
    if period_type == 'MONTH':
        month_start = current_date.replace(day=1)
        next_month = (
            current_date.replace(year=current_date.year + 1, month=1, day=1)
            if current_date.month == 12
            else current_date.replace(month=current_date.month + 1, day=1)
        )
        month_end = next_month - timedelta(days=1)
        return max(month_start, period_start), min(month_end, period_end)
    return period_start, period_end


def _period_windows(instances, period_type):
    if not instances:
        return []
    schedule_block = getattr(instances[0], 'schedule_block', None)
    if schedule_block is not None:
        period_start = schedule_block.start_date
        period_end = schedule_block.end_date
    else:
        period_start = min(instance.date for instance in instances)
        period_end = max(instance.date for instance in instances)
    dates = tuple(sorted({instance.date for instance in instances}))
    # Cache values, never model objects or mutable schedule state. Changed
    # bounds/dates produce a new key; callers receive their own mutable list.
    return list(_period_windows_for_dates(period_start, period_end, dates, period_type))


@lru_cache(maxsize=128)
def _period_windows_for_dates(period_start, period_end, dates, period_type):
    if period_type == 'WEEK':
        # WEEK is retained as the stored/API value for backward compatibility,
        # but its authoritative meaning is every complete rolling seven-day
        # window contained in the Schedule Block. It never resets on a named
        # weekday and partial edge fragments are not treated as full windows.
        last_start = period_end - timedelta(days=6)
        if last_start < period_start:
            return ()
        return tuple(
            (window_start, window_start + timedelta(days=6))
            for offset in range((last_start - period_start).days + 1)
            for window_start in (period_start + timedelta(days=offset),)
        )
    return tuple(sorted({
        _period_contains_date(period_type, period_start, period_end, current_date)
        for current_date in dates
    }))


def _month_bounds(current_date):
    month_start = current_date.replace(day=1)
    next_month = (
        current_date.replace(year=current_date.year + 1, month=1, day=1)
        if current_date.month == 12
        else current_date.replace(month=current_date.month + 1, day=1)
    )
    return month_start, next_month - timedelta(days=1)


def _prorated_decimal(value, ratio, units, bound_type):
    if value is None:
        return None
    prorated = value * ratio
    if units == 'SHIFTS':
        rounding = ROUND_FLOOR if bound_type == 'min' else ROUND_CEILING
        return prorated.to_integral_value(rounding=rounding)
    return prorated.quantize(Decimal('0.01'))


def _effective_workload_rule(rule, window_start, window_end):
    effective_min = rule['min_value']
    effective_max = rule['max_value']
    proration = None
    debug_warning = None
    if rule['period_type'] == 'MONTH':
        month_start, month_end = _month_bounds(window_start)
        if window_start != month_start or window_end != month_end:
            days_in_window = Decimal((window_end - window_start).days + 1)
            days_in_month = Decimal((month_end - month_start).days + 1)
            ratio = days_in_window / days_in_month
            effective_min = _prorated_decimal(rule['min_value'], ratio, rule['units'], 'min')
            effective_max = _prorated_decimal(rule['max_value'], ratio, rule['units'], 'max')
            proration = {
                'period_days_in_schedule_block': int(days_in_window),
                'days_in_month': int(days_in_month),
                'ratio': float(ratio),
            }
            debug_warning = 'Month workload rule prorated for partial-month schedule block.'
    return {
        **rule,
        'raw_min_value': rule['min_value'],
        'raw_max_value': rule['max_value'],
        'min_value': effective_min,
        'max_value': effective_max,
        'proration': proration,
        'debug_warning': debug_warning,
    }


def _night_minimum_period_priority(period_type):
    priorities = {
        'SCHEDULE_BLOCK': 0,
        'MONTH': 1,
        'WEEK': 2,
    }
    return priorities.get(period_type or 'SCHEDULE_BLOCK', 99)


def _dedupe_night_minimum_rows(rows):
    kept_by_key = {}
    suppressed = []
    for row in sorted(
        rows,
        key=lambda item: (
            item['physician_id'],
            item['period_start'],
            item['period_end'],
            item['minimum'],
            _night_minimum_period_priority(item['period_type']),
        ),
    ):
        key = (
            row['physician_id'],
            row['period_start'],
            row['period_end'],
            row['minimum'],
        )
        kept = kept_by_key.get(key)
        if kept is None:
            kept_by_key[key] = row
            continue
        suppressed.append(
            {
                'physician_id': row['physician_id'],
                'physician': row['physician'],
                'contract_id': row.get('contract_id'),
                'contract_name': row.get('contract_name'),
                'suppressed_period_type': row['period_type'],
                'kept_period_type': kept['period_type'],
                'configured_minimum': row['minimum'],
                'period_start': row['period_start'],
                'period_end': row['period_end'],
                'reason': (
                    'Equivalent minimum-night rule for the same physician, effective date range, '
                    'and configured minimum was already applied.'
                ),
            }
        )
    return list(kept_by_key.values()), suppressed


class _NightWindowIndex:
    """Per-evaluation counts; never reuse across mutable candidate schedules."""

    def __init__(self, instances, state):
        instances_by_id = {instance.id: instance for instance in instances}
        self.dates = defaultdict(list)
        for instance_id, physician_ids in state.items():
            instance = instances_by_id.get(instance_id)
            if instance is None or not instance.shift_template.night_shift:
                continue
            # Match the reference counter: one count per shift/physician pair,
            # including distinct shifts on the same date, not duplicate IDs.
            for physician_id in set(physician_ids):
                self.dates[physician_id].append(instance.date)
        for dates in self.dates.values():
            dates.sort()

    def count(self, physician_id, start, end):
        dates = self.dates.get(physician_id, ())
        return max(0, bisect_right(dates, end) - bisect_left(dates, start))


def _night_minimum_rule_evaluation(instances, physicians, state, contract_by_physician, *, night_counts=None):
    if night_counts is None:
        night_counts = _NightWindowIndex(instances, state)
    candidate_rows = []
    required_values = []
    period_types = []
    for physician in physicians:
        contract = contract_by_physician.get(physician.id)
        if contract is None:
            continue
        for rule in _night_minimum_rules_for_contract(contract):
            required_values.append(rule['minimum'])
            period_types.append(rule['period_type'])
            for window_start, window_end in _period_windows(instances, rule['period_type']):
                count = night_counts.count(
                    physician.id,
                    window_start,
                    window_end,
                )
                candidate_rows.append(
                    {
                        'physician_id': physician.id,
                        'physician': _physician_display_name(physician),
                        **_contract_rule_identity(contract),
                        'period_type': rule['period_type'],
                        'period_start': window_start.isoformat(),
                        'period_end': window_end.isoformat(),
                        'minimum': rule['minimum'],
                        'actual': count,
                        'penalty_weight': rule['penalty_weight'],
                    }
                )

    applied_rows, suppressed_rows = _dedupe_night_minimum_rows(candidate_rows)
    under = [
        row
        for row in applied_rows
        if row['actual'] < row['minimum']
    ]
    over = [
        row
        for row in applied_rows
        if row['actual'] > row['minimum']
    ]
    return {
        'night_minimum_required': max(required_values) if required_values else 0,
        'night_minimum_period': ', '.join(sorted(set(period_types))) if period_types else None,
        'physicians_under_night_minimum': under,
        'physicians_over_night_minimum': over,
        'night_minimum_violations_count': len(under),
        'night_minimum_rules_applied': applied_rows,
        'night_minimum_rules_suppressed_as_duplicates': suppressed_rows,
    }


def _assignment_debug_payload(instance):
    return {
        'shift_instance_id': instance.id,
        'date': instance.date.isoformat(),
        'facility': instance.facility.short_name or instance.facility.name,
        'shift_template': instance.shift_template.name,
        'start_datetime': instance.start_datetime.isoformat(),
        'end_datetime': instance.end_datetime.isoformat(),
        'night_shift': bool(instance.shift_template.night_shift),
    }


def _night_blocks(night_instances):
    blocks = []
    current = []
    previous_date = None
    for instance in sorted(night_instances, key=lambda item: (item.date, item.start_datetime, item.id)):
        if previous_date is None or instance.date == previous_date + timedelta(days=1):
            current.append(instance)
        else:
            blocks.append(current)
            current = [instance]
        previous_date = instance.date
    if current:
        blocks.append(current)
    return blocks


def _block_dates(block):
    return [instance.date.isoformat() for instance in block]


def _full_calendar_days_between(left_date, right_date):
    return max((right_date - left_date).days - 1, 0)


def _night_block_extension_bonus(
    instances_by_id,
    state,
    contract_by_physician,
    physician_id,
    instance,
    *,
    assigned_night_instances=None,
):
    if not instance.shift_template.night_shift:
        return Decimal('0')
    physician_nights = (
        list(assigned_night_instances)
        if assigned_night_instances is not None
        else [
            instances_by_id[assigned_instance_id]
            for assigned_instance_id, physician_ids in state.items()
            if physician_id in physician_ids
            and assigned_instance_id in instances_by_id
            and instances_by_id[assigned_instance_id].shift_template.night_shift
        ]
    )
    if not physician_nights:
        return Decimal('0')

    contract = contract_by_physician.get(physician_id)
    settings = _night_settings(contract) if contract is not None else {}
    max_consecutive = _configured_positive_int(
        settings,
        'max_consecutive_night_shifts',
    )
    min_consecutive = _configured_positive_int(
        settings,
        'min_consecutive_night_shifts',
    )
    projected_blocks = _night_blocks([*physician_nights, instance])
    for block in projected_blocks:
        dates = {item.date for item in block}
        if instance.date not in dates:
            continue
        if max_consecutive is not None and len(block) > max_consecutive:
            return Decimal('0')
        if (
            instance.date - timedelta(days=1) in dates
            or instance.date + timedelta(days=1) in dates
        ):
            days_after = _configured_positive_int(settings, 'days_off_after_night_block') or 0
            days_after_penalty = _configured_positive_penalty(
                settings,
                'days_off_after_night_block_penalty_weight',
                DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
            )
            min_consecutive_penalty = _configured_positive_penalty(
                settings,
                'min_consecutive_night_shifts_penalty_weight',
                DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
            )
            min_consecutive_bonus = (
                min_consecutive_penalty * Decimal(max(min_consecutive - len(block), 1))
                if min_consecutive is not None and len(block) <= min_consecutive
                else Decimal('0')
            )
            configured_guidance = max(
                days_after_penalty * Decimal(
                    min(days_after, max_consecutive or max(days_after, 1))
                ),
                min_consecutive_bonus,
            )
            return -configured_guidance
    return Decimal('0')


def _can_extend_night_block(instances_by_id, state, contract_by_physician, physician_id, instance):
    return _night_block_extension_bonus(
        instances_by_id,
        state,
        contract_by_physician,
        physician_id,
        instance,
    ) < 0


def _night_violation_report(
    instances,
    physicians,
    state,
    contract_by_physician,
    include_internal_heuristics=False,
    default_target_override=None,
):
    physicians_by_id = {physician.id: physician for physician in physicians}
    instances_by_id = {instance.id: instance for instance in instances}
    current_instance_ids = set(instances_by_id)
    boundary_context = _published_boundary_context(instances)
    assignments_by_physician = defaultdict(list)
    night_instances_by_physician = defaultdict(list)
    total_night_shifts = 0

    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None:
            continue
        for physician_id in physician_ids:
            assignments_by_physician[physician_id].append(instance)
            if instance.shift_template.night_shift:
                night_instances_by_physician[physician_id].append(instance)
                total_night_shifts += 1
    assigned_night_dates = {
        instance.date
        for night_instances in night_instances_by_physician.values()
        for instance in night_instances
    }

    score = Decimal('0')
    violations = []
    night_counts = {
        physician.id: len(night_instances_by_physician[physician.id])
        for physician in physicians
    }
    default_target = default_target_override if default_target_override is not None else (
        Decimal(total_night_shifts) / Decimal(len(physicians))
        if physicians
        else Decimal('0')
    )
    night_minimum_rules_applied = []
    night_minimum_rules_suppressed_as_duplicates = []
    night_counts_index = _NightWindowIndex(instances, state)

    for physician in physicians:
        physician_id = physician.id
        contract = contract_by_physician.get(physician_id)
        if contract is None:
            continue
        settings = _night_settings(contract)
        night_instances = sorted(
            night_instances_by_physician[physician_id],
            key=lambda item: (item.date, item.start_datetime, item.id),
        )
        night_count = len(night_instances)
        prior_assignments = list(boundary_context.get(physician_id, ()))
        prior_night_instances = [
            instance for instance in prior_assignments
            if instance.shift_template.night_shift
        ]
        current_night_blocks = _night_blocks(night_instances)
        night_blocks = _night_blocks([*prior_night_instances, *night_instances])

        configured_volume_rule = False
        minimum_evaluation = _night_minimum_rule_evaluation(
            instances,
            [physician],
            state,
            contract_by_physician,
            night_counts=night_counts_index,
        )
        night_minimum_rules_applied.extend(minimum_evaluation['night_minimum_rules_applied'])
        night_minimum_rules_suppressed_as_duplicates.extend(
            minimum_evaluation['night_minimum_rules_suppressed_as_duplicates']
        )
        if minimum_evaluation['night_minimum_rules_applied']:
            configured_volume_rule = True
        for row in minimum_evaluation['physicians_under_night_minimum']:
            penalty_weight = Decimal(str(row['penalty_weight']))
            excess = row['minimum'] - row['actual']
            penalty = Decimal(excess) * penalty_weight
            score += penalty
            violations.append(
                {
                    'physician_id': physician_id,
                    'physician': _physician_display_name(physician),
                    **_contract_rule_identity(contract),
                    'violation_type': 'NIGHT_UNDER_MINIMUM',
                    'dates_involved': [],
                    'night_block_dates': [],
                    'period_type': row['period_type'],
                    'period_start': row['period_start'],
                    'period_end': row['period_end'],
                    'configured_limit': row['minimum'],
                    'actual_value': row['actual'],
                    'penalty_weight': float(penalty_weight),
                    'penalty': float(penalty),
                    'explanation': 'Configured minimum night-shift volume was not met for this period.',
                }
            )

        for rule in _unique_night_period_rules(settings):
            min_shifts = _decimal_or_none(rule.get('min_shifts'))
            max_shifts = _decimal_or_none(rule.get('max_shifts'))
            if min_shifts is None and max_shifts is None:
                continue
            configured_volume_rule = True
            period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
            for window_start, window_end in _period_windows(instances, period_type):
                count = sum(
                    1
                    for instance in night_instances
                    if window_start <= instance.date <= window_end
                )
                if max_shifts is not None and count > int(max_shifts):
                    penalty = _configured_positive_penalty(
                        rule,
                        'max_penalty_weight',
                        DEFAULT_NIGHT_BALANCE_PENALTY,
                    )
                    if penalty <= 0:
                        continue
                    excess = count - int(max_shifts)
                    score += Decimal(excess) * penalty
                    violations.append(
                        {
                            'physician_id': physician_id,
                            'physician': _physician_display_name(physician),
                            **_contract_rule_identity(contract),
                            'violation_type': 'NIGHT_OVER_MAXIMUM',
                            'dates_involved': [
                                instance.date.isoformat()
                                for instance in night_instances
                                if window_start <= instance.date <= window_end
                            ],
                            'shift_instance_ids': [
                                instance.id
                                for instance in night_instances
                                if window_start <= instance.date <= window_end
                            ],
                            'night_block_dates': [
                                _block_dates(block)
                                for block in current_night_blocks
                                if any(window_start <= instance.date <= window_end for instance in block)
                            ],
                            'period_type': period_type,
                            'period_start': window_start.isoformat(),
                            'period_end': window_end.isoformat(),
                            'configured_limit': int(max_shifts),
                            'actual_value': count,
                            'penalty_weight': float(penalty),
                            'penalty': float(Decimal(excess) * penalty),
                            'explanation': 'Configured maximum night-shift volume was exceeded for this period.',
                        }
                    )

        max_consecutive = _configured_positive_int(
            settings,
            'max_consecutive_night_shifts',
        )
        min_consecutive = _configured_positive_int(
            settings,
            'min_consecutive_night_shifts',
        )
        min_consecutive_penalty = _configured_positive_penalty(
            settings,
            'min_consecutive_night_shifts_penalty_weight',
            DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
        )
        consecutive_penalty = _configured_positive_penalty(
            settings,
            'max_consecutive_night_shifts_penalty_weight',
            DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
        )
        for block in night_blocks:
            current_block_instances = [
                instance for instance in block
                if instance.id in current_instance_ids
            ]
            if not current_block_instances:
                continue
            if (
                min_consecutive is not None
                and min_consecutive_penalty > 0
                and len(block) < min_consecutive
            ):
                penalty = min_consecutive_penalty
                score += penalty
                violations.append(
                    {
                        'physician_id': physician_id,
                        'physician': _physician_display_name(physician),
                        **_contract_rule_identity(contract),
                        'violation_type': 'MIN_CONSECUTIVE_NIGHTS',
                        'dates_involved': _block_dates(block),
                        'night_block_dates': _block_dates(block),
                        'night_block_assignments': [
                            _assignment_debug_payload(instance)
                            for instance in block
                        ],
                        'shift_instance_ids': [instance.id for instance in block],
                        'configured_limit': min_consecutive,
                        'actual_value': len(block),
                        'penalty_weight': float(min_consecutive_penalty),
                        'penalty': float(penalty),
                        'explanation': 'Night block is shorter than the configured minimum consecutive nights.',
                    }
                )
            if (
                max_consecutive is not None
                and consecutive_penalty > 0
                and len(block) > max_consecutive
            ):
                prior_count = len(block) - len(current_block_instances)
                prior_excess = max(prior_count - max_consecutive, 0)
                excess = max(len(block) - max_consecutive - prior_excess, 0)
                if not excess:
                    continue
                penalty = consecutive_penalty
                score += penalty
                violations.append(
                    {
                        'physician_id': physician_id,
                        'physician': _physician_display_name(physician),
                        **_contract_rule_identity(contract),
                        'violation_type': 'MAX_CONSECUTIVE_NIGHTS',
                        'dates_involved': _block_dates(block),
                        'night_block_dates': _block_dates(block),
                        'night_block_assignments': [
                            _assignment_debug_payload(instance)
                            for instance in block
                        ],
                        'shift_instance_ids': [instance.id for instance in block],
                        'configured_limit': max_consecutive,
                        'actual_value': len(block),
                        'penalty_weight': float(consecutive_penalty),
                        'penalty': float(penalty),
                        'explanation': 'Night block is longer than the configured maximum consecutive nights.',
                    }
                )
            elif (
                include_internal_heuristics
                and
                len(block) == 1
                and (min_consecutive or max_consecutive or 0) > 1
                and max(min_consecutive_penalty, consecutive_penalty) > 0
                and (
                    block[0].date - timedelta(days=1) in assigned_night_dates
                    or block[0].date + timedelta(days=1) in assigned_night_dates
                )
            ):
                score += max(
                    min_consecutive_penalty, consecutive_penalty,
                ) * Decimal('2')

        assignments = sorted(
            [*prior_assignments, *assignments_by_physician[physician_id]],
            key=lambda item: (item.start_datetime, item.end_datetime, item.id),
        )
        days_after = _configured_positive_int(settings, 'days_off_after_night_block')
        days_after_penalty = _configured_positive_penalty(
            settings,
            'days_off_after_night_block_penalty_weight',
            DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
        )
        if days_after is not None and days_after_penalty > 0:
            for block in night_blocks:
                block_instance_ids = {instance.id for instance in block}
                block_end = block[-1]
                next_assignment = next(
                    (
                        assignment
                        for assignment in assignments
                        if assignment.id not in block_instance_ids
                        and not assignment.shift_template.night_shift
                        and assignment.start_datetime >= block_end.end_datetime
                    ),
                    None,
                )
                if next_assignment is None:
                    continue
                if next_assignment.id not in current_instance_ids:
                    continue
                actual_days_off = _full_calendar_days_between(block_end.date, next_assignment.date)
                if actual_days_off < days_after:
                    severity_shortfall = days_after - actual_days_off
                    penalty = days_after_penalty * Decimal(severity_shortfall)
                    score += penalty
                    violations.append(
                        {
                            'physician_id': physician_id,
                            'physician': _physician_display_name(physician),
                            **_contract_rule_identity(contract),
                            'violation_type': 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT',
                            'dates_involved': [
                                *_block_dates(block),
                                next_assignment.date.isoformat(),
                            ],
                            'night_block_dates': _block_dates(block),
                            'night_block_assignments': [
                                _assignment_debug_payload(instance)
                                for instance in block
                            ],
                            'shift_instance_ids': [
                                *[instance.id for instance in block],
                                next_assignment.id,
                            ],
                            'next_assignment': _assignment_debug_payload(next_assignment),
                            'assignment_details': [
                                *[
                                    _assignment_debug_payload(instance)
                                    for instance in block
                                ],
                                _assignment_debug_payload(next_assignment),
                            ],
                            'configured_limit': days_after,
                            'actual_value': actual_days_off,
                            'penalty_weight': float(days_after_penalty),
                            'penalty': float(penalty),
                            'severity_shortfall': severity_shortfall,
                            'explanation': 'Physician returned to a non-night shift too soon after a night block.',
                        }
                    )

        days_before_next_night_block = _configured_positive_int(settings, 'days_off_before_next_night_shift')
        days_before_next_night_block_penalty = _configured_positive_penalty(
            settings,
            'days_off_before_next_night_shift_penalty_weight',
            DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
        )
        if (
            days_before_next_night_block is not None
            and days_before_next_night_block_penalty > 0
        ):
            for prior_block, next_block in zip(night_blocks, night_blocks[1:]):
                if not any(
                    instance.id in current_instance_ids for instance in next_block
                ):
                    continue
                prior_block_end = prior_block[-1]
                next_block_start = next_block[0]
                actual_days_off = _full_calendar_days_between(prior_block_end.date, next_block_start.date)
                if actual_days_off < days_before_next_night_block:
                    severity_shortfall = (
                        days_before_next_night_block - actual_days_off
                    )
                    penalty = (
                        days_before_next_night_block_penalty
                        * Decimal(severity_shortfall)
                    )
                    score += penalty
                    violations.append(
                        {
                            'physician_id': physician_id,
                            'physician': _physician_display_name(physician),
                            **_contract_rule_identity(contract),
                            'violation_type': 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK',
                            'dates_involved': [
                                *_block_dates(prior_block),
                                *_block_dates(next_block),
                            ],
                            'night_block_dates': [
                                _block_dates(prior_block),
                                _block_dates(next_block),
                            ],
                            'prior_night_block_dates': _block_dates(prior_block),
                            'next_night_block_dates': _block_dates(next_block),
                            'prior_night_block_assignments': [
                                _assignment_debug_payload(instance)
                                for instance in prior_block
                            ],
                            'next_night_block_assignments': [
                                _assignment_debug_payload(instance)
                                for instance in next_block
                            ],
                            'night_block_assignments': [
                                _assignment_debug_payload(instance)
                                for instance in [*prior_block, *next_block]
                            ],
                            'shift_instance_ids': [
                                *[instance.id for instance in prior_block],
                                *[instance.id for instance in next_block],
                            ],
                            'assignment_details': [
                                *[
                                    _assignment_debug_payload(instance)
                                    for instance in prior_block
                                ],
                                *[
                                    _assignment_debug_payload(instance)
                                    for instance in next_block
                                ],
                            ],
                            'configured_limit': days_before_next_night_block,
                            'actual_value': actual_days_off,
                            'penalty_weight': float(days_before_next_night_block_penalty),
                            'penalty': float(penalty),
                            'severity_shortfall': severity_shortfall,
                            'explanation': 'Physician started another night block too soon after the prior night block.',
                        }
                    )

    night_shifts_by_physician = [
        {
            'physician_id': physician.id,
            'physician': _physician_display_name(physician),
            'night_shifts': night_counts[physician.id],
        }
        for physician in physicians
    ]
    contracts_used_by_physician = [
        {
            'physician_id': physician.id,
            'physician': _physician_display_name(physician),
            **_contract_rule_identity(contract_by_physician.get(physician.id)),
        }
        for physician in physicians
    ]
    physicians_without_contract = [
        {
            'physician_id': physician.id,
            'physician': _physician_display_name(physician),
        }
        for physician in physicians
        if contract_by_physician.get(physician.id) is None
    ]
    contracts_by_id = {
        contract.id: contract
        for contract in contract_by_physician.values()
        if contract is not None
    }
    night_rules_by_contract = [
        _night_rules_debug_payload(contract)
        for contract in sorted(contracts_by_id.values(), key=lambda item: (item.name.lower(), item.id))
    ]
    night_block_candidates_by_physician = []
    for physician in physicians:
        contract = contract_by_physician.get(physician.id)
        settings = _night_settings(contract) if contract is not None else {}
        blocks = _night_blocks(night_instances_by_physician[physician.id])
        night_block_candidates_by_physician.append(
            {
                'physician_id': physician.id,
                'physician': _physician_display_name(physician),
                **_contract_rule_identity(contract),
                'min_consecutive_night_shifts': _configured_positive_int(
                    settings,
                    'min_consecutive_night_shifts',
                ),
                'max_consecutive_night_shifts': _configured_positive_int(
                    settings,
                    'max_consecutive_night_shifts',
                ),
                'assigned_blocks': [
                    {
                        'dates': _block_dates(block),
                        'length': len(block),
                        'shift_instance_ids': [instance.id for instance in block],
                    }
                    for block in blocks
                ],
            }
        )

    def violations_by_contract(violation_type):
        rows = defaultdict(lambda: {
            'contract_id': None,
            'contract_name': None,
            'violations': 0,
            'penalty': 0.0,
        })
        for violation in violations:
            if violation['violation_type'] != violation_type:
                continue
            key = violation.get('contract_id')
            row = rows[key]
            row['contract_id'] = violation.get('contract_id')
            row['contract_name'] = violation.get('contract_name')
            row['violations'] += 1
            row['penalty'] += float(violation.get('penalty', 0))
        return sorted(
            rows.values(),
            key=lambda item: ((item['contract_name'] or '').lower(), item['contract_id'] or 0),
        )

    violation_types = {violation['violation_type'] for violation in violations}
    unresolved_reasons = []
    if 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT' in violation_types:
        unresolved_reasons.append(
            'Configured days off after night blocks before non-night work are still violated by the final draft.'
        )
    if 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK' in violation_types:
        unresolved_reasons.append(
            'Configured days off after night blocks before another night block are still violated by the final draft.'
        )
    return {
        'score': score,
        'total_night_shifts': total_night_shifts,
        'night_shifts_by_physician': night_shifts_by_physician,
        'night_violations_count': len(violations),
        'night_violations': violations,
        'night_unresolved_reasons': unresolved_reasons,
        'max_nights_assigned_to_one_physician': max(night_counts.values()) if night_counts else 0,
        'night_minimum_rules_applied': night_minimum_rules_applied,
        'night_minimum_rules_suppressed_as_duplicates': night_minimum_rules_suppressed_as_duplicates,
        'contracts_used_by_physician': contracts_used_by_physician,
        'night_rules_by_contract': night_rules_by_contract,
        'physicians_without_contract': physicians_without_contract,
        'night_block_candidates_by_physician': night_block_candidates_by_physician,
        'night_minimum_violations_by_contract': violations_by_contract('NIGHT_UNDER_MINIMUM'),
        'night_maximum_violations_by_contract': violations_by_contract('NIGHT_OVER_MAXIMUM'),
        'min_consecutive_night_violations': [
            violation for violation in violations
            if violation['violation_type'] == 'MIN_CONSECUTIVE_NIGHTS'
        ],
        'max_consecutive_night_violations': [
            violation for violation in violations
            if violation['violation_type'] == 'MAX_CONSECUTIVE_NIGHTS'
        ],
        'post_night_to_non_night_recovery_violations': [
            violation for violation in violations
            if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT'
        ],
        'post_night_to_next_night_block_recovery_violations': [
            violation for violation in violations
            if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK'
        ],
    }


def _night_block_debug(instances, physicians, state, contract_by_physician):
    instances_by_id = {instance.id: instance for instance in instances}
    night_instances_by_physician = defaultdict(list)
    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None or not instance.shift_template.night_shift:
            continue
        for physician_id in physician_ids:
            night_instances_by_physician[physician_id].append(instance)

    physicians_by_id = {physician.id: physician for physician in physicians}
    blocks_by_physician = []
    block_lengths = []
    isolated_night_count = 0
    for physician in physicians:
        blocks = []
        for block in _night_blocks(night_instances_by_physician[physician.id]):
            block_lengths.append(len(block))
            if len(block) == 1:
                isolated_night_count += 1
            blocks.append(
                {
                    'dates': _block_dates(block),
                    'length': len(block),
                    'shift_instance_ids': [instance.id for instance in block],
                    'shift_template_ids': sorted({instance.shift_template_id for instance in block}),
                    'facilities': sorted(
                        {
                            instance.facility.short_name or instance.facility.name
                            for instance in block
                        }
                    ),
                }
            )
        if blocks:
            blocks_by_physician.append(
                {
                    'physician_id': physician.id,
                    'physician': _physician_display_name(physician),
                    **_contract_rule_identity(contract_by_physician.get(physician.id)),
                    'blocks': blocks,
                }
            )

    night_report = _night_violation_report(
        instances,
        physicians,
        state,
        contract_by_physician,
    )
    post_recovery_count = sum(
        1
        for violation in night_report['night_violations']
        if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT'
    )
    next_night_block_recovery_count = sum(
        1
        for violation in night_report['night_violations']
        if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK'
    )
    return {
        'night_blocks_by_physician': blocks_by_physician,
        'night_blocks_assigned': blocks_by_physician,
        'isolated_night_count': isolated_night_count,
        'night_blocks_count': len(block_lengths),
        'average_night_block_length': (
            float(Decimal(sum(block_lengths)) / Decimal(len(block_lengths)))
            if block_lengths
            else 0.0
        ),
        'max_night_block_length': max(block_lengths) if block_lengths else 0,
        'post_night_recovery_violations_count': post_recovery_count,
        'next_night_block_recovery_violations_count': next_night_block_recovery_count,
    }


def _night_minimum_rules_for_contract(contract):
    settings = _night_settings(contract)
    rules = []
    for rule in _unique_night_period_rules(settings):
        min_shifts = _decimal_or_none(rule.get('min_shifts'))
        penalty_weight = _configured_positive_penalty(
            rule,
            'min_penalty_weight',
            DEFAULT_NIGHT_BALANCE_PENALTY,
        )
        if min_shifts is None or min_shifts <= 0 or penalty_weight <= 0:
            continue
        rules.append(
            {
                'period_type': rule.get('period_type') or 'SCHEDULE_BLOCK',
                'minimum': int(min_shifts),
                'penalty_weight': float(penalty_weight),
            }
        )
    return rules


def _night_count_for_window(instances_by_id, state, physician_id, window_start, window_end):
    return sum(
        1
        for instance_id, physician_ids in state.items()
        if physician_id in physician_ids
        and instance_id in instances_by_id
        and instances_by_id[instance_id].shift_template.night_shift
        and window_start <= instances_by_id[instance_id].date <= window_end
    )


def _night_minimum_status(instances, physicians, state, contract_by_physician):
    return _night_minimum_rule_evaluation(
        instances,
        physicians,
        state,
        contract_by_physician,
    )


def _night_minimum_candidate_bonus(instances, state, contract_by_physician, physician_id, instance):
    if not instance.shift_template.night_shift:
        return Decimal('0')
    contract = contract_by_physician.get(physician_id)
    if contract is None:
        return Decimal('0')
    instances_by_id = {candidate.id: candidate for candidate in instances}
    best_bonus = Decimal('0')
    for rule in _night_minimum_rules_for_contract(contract):
        for window_start, window_end in _period_windows(instances, rule['period_type']):
            if not (window_start <= instance.date <= window_end):
                continue
            count = _night_count_for_window(
                instances_by_id,
                state,
                physician_id,
                window_start,
                window_end,
            )
            if count < rule['minimum']:
                best_bonus = max(
                    best_bonus,
                    DEFAULT_NIGHT_MINIMUM_PRIORITY_BONUS * Decimal(rule['minimum'] - count),
                )
    return -best_bonus


def _night_recovery_conflict_pairs(instances, physicians, state, manual_pairs, contract_by_physician):
    report = _night_violation_report(
        instances,
        physicians,
        state,
        contract_by_physician,
    )
    pairs = []
    for violation in report['night_violations']:
        if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT':
            next_assignment = violation.get('next_assignment') or {}
            instance_id = next_assignment.get('shift_instance_id')
        elif violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK':
            next_block = violation.get('next_night_block_assignments') or []
            instance_id = next_block[0].get('shift_instance_id') if next_block else None
        else:
            continue
        physician_id = violation['physician_id']
        if not instance_id or (instance_id, physician_id) in manual_pairs:
            continue
        pairs.append((physician_id, instance_id))
    return list(dict.fromkeys(pairs))


def _night_candidate_delta(instances, physicians, state, contract_by_physician, physician_id, instance):
    if not instance.shift_template.night_shift:
        return Decimal('0')
    current_report = _night_violation_report(
        instances,
        physicians,
        state,
        contract_by_physician,
        include_internal_heuristics=True,
    )
    trial_state = _copy_state(state)
    _add_to_state(trial_state, instance.id, physician_id)
    projected_report = _night_violation_report(
        instances,
        physicians,
        trial_state,
        contract_by_physician,
        include_internal_heuristics=True,
    )
    return projected_report['score'] - current_report['score']


def _night_recovery_candidate_penalty(
    instances,
    physicians,
    state,
    contract_by_physician,
    physician_id,
    instance,
    *,
    assigned_night_instances=None,
):
    if instance.shift_template.night_shift:
        return Decimal('0')
    contract = contract_by_physician.get(physician_id)
    if contract is None:
        return Decimal('0')
    settings = _night_settings(contract)
    days_after = _configured_positive_int(settings, 'days_off_after_night_block')
    days_after_penalty = _configured_positive_penalty(
        settings,
        'days_off_after_night_block_penalty_weight',
        DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
    )
    if days_after is None:
        return Decimal('0')

    if assigned_night_instances is None:
        instances_by_id = {candidate.id: candidate for candidate in instances}
        night_instances = [
            instances_by_id[assigned_instance_id]
            for assigned_instance_id, physician_ids in state.items()
            if physician_id in physician_ids
            and assigned_instance_id in instances_by_id
            and instances_by_id[assigned_instance_id].shift_template.night_shift
        ]
    else:
        night_instances = list(assigned_night_instances)
    penalty = Decimal('0')
    for block in _night_blocks(night_instances):
        if days_after is not None:
            block_end = block[-1]
            if instance.start_datetime >= block_end.end_datetime:
                actual_days_off = _full_calendar_days_between(block_end.date, instance.date)
                if actual_days_off < days_after:
                    penalty += Decimal(days_after - actual_days_off) * days_after_penalty
    return penalty


def _is_weekend_designated(instance):
    """Use the Shift Builder selection as the only weekend definition."""
    day = getattr(instance, 'date', None)
    template = getattr(instance, 'shift_template', None)
    if day is None or template is None:
        return False
    return day.strftime('%A') in (getattr(template, 'weekend_days', None) or [])


def _weekend_anchor(day):
    """Group an administrator-designated Friday-through-Monday weekend."""
    return day - timedelta(days=(day.weekday() - 1) % 7)


def _weekend_cycle_start(day):
    """Backward-compatible name for the authoritative weekend anchor."""
    return _weekend_anchor(day)


def _published_weekend_lookback_days(contracts):
    """Return enough history to evaluate every configured weekend streak."""
    maximum_weeks = 1
    maximum_shift_streak = 1
    for contract in contracts.values():
        settings = (
            contract.weekend_settings
            if isinstance(getattr(contract, 'weekend_settings', None), dict)
            else {}
        )
        for key in ('min_consecutive_weekends', 'max_consecutive_weekends'):
            maximum_weeks = max(
                maximum_weeks,
                _configured_positive_int(settings, key) or 0,
            )
        for key in (
            'min_consecutive_weekend_shifts',
            'max_consecutive_weekend_shifts',
        ):
            maximum_shift_streak = max(
                maximum_shift_streak,
                _configured_positive_int(settings, key) or 0,
            )
    # One extra calendar week proves where a preceding streak begins. The
    # shift allowance covers nonstandard administrator-designated weekend days.
    return max(14, (maximum_weeks + 1) * 7, maximum_shift_streak + 7)


def _published_boundary_lookback_days(contracts):
    """Return the rule-driven history needed by cross-block sequence rules.

    Period volume rules remain scoped to the new block.  This horizon exists
    only so overlap, rest, and contiguous assignment rules can see far enough
    into the effective live schedule immediately before the block boundary.
    """
    maximum_days = _published_weekend_lookback_days(contracts)
    for contract in contracts.values():
        workload = (
            contract.workload_settings
            if isinstance(getattr(contract, 'workload_settings', None), dict)
            else {}
        )
        night = _night_settings(contract)
        rest_hours = _maximum_rest_hours(_minimum_rest_hours(contract))
        rest_days = int((rest_hours / Decimal('24')).to_integral_value(rounding=ROUND_CEILING))
        maximum_days = max(
            maximum_days,
            rest_days + 2,
            (_configured_positive_int(workload, 'max_days_in_row') or 0) + 2,
            (_configured_positive_int(night, 'min_consecutive_night_shifts') or 0) + 2,
            (_configured_positive_int(night, 'max_consecutive_night_shifts') or 0) + 2,
            (_configured_positive_int(night, 'days_off_after_night_block') or 0) + 2,
            (_configured_positive_int(night, 'days_off_before_next_night_shift') or 0) + 2,
        )
    return max(maximum_days, 14)


def _attach_published_boundary_context(version, instances, contracts):
    """Attach immutable assignments from the adjacent effective live block.

    Candidate scoring runs thousands of times, so the database lookup is done
    once and the resulting mapping is attached to the in-memory current-block
    instances. Prior assignments inform boundary safety and sequence scoring,
    but never enter optimizer state and therefore cannot be moved or deleted.
    Period totals (monthly/block workload, nights, and weekends) continue to
    count only assignments inside the new block.
    """
    context = defaultdict(list)
    boundary_date_range = None
    if not instances:
        return context

    previous_day = version.schedule_block.start_date - timedelta(days=1)
    previous_block = (
        ScheduleBlock.objects.filter(
            domain=version.domain,
            published_at__isnull=False,
            end_date=previous_day,
        )
        .order_by('-published_at', '-id')
        .first()
    )
    if previous_block is not None:
        boundary_date_range = (previous_block.start_date, previous_block.end_date)
        previous_versions = ScheduleVersion.objects.filter(
            schedule_block=previous_block,
            domain=version.domain,
        )
        previous_version = (
            previous_versions.filter(
                optimizer_runs__is_active=True,
                optimizer_runs__status=OptimizerRun.Status.COMPLETED,
            )
            .order_by('-version_number', '-id')
            .first()
            or previous_versions.order_by('-version_number', '-id').first()
        )
        if previous_version is not None:
            previous_run = previous_version.optimizer_runs.filter(
                is_active=True,
                status=OptimizerRun.Status.COMPLETED,
            ).order_by('-run_number').first()
            lookback_start = (
                version.schedule_block.start_date
                - timedelta(days=_published_boundary_lookback_days(contracts))
            )
            prior_assignments = (
                assignments_for_viewed_run(previous_version, previous_run)
                .filter(shift_instance__date__gte=lookback_start)
                .select_related('shift_instance__shift_template')
            )
            for assignment in prior_assignments:
                context[assignment.physician_id].append(assignment.shift_instance)

    frozen_context = {
        physician_id: tuple(sorted(
            prior_instances,
            key=lambda item: (item.date, item.id),
        ))
        for physician_id, prior_instances in context.items()
    }
    weekend_context = {
        physician_id: tuple(
            instance for instance in prior_instances
            if _is_weekend_designated(instance)
        )
        for physician_id, prior_instances in frozen_context.items()
    }
    for instance in instances:
        instance._published_boundary_context = frozen_context
        instance._published_weekend_context = weekend_context
        instance._published_boundary_date_range = boundary_date_range
    return frozen_context


def _attach_published_weekend_context(version, instances, contracts):
    """Backward-compatible entry point for the generalized boundary loader."""
    context = _attach_published_boundary_context(version, instances, contracts)
    return {
        physician_id: tuple(
            instance for instance in prior_instances
            if _is_weekend_designated(instance)
        )
        for physician_id, prior_instances in context.items()
    }


def _published_boundary_context(instances):
    return (
        getattr(instances[0], '_published_boundary_context', {})
        if instances else {}
    )


def _weekend_volume_report(instances, physicians, state, contracts, default_target=None, details=False):
    """Score every configured weekend rule at its documented scope.

    Volume rules are evaluated once per configured calendar month or schedule
    block.  Consecutive-weekend-shift rules are evaluated once per contiguous
    block of weekend-designated shift dates.  Consecutive-weekend rules are
    evaluated once per streak of Friday-through-Monday weekend anchors
    containing at least one explicitly weekend-designated assignment.
    """
    assigned = defaultdict(list)
    for instance in instances:
        if _is_weekend_designated(instance):
            for pid in state.get(instance.id, []):
                assigned[pid].append(instance)
    published_context = (
        getattr(instances[0], '_published_weekend_context', {})
        if instances else {}
    )
    boundary_context = _published_boundary_context(instances)
    current_instance_ids = {instance.id for instance in instances}
    schedule_block = (
        getattr(instances[0], 'schedule_block', None)
        if instances else None
    )
    block_start = (
        schedule_block.start_date
        if schedule_block is not None
        else min((instance.date for instance in instances), default=None)
    )
    prior_date_range = (
        getattr(instances[0], '_published_boundary_date_range', None)
        if instances else None
    )
    unknown_sunday_start_boundary = bool(
        block_start is not None
        and block_start.weekday() == 6
        and prior_date_range is None
    )
    if default_target is None:
        default_target = Decimal(sum(map(len, assigned.values()))) / len(physicians) if physicians else Decimal('0')
    score, violations = Decimal('0'), []
    windows = {}
    for physician in physicians:
        contract = contracts.get(physician.id)
        if contract is None:
            continue
        settings = contract.weekend_settings if isinstance(contract.weekend_settings, dict) else {}
        rules = [rule for rule in (settings.get('period_rules') or []) if isinstance(rule, dict)
                 and any(_decimal_or_none(rule.get(key)) is not None for key in ('min_volume', 'max_volume'))]
        for rule in rules:
            period = rule.get('period_type') or 'SCHEDULE_BLOCK'
            if period not in windows:
                windows[period] = _period_windows(instances, period)
            for start, end in windows[period]:
                shifts = [x for x in assigned[physician.id] if start <= x.date <= end]
                count = Decimal(len(shifts))
                for side, kind in (('min', 'WEEKEND_UNDER_MINIMUM'), ('max', 'WEEKEND_OVER_MAXIMUM')):
                    limit = _decimal_or_none(rule.get(f'{side}_volume'))
                    if limit is None:
                        continue
                    excess = max(limit - count if side == 'min' else count - limit, Decimal('0'))
                    weight = _positive_decimal_or_default(
                        rule.get(f'{side}_penalty_weight'), Decimal('0'),
                    )
                    penalty = excess * weight
                    score += penalty
                    if details and penalty:
                        violations.append({
                            'physician_id': physician.id, **_contract_rule_identity(contract),
                            'violation_type': kind, 'period_type': period,
                            'period_start': start.isoformat(), 'period_end': end.isoformat(),
                            'dates_involved': [x.date.isoformat() for x in shifts],
                            'shift_instance_ids': [x.id for x in shifts],
                            'configured_limit': float(limit), 'actual_value': float(count),
                            'penalty_weight': float(weight), 'penalty': float(penalty),
                            'explanation': f"Weekend shifts are {'below the minimum' if side == 'min' else 'above the maximum'} for {start} through {end}.",
                        })

        streak_assignments = [
            *published_context.get(physician.id, ()),
            *assigned[physician.id],
        ]
        weekend_blocks = []
        current_block = []
        previous_date = None
        for instance in sorted(
            streak_assignments,
            key=lambda item: (item.date, item.id),
        ):
            if (
                previous_date is None
                or instance.date == previous_date
                or instance.date == previous_date + timedelta(days=1)
            ):
                current_block.append(instance)
            else:
                weekend_blocks.append(current_block)
                current_block = [instance]
            previous_date = instance.date
        if current_block:
            weekend_blocks.append(current_block)

        for side, kind in (
            ('min', 'MIN_CONSECUTIVE_WEEKEND_SHIFTS'),
            ('max', 'MAX_CONSECUTIVE_WEEKEND_SHIFTS'),
        ):
            limit = _configured_positive_int(
                settings,
                f'{side}_consecutive_weekend_shifts',
            )
            weight = _configured_positive_penalty(
                settings,
                f'{side}_consecutive_weekend_shifts_penalty_weight',
                Decimal('0'),
            )
            if limit is None or weight <= 0:
                continue
            for block in weekend_blocks:
                # Prior published assignments are immutable context. A block
                # wholly outside the current schedule must not be rescored.
                if not any(
                    instance.id in current_instance_ids for instance in block
                ):
                    continue
                actual = len(block)
                if side == 'min':
                    deviation = max(limit - actual, 0)
                    # A Sunday-starting block sees only the final day of the
                    # preceding Friday-through-Sunday weekend. When there is
                    # no adjacent published schedule in this same domain, the
                    # earlier days are unknowable. Do not invent a short
                    # weekend-shift streak at that first-ever boundary.
                    if (
                        deviation
                        and unknown_sunday_start_boundary
                        and any(
                            instance.id in current_instance_ids
                            and instance.date == block_start
                            for instance in block
                        )
                    ):
                        deviation = 0
                else:
                    prior_count = sum(
                        instance.id not in current_instance_ids
                        for instance in block
                    )
                    deviation = max(
                        actual - limit - max(prior_count - limit, 0),
                        0,
                    )
                # Adjacent weekend-shift blocks are streak rules: each short
                # or long block is one violation, regardless of magnitude.
                penalty = weight if deviation else Decimal('0')
                score += penalty
                if details and penalty:
                    violations.append({
                        'physician_id': physician.id,
                        **_contract_rule_identity(contract),
                        'violation_type': kind,
                        'period_type': 'WEEKEND_BLOCK',
                        'period_start': block[0].date.isoformat(),
                        'period_end': block[-1].date.isoformat(),
                        'dates_involved': [instance.date.isoformat() for instance in block],
                        'shift_instance_ids': [instance.id for instance in block],
                        'configured_limit': limit,
                        'actual_value': actual,
                        'penalty_weight': float(weight),
                        'penalty': float(penalty),
                        'explanation': (
                            f"Weekend shift block has {actual} consecutive shift(s); "
                            f"the configured {'minimum' if side == 'min' else 'maximum'} is {limit}."
                        ),
                    })

        # A weekend is keyed by its Tuesday-starting seven-day frame so an
        # explicitly designated Friday, Saturday, Sunday, or Monday belongs
        # to the same weekend. Multiple assignments still count once.
        instances_by_weekend = defaultdict(list)
        for instance in streak_assignments:
            weekend_start = _weekend_anchor(instance.date)
            instances_by_weekend[weekend_start].append(instance)
        weekend_streaks = []
        current_streak = []
        previous_weekend = None
        for weekend_start in sorted(instances_by_weekend):
            if (
                previous_weekend is None
                or weekend_start == previous_weekend + timedelta(days=7)
            ):
                current_streak.append(weekend_start)
            else:
                weekend_streaks.append(current_streak)
                current_streak = [weekend_start]
            previous_weekend = weekend_start
        if current_streak:
            weekend_streaks.append(current_streak)

        for side, kind in (
            ('min', 'MIN_CONSECUTIVE_WEEKENDS'),
            ('max', 'MAX_CONSECUTIVE_WEEKENDS'),
        ):
            limit = _configured_positive_int(settings, f'{side}_consecutive_weekends')
            weight = _configured_positive_penalty(
                settings,
                f'{side}_consecutive_weekends_penalty_weight',
                Decimal('0'),
            )
            if limit is None or weight <= 0:
                continue
            for streak in weekend_streaks:
                if not any(
                    instance.id in current_instance_ids
                    for weekend_start in streak
                    for instance in instances_by_weekend[weekend_start]
                ):
                    continue
                actual = len(streak)
                if side == 'min':
                    deviation = max(limit - actual, 0)
                else:
                    prior_weekend_count = sum(
                        not any(
                            instance.id in current_instance_ids
                            for instance in instances_by_weekend[weekend_start]
                        )
                        for weekend_start in streak
                    )
                    deviation = max(
                        actual - limit
                        - max(prior_weekend_count - limit, 0),
                        0,
                    )
                # A short completed weekend streak is one violation. A long
                # streak remains cumulative: every additional weekend beyond
                # the maximum is a new violation.
                penalty = (
                    weight if side == 'min' and deviation
                    else Decimal(deviation) * weight
                )
                score += penalty
                if details and penalty:
                    streak_instances = sorted(
                        (
                            instance
                            for weekend_start in streak
                            for instance in instances_by_weekend[weekend_start]
                        ),
                        key=lambda item: (item.date, item.id),
                    )
                    violations.append({
                        'physician_id': physician.id,
                        **_contract_rule_identity(contract),
                        'violation_type': kind,
                        'period_type': 'WEEKEND_STREAK',
                        'period_start': streak[0].isoformat(),
                        'period_end': (streak[-1] + timedelta(days=6)).isoformat(),
                        'dates_involved': [
                            instance.date.isoformat() for instance in streak_instances
                        ],
                        'shift_instance_ids': [instance.id for instance in streak_instances],
                        'configured_limit': limit,
                        'actual_value': actual,
                        'penalty_weight': float(weight),
                        'penalty': float(penalty),
                        'explanation': (
                            f"Worked-weekend streak contains {actual} consecutive weekend(s); "
                            f"the configured {'minimum' if side == 'min' else 'maximum'} is {limit}."
                        ),
                    })

        friday_rule_enabled = bool(
            settings.get('block_friday_night_before_weekend_off')
        )
        friday_rule_weight = _configured_positive_penalty(
            settings,
            'block_friday_night_before_weekend_off_penalty_weight',
            Decimal('0'),
        )
        if friday_rule_enabled and friday_rule_weight > 0 and instances:
            schedule_block = getattr(instances[0], 'schedule_block', None)
            prior_date_range = getattr(
                instances[0], '_published_boundary_date_range', None,
            )
            block_start = (
                schedule_block.start_date if schedule_block is not None
                else min(instance.date for instance in instances)
            )
            block_end = (
                schedule_block.end_date if schedule_block is not None
                else max(instance.date for instance in instances)
            )
            assigned_instances = [
                *boundary_context.get(physician.id, ()),
                *[
                    instance
                    for instance in instances
                    if physician.id in state.get(instance.id, ())
                ],
            ]
            assigned_by_date = defaultdict(list)
            for instance in assigned_instances:
                assigned_by_date[instance.date].append(instance)
            for friday in sorted(
                day for day in assigned_by_date
                if day.weekday() == 4
            ):
                saturday = friday + timedelta(days=1)
                sunday = friday + timedelta(days=2)
                # Score a split weekend when at least one of its days belongs
                # to this build and every outside day is covered by the
                # adjacent effective live block.  This lets a Sunday-starting
                # block respond to Friday/Saturday history without guessing
                # about an unknown future schedule.
                if sunday < block_start or saturday > block_end:
                    continue
                weekend_dates = (saturday, sunday)
                if any(
                    not (
                        block_start <= day <= block_end
                        or (
                            prior_date_range is not None
                            and prior_date_range[0] <= day <= prior_date_range[1]
                        )
                    )
                    for day in weekend_dates
                ):
                    continue
                friday_nights = [
                    instance for instance in assigned_by_date[friday]
                    if getattr(instance.shift_template, 'night_shift', False)
                ]
                if not friday_nights:
                    continue
                weekend_assignments = [
                    instance
                    for day in (saturday, sunday)
                    for instance in assigned_by_date.get(day, ())
                    if day.strftime('%A') in (
                        instance.shift_template.weekend_days or []
                    )
                ]
                if weekend_assignments:
                    continue
                penalty = friday_rule_weight
                score += penalty
                if details:
                    violations.append({
                        'physician_id': physician.id,
                        **_contract_rule_identity(contract),
                        'violation_type': 'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF',
                        'period_type': 'WEEKEND',
                        'period_start': saturday.isoformat(),
                        'period_end': sunday.isoformat(),
                        'dates_involved': [friday.isoformat()],
                        'shift_instance_ids': [instance.id for instance in friday_nights],
                        'configured_limit': 'No Friday night before weekend off',
                        'actual_value': 'Friday night assigned; Saturday and Sunday off',
                        'penalty_weight': float(friday_rule_weight),
                        'penalty': float(penalty),
                        'explanation': (
                            'A Friday night shift was assigned immediately before a '
                            'complete Saturday-Sunday weekend off.'
                        ),
                    })
    return {'score': score, 'violations': violations}


def _weekend_repair_candidates(
    instances, physicians, state, manual_pairs, contract_by_physician,
):
    """Return movable assignments named by the authoritative weekend report.

    The report already applies each physician's contract settings and each
    shift template's administrator-selected weekend days.  Deriving repair
    targets from it prevents the search from inventing a Saturday/Sunday
    definition that differs from scoring.
    """
    report = _weekend_volume_report(
        instances, physicians, state, contract_by_physician, details=True,
    )
    targets = []
    seen = set()
    for violation in sorted(
        report.get('violations', ()),
        key=lambda row: (
            -Decimal(str(row.get('penalty', 0))),
            row.get('physician_id', 0),
            row.get('period_start') or '',
        ),
    ):
        physician_id = violation.get('physician_id')
        for instance_id in violation.get('shift_instance_ids') or ():
            pair = (physician_id, instance_id)
            if (
                physician_id in state.get(instance_id, ())
                and (instance_id, physician_id) not in manual_pairs
                and pair not in seen
            ):
                seen.add(pair)
                targets.append(pair)
    return targets


def _repair_weekend_support_swaps(
    *, instances, physicians, state, manual_pairs, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
    should_stop=lambda: False, candidate_limit=600, on_improvement=None,
):
    """Join or shorten configured weekend blocks without moving their anchor.

    A minimum-weekend violation is usually not repaired by moving the isolated
    assignment named by the violation: that merely creates another isolated
    assignment elsewhere.  Instead, retain the violating assignment as an
    anchor and exchange one of the physician's other movable assignments for a
    configured weekend shift next to the anchor.  The authoritative complete
    score remains the acceptance test, so this is safe for every combination
    of contract rules and administrator-selected weekend days.
    """
    current = _copy_state(state)
    current_scoring = _score_schedule(
        instances, physicians, current, targets, contract_by_physician,
        requests_by_physician_date, eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    instances_by_id = {instance.id: instance for instance in instances}
    locked_open_instance_ids = {
        instance.id for instance in instances if instance.is_locked_open
    }
    debug = {
        'attempts': 0, 'legal_candidates': 0, 'scored_candidates': 0,
        'accepts': [], 'rescans': 0, 'stopped_reason': 'candidates_exhausted',
    }

    weekend_date_counts_by_physician = {}

    def assigned_weekend_dates(physician_id, exclude_instance_id=None):
        date_counts = weekend_date_counts_by_physician.get(
            physician_id, Counter(),
        )
        excluded_date = None
        if exclude_instance_id is not None:
            excluded_instance = instances_by_id[exclude_instance_id]
            if (
                physician_id in current.get(exclude_instance_id, ())
                and _is_weekend_designated(excluded_instance)
            ):
                excluded_date = excluded_instance.date
        return {
            day
            for day, count in date_counts.items()
            if count - int(day == excluded_date) > 0
        }

    def joins_configured_weekend(day, existing_days):
        if any(abs((day - other_day).days) == 1 for other_day in existing_days):
            return True
        day_week = _weekend_anchor(day)
        return any(
            abs((day_week - (
                _weekend_anchor(other_day)
            )).days) == 7
            for other_day in existing_days
        )

    while not should_stop() and debug['attempts'] < candidate_limit:
        report = _weekend_volume_report(
            instances, physicians, current, contract_by_physician, details=True,
        )
        anchors = []
        seen = set()
        for violation in sorted(
            report.get('violations', ()),
            key=lambda row: -Decimal(str(row.get('penalty', 0))),
        ):
            physician_id = violation.get('physician_id')
            violation_type = violation.get('violation_type') or ''
            for instance_id in violation.get('shift_instance_ids') or ():
                anchor = (instance_id, physician_id, violation_type)
                if (
                    physician_id in current.get(instance_id, ())
                    and (instance_id, physician_id) not in manual_pairs
                    and anchor not in seen
                ):
                    seen.add(anchor)
                    anchors.append(anchor)
        if not anchors:
            debug['stopped_reason'] = 'no_weekend_targets'
            break

        debug['rescans'] += 1
        movable_pairs = _optimizer_pairs(current, manual_pairs)
        movable_by_physician = defaultdict(list)
        weekend_pairs_by_date = defaultdict(list)
        weekend_pairs_by_week = defaultdict(list)
        for pair in movable_pairs:
            movable_by_physician[pair[1]].append(pair)
            pair_instance = instances_by_id[pair[0]]
            if _is_weekend_designated(pair_instance):
                weekend_pairs_by_date[pair_instance.date].append(pair)
                week_start = pair_instance.date - timedelta(
                    days=pair_instance.date.weekday(),
                )
                weekend_pairs_by_week[week_start].append(pair)
        weekend_date_counts_by_physician = defaultdict(Counter)
        for instance_index, (
            assigned_instance_id, assigned_physician_ids,
        ) in enumerate(current.items()):
            if instance_index % 64 == 0 and should_stop():
                debug['stopped_reason'] = 'runtime_or_candidate_limit'
                break
            assigned_instance = instances_by_id[assigned_instance_id]
            if not _is_weekend_designated(assigned_instance):
                continue
            for assigned_physician_id in assigned_physician_ids:
                weekend_date_counts_by_physician[
                    assigned_physician_id
                ][assigned_instance.date] += 1
        if should_stop():
            debug['stopped_reason'] = 'runtime_or_candidate_limit'
            break

        source_rows = []
        for anchor_instance_id, physician_id, violation_type in anchors:
            if should_stop():
                debug['stopped_reason'] = 'runtime_or_candidate_limit'
                break
            anchor_pair = (anchor_instance_id, physician_id)
            support_pairs = [
                pair for pair in movable_by_physician[physician_id]
                if pair != anchor_pair
            ]
            support_pairs.sort(key=lambda pair: (
                0 if not _is_weekend_designated(instances_by_id[pair[0]]) else 1,
                abs((
                    instances_by_id[pair[0]].date
                    - instances_by_id[anchor_instance_id].date
                ).days),
                pair[0],
            ))
            support_pairs = support_pairs[:20]
            if (
                violation_type.startswith('MIN_')
                or violation_type == 'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF'
            ):
                sources = [*support_pairs, anchor_pair]
            else:
                sources = [anchor_pair, *support_pairs]
            source_rows.extend(
                (anchor_instance_id, violation_type, pair)
                for pair in sources
            )
        source_rows = list(dict.fromkeys(source_rows))

        accepted = False
        debug.setdefault('candidate_sources', 0)
        debug.setdefault('indexed_candidate_pairs', 0)
        for anchor_instance_id, violation_type, left_pair in source_rows:
            if (
                accepted or should_stop()
                or debug['attempts'] >= candidate_limit
            ):
                debug['stopped_reason'] = 'runtime_or_candidate_limit'
                break
            left_instance_id, left_physician_id = left_pair
            anchor_instance = instances_by_id[anchor_instance_id]
            left_instance = instances_by_id[left_instance_id]
            left_remaining = assigned_weekend_dates(
                left_physician_id, left_instance_id,
            )

            # Minimum-weekend repairs only need assignments on a handful of
            # dates adjacent to the reported anchor. Indexing those dates
            # prevents a large block from spending the entire adaptive slice
            # scanning and sorting every movable assignment before evaluating
            # even one candidate.
            if violation_type == 'MIN_CONSECUTIVE_WEEKEND_SHIFTS':
                candidate_pool = [
                    pair
                    for offset in (-1, 1)
                    for pair in weekend_pairs_by_date[
                        anchor_instance.date + timedelta(days=offset)
                    ]
                ]
            elif violation_type == 'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF':
                candidate_pool = [
                    pair
                    for offset in (-2, -1, 1, 2)
                    for pair in weekend_pairs_by_date[
                        anchor_instance.date + timedelta(days=offset)
                    ]
                ]
            elif violation_type == 'MIN_CONSECUTIVE_WEEKENDS':
                anchor_week = anchor_instance.date - timedelta(
                    days=anchor_instance.date.weekday(),
                )
                candidate_pool = [
                    pair
                    for offset in (-7, 7)
                    for pair in weekend_pairs_by_week[
                        anchor_week + timedelta(days=offset)
                    ]
                ]
            else:
                candidate_pool = movable_pairs

            # A physician may have more than one violation naming the same
            # assignment. Avoid duplicate work while preserving deterministic
            # ordering for reproducible seeded runs.
            candidate_pool = list(dict.fromkeys(candidate_pool))
            debug['candidate_sources'] += 1
            debug['indexed_candidate_pairs'] += len(candidate_pool)
            candidates = []
            for candidate_index, (
                right_instance_id, right_physician_id,
            ) in enumerate(candidate_pool):
                if candidate_index % 64 == 0 and should_stop():
                    debug['stopped_reason'] = 'runtime_or_candidate_limit'
                    break
                if (
                    right_instance_id == left_instance_id
                    or right_physician_id == left_physician_id
                ):
                    continue
                right_instance = instances_by_id[right_instance_id]
                day_delta = abs((right_instance.date - anchor_instance.date).days)
                if (
                    violation_type == 'MIN_CONSECUTIVE_WEEKEND_SHIFTS'
                    and (
                        not _is_weekend_designated(right_instance)
                        or day_delta != 1
                    )
                ):
                    continue
                if (
                    violation_type == 'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF'
                    and (
                        not _is_weekend_designated(right_instance)
                        or day_delta not in {1, 2}
                    )
                ):
                    continue
                if (
                    violation_type == 'MIN_CONSECUTIVE_WEEKENDS'
                    and (
                        not _is_weekend_designated(right_instance)
                        or abs((
                            _weekend_anchor(right_instance.date)
                            - (
                                _weekend_anchor(anchor_instance.date)
                            )
                        ).days) != 7
                    )
                ):
                    continue
                right_remaining = assigned_weekend_dates(
                    right_physician_id, right_instance_id,
                )
                right_joins_left = (
                    _is_weekend_designated(right_instance)
                    and joins_configured_weekend(
                        right_instance.date,
                        left_remaining | {anchor_instance.date},
                    )
                )
                left_joins_right = (
                    _is_weekend_designated(left_instance)
                    and joins_configured_weekend(
                        left_instance.date, right_remaining,
                    )
                )
                candidates.append((
                    (
                        -(int(right_joins_left) + int(left_joins_right)),
                        0 if day_delta == 1 else 1,
                        0 if right_joins_left else 1,
                        0 if _is_weekend_designated(right_instance) else 1,
                        abs(_shift_hours(right_instance) - _shift_hours(left_instance)),
                        day_delta, right_physician_id, right_instance_id,
                    ),
                    (right_instance_id, right_physician_id),
                ))
            if should_stop():
                break
            # Evaluate immediately rather than first materializing candidates
            # for every source. A small batch per source preserves breadth and
            # guarantees real score evaluations inside short adaptive slices.
            source_candidate_limit = min(
                8, candidate_limit - debug['attempts'],
            )
            for _priority, right_pair in nsmallest(
                source_candidate_limit, candidates, key=lambda row: row[0],
            ):
                if should_stop() or debug['attempts'] >= candidate_limit:
                    debug['stopped_reason'] = 'runtime_or_candidate_limit'
                    break
                debug['attempts'] += 1
                result = evaluate_plateau_pairwise_swap(
                    instances=instances, physicians=physicians, state=current,
                    instances_by_id=instances_by_id, manual_pairs=manual_pairs,
                    locked_open_instance_ids=locked_open_instance_ids,
                    targets=targets,
                    contract_by_physician=contract_by_physician,
                    requests_by_physician_date=requests_by_physician_date,
                    eligible_facilities_by_physician=eligible_facilities_by_physician,
                    minimum_rest_by_physician=minimum_rest_by_physician,
                    current_score=current_scoring['score'],
                    left_instance_id=left_pair[0],
                    left_physician_id=left_pair[1],
                    right_instance_id=right_pair[0],
                    right_physician_id=right_pair[1],
                )
                if not result.get('legal'):
                    continue
                debug['legal_candidates'] += 1
                if result.get('scoring') is not None:
                    debug['scored_candidates'] += 1
                if not result.get('improving'):
                    continue
                before = current_scoring['score']
                current = result['state']
                current_scoring = result['scoring']
                accepted = True
                detail = {
                    'weekend_anchor_shift_instance_id': anchor_instance_id,
                    'weekend_violation_type': violation_type,
                    'left_shift_instance_id': left_pair[0],
                    'left_physician_id': left_pair[1],
                    'right_shift_instance_id': right_pair[0],
                    'right_physician_id': right_pair[1],
                    'score_before': float(before),
                    'score_after': float(current_scoring['score']),
                }
                debug['accepts'].append(detail)
                if on_improvement:
                    on_improvement(current, current_scoring)
                break
        if not accepted:
            break
    return current, current_scoring, debug


def _repair_weekend_support_cycles(
    *, instances, physicians, state, manual_pairs, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
    should_stop=lambda: False, candidate_limit=250, on_improvement=None,
):
    """Repair weekend blocks with a bounded three-person assignment cycle.

    A direct swap can be blocked when the physician receiving the displaced
    weekday shift cannot work it, even though a third physician can. This
    operator preserves every physician's assignment count while rotating the
    three shifts. It is intentionally activated only after a complete ordinary
    repair epoch fails to improve the global best.
    """
    current = _copy_state(state)
    current_scoring = _score_schedule(
        instances, physicians, current, targets, contract_by_physician,
        requests_by_physician_date, eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    instances_by_id = {instance.id: instance for instance in instances}
    locked_open_instance_ids = {
        instance.id for instance in instances if instance.is_locked_open
    }
    debug = {
        'attempts': 0, 'legal_candidates': 0, 'scored_candidates': 0,
        'accepts': [], 'rescans': 0, 'stopped_reason': 'candidates_exhausted',
    }

    while not should_stop() and debug['attempts'] < candidate_limit:
        report = _weekend_volume_report(
            instances, physicians, current, contract_by_physician, details=True,
        )
        anchors = []
        seen_anchors = set()
        for violation in sorted(
            report.get('violations', ()),
            key=lambda row: -Decimal(str(row.get('penalty', 0))),
        ):
            violation_type = violation.get('violation_type') or ''
            if violation_type not in {
                'MIN_CONSECUTIVE_WEEKEND_SHIFTS',
                'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF',
            }:
                continue
            physician_id = violation.get('physician_id')
            for instance_id in violation.get('shift_instance_ids') or ():
                anchor = (instance_id, physician_id, violation_type)
                if (
                    physician_id in current.get(instance_id, ())
                    and anchor not in seen_anchors
                ):
                    seen_anchors.add(anchor)
                    anchors.append(anchor)
        if not anchors:
            debug['stopped_reason'] = 'no_weekend_targets'
            break

        debug['rescans'] += 1
        movable_pairs = _optimizer_pairs(current, manual_pairs)
        movable_by_physician = defaultdict(list)
        weekend_pairs_by_date = defaultdict(list)
        for pair in movable_pairs:
            movable_by_physician[pair[1]].append(pair)
            pair_instance = instances_by_id[pair[0]]
            if _is_weekend_designated(pair_instance):
                weekend_pairs_by_date[pair_instance.date].append(pair)

        accepted = False
        for anchor_instance_id, anchor_physician_id, violation_type in anchors[:16]:
            if should_stop() or debug['attempts'] >= candidate_limit:
                break
            anchor_instance = instances_by_id[anchor_instance_id]
            offsets = (
                (-1, 1)
                if violation_type == 'MIN_CONSECUTIVE_WEEKEND_SHIFTS'
                else (-2, -1, 1, 2)
            )
            adjacent_pairs = list(dict.fromkeys(
                pair
                for offset in offsets
                for pair in weekend_pairs_by_date[
                    anchor_instance.date + timedelta(days=offset)
                ]
                if pair[1] != anchor_physician_id
            ))
            adjacent_pairs = nsmallest(
                6,
                adjacent_pairs,
                key=lambda pair: (
                    abs((instances_by_id[pair[0]].date - anchor_instance.date).days),
                    abs(_shift_hours(instances_by_id[pair[0]]) - _shift_hours(anchor_instance)),
                    pair,
                ),
            )
            support_pairs = nsmallest(
                8,
                (
                    pair for pair in movable_by_physician[anchor_physician_id]
                    if pair[0] != anchor_instance_id
                ),
                key=lambda pair: (
                    0 if not _is_weekend_designated(instances_by_id[pair[0]]) else 1,
                    abs((instances_by_id[pair[0]].date - anchor_instance.date).days),
                    pair[0],
                ),
            )
            for adjacent_pair in adjacent_pairs:
                adjacent_owner = adjacent_pair[1]
                for support_pair in support_pairs:
                    support_instance = instances_by_id[support_pair[0]]
                    bridge_pairs = nsmallest(
                        10,
                        (
                            pair for pair in movable_pairs
                            if pair[0] not in {
                                adjacent_pair[0], support_pair[0], anchor_instance_id,
                            }
                            and pair[1] not in {
                                anchor_physician_id, adjacent_owner,
                            }
                        ),
                        key=lambda pair: (
                            abs(
                                _shift_hours(instances_by_id[pair[0]])
                                - _shift_hours(support_instance)
                            ),
                            abs((
                                instances_by_id[pair[0]].date
                                - support_instance.date
                            ).days),
                            pair,
                        ),
                    )
                    for bridge_pair in bridge_pairs:
                        if should_stop() or debug['attempts'] >= candidate_limit:
                            break
                        debug['attempts'] += 1
                        result = evaluate_plateau_three_way_rotation(
                            instances=instances, physicians=physicians,
                            state=current, instances_by_id=instances_by_id,
                            manual_pairs=manual_pairs,
                            locked_open_instance_ids=locked_open_instance_ids,
                            targets=targets,
                            contract_by_physician=contract_by_physician,
                            requests_by_physician_date=requests_by_physician_date,
                            eligible_facilities_by_physician=eligible_facilities_by_physician,
                            minimum_rest_by_physician=minimum_rest_by_physician,
                            current_score=current_scoring['score'],
                            assignment_pairs=(
                                adjacent_pair, support_pair, bridge_pair,
                            ),
                            new_physician_ids=(
                                anchor_physician_id,
                                bridge_pair[1],
                                adjacent_owner,
                            ),
                        )
                        if not result.get('legal'):
                            continue
                        debug['legal_candidates'] += 1
                        if result.get('scoring') is not None:
                            debug['scored_candidates'] += 1
                        if not result.get('improving'):
                            continue
                        before = current_scoring['score']
                        current = result['state']
                        current_scoring = result['scoring']
                        accepted = True
                        debug['accepts'].append({
                            'weekend_anchor_shift_instance_id': anchor_instance_id,
                            'weekend_violation_type': violation_type,
                            'assignment_pairs': [list(pair) for pair in (
                                adjacent_pair, support_pair, bridge_pair,
                            )],
                            'score_before': float(before),
                            'score_after': float(current_scoring['score']),
                        })
                        if on_improvement:
                            on_improvement(current, current_scoring)
                        break
                    if accepted or should_stop() or debug['attempts'] >= candidate_limit:
                        break
                if accepted or should_stop() or debug['attempts'] >= candidate_limit:
                    break
            if accepted:
                break
        if not accepted:
            if should_stop():
                debug['stopped_reason'] = 'runtime_or_candidate_limit'
            elif debug['attempts'] >= candidate_limit:
                debug['stopped_reason'] = 'candidate_budget'
            break
    return current, current_scoring, debug


def _weekend_support_cycle_candidates(
    instances, physicians, state, manual_pairs, contract_by_physician,
    candidate_limit=250,
):
    """Return V1's bounded weekend three-way repair neighborhood."""
    instances_by_id = {instance.id: instance for instance in instances}
    report = _weekend_volume_report(
        instances, physicians, state, contract_by_physician, details=True,
    )
    anchors = []
    seen_anchors = set()
    for violation in sorted(
        report.get('violations', ()),
        key=lambda row: -Decimal(str(row.get('penalty', 0))),
    ):
        violation_type = violation.get('violation_type') or ''
        if violation_type not in {
            'MIN_CONSECUTIVE_WEEKEND_SHIFTS',
            'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF',
        }:
            continue
        physician_id = violation.get('physician_id')
        for instance_id in violation.get('shift_instance_ids') or ():
            anchor = (instance_id, physician_id, violation_type)
            if (
                physician_id in state.get(instance_id, ())
                and anchor not in seen_anchors
            ):
                seen_anchors.add(anchor)
                anchors.append(anchor)

    movable_pairs = _optimizer_pairs(state, manual_pairs)
    movable_by_physician = defaultdict(list)
    weekend_pairs_by_date = defaultdict(list)
    for pair in movable_pairs:
        movable_by_physician[pair[1]].append(pair)
        if _is_weekend_designated(instances_by_id[pair[0]]):
            weekend_pairs_by_date[instances_by_id[pair[0]].date].append(pair)

    # Build a small candidate group for every reported anchor, then interleave
    # the groups.  The previous depth-first enumeration could consume the
    # entire global budget on the first isolated weekend assignment.  In a
    # schedule with many weekend violations, later physicians therefore never
    # received the targeted Sat/Sun pairing repair at all.
    candidates_by_anchor = []
    per_anchor_limit = min(max(int(candidate_limit), 0), 16)
    for anchor_instance_id, anchor_physician_id, violation_type in anchors[
        :max(int(candidate_limit), 0)
    ]:
        anchor_instance = instances_by_id[anchor_instance_id]
        offsets = (
            (-1, 1)
            if violation_type == 'MIN_CONSECUTIVE_WEEKEND_SHIFTS'
            else (-2, -1, 1, 2)
        )
        adjacent_pairs = nsmallest(
            6,
            dict.fromkeys(
                pair
                for offset in offsets
                for pair in weekend_pairs_by_date[
                    anchor_instance.date + timedelta(days=offset)
                ]
                if pair[1] != anchor_physician_id
            ),
            key=lambda pair: (
                abs((instances_by_id[pair[0]].date - anchor_instance.date).days),
                abs(
                    _shift_hours(instances_by_id[pair[0]])
                    - _shift_hours(anchor_instance)
                ),
                pair,
            ),
        )
        support_pairs = nsmallest(
            8,
            (
                pair for pair in movable_by_physician[anchor_physician_id]
                if pair[0] != anchor_instance_id
            ),
            key=lambda pair: (
                0 if not _is_weekend_designated(
                    instances_by_id[pair[0]]
                ) else 1,
                abs((instances_by_id[pair[0]].date - anchor_instance.date).days),
                pair[0],
            ),
        )
        anchor_candidates = []
        for adjacent_pair in adjacent_pairs:
            adjacent_owner = adjacent_pair[1]
            for support_pair in support_pairs:
                support_instance = instances_by_id[support_pair[0]]
                bridge_pairs = nsmallest(
                    10,
                    (
                        pair for pair in movable_pairs
                        if pair[0] not in {
                            adjacent_pair[0], support_pair[0],
                            anchor_instance_id,
                        }
                        and pair[1] not in {
                            anchor_physician_id, adjacent_owner,
                        }
                    ),
                    key=lambda pair: (
                        abs(
                            _shift_hours(instances_by_id[pair[0]])
                            - _shift_hours(support_instance)
                        ),
                        abs((
                            instances_by_id[pair[0]].date
                            - support_instance.date
                        ).days),
                        pair,
                    ),
                )
                for bridge_pair in bridge_pairs:
                    anchor_candidates.append({
                        'source': 'weekend_cycle',
                        'anchor_instance_id': anchor_instance_id,
                        'violation_type': violation_type,
                        'assignment_pairs': (
                            adjacent_pair, support_pair, bridge_pair,
                        ),
                        'new_physician_ids': (
                            anchor_physician_id,
                            bridge_pair[1],
                            adjacent_owner,
                        ),
                    })
                    if len(anchor_candidates) >= per_anchor_limit:
                        break
                if len(anchor_candidates) >= per_anchor_limit:
                    break
            if len(anchor_candidates) >= per_anchor_limit:
                break
        if anchor_candidates:
            candidates_by_anchor.append(anchor_candidates)

    candidates = []
    depth = 0
    while len(candidates) < max(int(candidate_limit), 0):
        added = False
        for anchor_candidates in candidates_by_anchor:
            if depth >= len(anchor_candidates):
                continue
            candidates.append(anchor_candidates[depth])
            added = True
            if len(candidates) >= max(int(candidate_limit), 0):
                return candidates
        if not added:
            break
        depth += 1
    return candidates


def _adjacent_date_streaks(dates):
    ordered_dates = sorted(set(dates))
    if not ordered_dates:
        return []
    streaks = []
    streak = [ordered_dates[0]]
    for current_date in ordered_dates[1:]:
        if current_date == streak[-1] + timedelta(days=1):
            streak.append(current_date)
        else:
            streaks.append(streak)
            streak = [current_date]
    streaks.append(streak)
    return streaks


def _shift_period_report(instances, physicians, state, contracts, details=False):
    """Score contract shift-group and Facility rules in configured windows."""
    assigned_by_physician = defaultdict(list)
    for instance in instances:
        for physician_id in state.get(instance.id, ()):
            assigned_by_physician[physician_id].append(instance)

    score = Decimal('0')
    violations = []
    windows = {}
    for physician in physicians:
        contract = contracts.get(physician.id)
        if contract is None:
            continue
        group_specs = []
        raw_settings = getattr(contract, 'shift_settings', {})
        settings = raw_settings if isinstance(raw_settings, dict) else {}
        for group_index, group in enumerate(settings.get('rules') or []):
            if not isinstance(group, dict):
                continue
            template_ids = {
                int(template_id)
                for template_id in (group.get('shift_template_ids') or [])
                if str(template_id).isdigit()
            }
            if not template_ids:
                continue
            group_specs.append({
                'group': group,
                'group_label': group.get('label') or f'Shift rule group {group_index + 1}',
                'rule_area': 'Shifts',
                'violation_prefix': 'SHIFT_GROUP',
                'template_ids': template_ids,
                'facility_id': None,
            })

        raw_facility_settings = getattr(contract, 'facility_settings', {})
        facility_settings = (
            raw_facility_settings
            if isinstance(raw_facility_settings, dict) else {}
        )
        facility_groups = facility_settings.get('rules') or []
        facilities_relation = getattr(contract, 'facilities', None)
        facility_names = (
            {facility.id: facility.name for facility in facilities_relation.all()}
            if details and facility_groups and facilities_relation is not None
            else {}
        )
        for group in facility_groups:
            if not isinstance(group, dict):
                continue
            try:
                facility_id = int(group.get('facility_id') or 0)
            except (TypeError, ValueError):
                continue
            group_specs.append({
                'group': group,
                'group_label': (
                    facility_names.get(facility_id)
                    or group.get('label')
                    or f'Facility {facility_id}'
                ),
                'rule_area': 'Facilities',
                'violation_prefix': 'FACILITY_RULE',
                'template_ids': set(),
                'facility_id': facility_id,
            })

        for group_spec in group_specs:
            group = group_spec['group']
            group_label = group_spec['group_label']
            for rule in group.get('period_rules') or []:
                if not isinstance(rule, dict):
                    continue
                minimum = _decimal_or_none(rule.get('min_value'))
                maximum = _decimal_or_none(rule.get('max_value'))
                if minimum is None and maximum is None:
                    continue
                period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
                if period_type not in {'WEEK', 'MONTH', 'SCHEDULE_BLOCK'}:
                    period_type = 'SCHEDULE_BLOCK'
                if period_type not in windows:
                    windows[period_type] = _period_windows(instances, period_type)
                units = 'SHIFTS' if rule.get('units') == 'SHIFTS' else 'HOURS'
                normalized = {
                    'period_type': period_type,
                    'units': units,
                    'min_value': minimum,
                    'max_value': maximum,
                    'min_penalty_weight': _positive_decimal_or_default(
                        rule.get('min_penalty_weight'), Decimal('0'),
                    ),
                    'max_penalty_weight': _positive_decimal_or_default(
                        rule.get('max_penalty_weight'), Decimal('0'),
                    ),
                }
                for window_start, window_end in windows[period_type]:
                    effective = _effective_workload_rule(
                        normalized, window_start, window_end,
                    )
                    matching = [
                        instance
                        for instance in assigned_by_physician[physician.id]
                        if (
                            instance.facility_id == group_spec['facility_id']
                            if group_spec['facility_id'] is not None
                            else instance.shift_template_id in group_spec['template_ids']
                        )
                        and window_start <= instance.date <= window_end
                    ]
                    actual = (
                        Decimal(len(matching))
                        if units == 'SHIFTS'
                        else sum((_shift_hours(instance) for instance in matching), Decimal('0'))
                    )
                    for side, kind in (
                        ('min', f"{group_spec['violation_prefix']}_UNDER_MINIMUM"),
                        ('max', f"{group_spec['violation_prefix']}_OVER_MAXIMUM"),
                    ):
                        limit = effective[f'{side}_value']
                        if limit is None:
                            continue
                        deviation = max(
                            limit - actual if side == 'min' else actual - limit,
                            Decimal('0'),
                        )
                        weight = effective[f'{side}_penalty_weight']
                        penalty = deviation * weight
                        score += penalty
                        if details and penalty:
                            violations.append({
                                'physician_id': physician.id,
                                **_contract_rule_identity(contract),
                                'violation_type': kind,
                                'period_type': period_type,
                                'period_start': window_start.isoformat(),
                                'period_end': window_end.isoformat(),
                                'dates_involved': [
                                    instance.date.isoformat() for instance in matching
                                ],
                                'shift_instance_ids': [instance.id for instance in matching],
                                'shift_template_ids': sorted(group_spec['template_ids']),
                                'facility_id': group_spec['facility_id'],
                                'shift_rule_label': group_label,
                                'rule_area': group_spec['rule_area'],
                                'configured_limit': float(limit),
                                'actual_value': float(actual),
                                'units': units,
                                'penalty_weight': float(weight),
                                'penalty': float(penalty),
                                'proration': effective['proration'],
                                'explanation': (
                                    f"{group_label} {units.lower()} are "
                                    f"{'below the minimum' if side == 'min' else 'above the maximum'} "
                                    f"for {window_start} through {window_end}."
                                ),
                            })
            max_same_shifts = _decimal_or_none(
                group.get('max_same_shifts_in_row')
            )
            same_shift_penalty = _decimal_or_none(
                group.get('max_same_shifts_in_row_penalty_weight')
            )
            if (
                group_spec['rule_area'] == 'Shifts'
                and max_same_shifts is not None
                and max_same_shifts > 0
                and same_shift_penalty is not None
                and same_shift_penalty > 0
            ):
                maximum = int(max_same_shifts)
                matching_by_date = defaultdict(list)
                for instance in assigned_by_physician[physician.id]:
                    if instance.shift_template_id in group_spec['template_ids']:
                        matching_by_date[instance.date].append(instance)
                for streak_dates in _adjacent_date_streaks(matching_by_date):
                    if len(streak_dates) <= maximum:
                        continue
                    penalty = same_shift_penalty
                    score += penalty
                    if details:
                        matching = [
                            instance
                            for streak_date in streak_dates
                            for instance in matching_by_date[streak_date]
                        ]
                        violations.append({
                            'physician_id': physician.id,
                            **_contract_rule_identity(contract),
                            'violation_type': 'SHIFT_GROUP_SAME_SHIFT_STREAK',
                            'period_type': 'ADJACENT_DAYS',
                            'period_start': streak_dates[0].isoformat(),
                            'period_end': streak_dates[-1].isoformat(),
                            'dates_involved': [
                                streak_date.isoformat()
                                for streak_date in streak_dates
                            ],
                            'shift_instance_ids': [
                                instance.id for instance in matching
                            ],
                            'shift_template_ids': sorted(
                                group_spec['template_ids']
                            ),
                            'facility_id': None,
                            'shift_rule_label': group_label,
                            'rule_area': 'Shifts',
                            'configured_limit': maximum,
                            'actual_value': len(streak_dates),
                            'units': 'DAYS',
                            'penalty_weight': float(same_shift_penalty),
                            'penalty': float(penalty),
                            'proration': 1.0,
                            'explanation': (
                                f'{group_label} shifts occur on '
                                f'{len(streak_dates)} adjacent days; the '
                                f'maximum is {maximum}.'
                            ),
                        })
    return {'score': score, 'violations': violations}


def _template_occurrence_positions(instances):
    positions = {}
    for shift_template_id, template_instances in _instances_by_template(instances).items():
        for index, instance in enumerate(template_instances):
            positions[instance.id] = (shift_template_id, index)
    return positions


def _instances_by_template(instances):
    grouped = defaultdict(list)
    for instance in instances:
        grouped[instance.shift_template_id].append(instance)
    return {
        shift_template_id: sorted(
            template_instances,
            key=lambda item: (item.date, item.start_datetime, item.id),
        )
        for shift_template_id, template_instances in grouped.items()
    }


def _same_shift_streak_score(occurrence_indexes, max_streak, penalty):
    if not occurrence_indexes:
        return Decimal('0'), []
    score = Decimal('0')
    streaks = []
    streak = [occurrence_indexes[0]]
    previous_index = occurrence_indexes[0]
    for occurrence_index in occurrence_indexes[1:]:
        if occurrence_index == previous_index:
            continue
        if occurrence_index == previous_index + 1:
            streak.append(occurrence_index)
        else:
            if len(streak) > max_streak:
                excess = len(streak) - max_streak
                score += penalty
                streaks.append((list(streak), excess))
            streak = [occurrence_index]
        previous_index = occurrence_index
    if len(streak) > max_streak:
        excess = len(streak) - max_streak
        score += penalty
        streaks.append((list(streak), excess))
    return score, streaks


def _same_shift_violation_report(instances, physicians, state, contract_by_physician):
    physicians_by_id = {physician.id: physician for physician in physicians}
    instances_by_template = _instances_by_template(instances)
    occurrence_positions = {
        instance.id: (shift_template_id, index)
        for shift_template_id, template_instances in instances_by_template.items()
        for index, instance in enumerate(template_instances)
    }
    occurrence_indexes_by_physician_template = defaultdict(list)
    for instance_id, physician_ids in state.items():
        if instance_id not in occurrence_positions:
            continue
        shift_template_id, occurrence_index = occurrence_positions[instance_id]
        for physician_id in physician_ids:
            occurrence_indexes_by_physician_template[
                (physician_id, shift_template_id)
            ].append(occurrence_index)

    score = Decimal('0')
    violations = []
    for (physician_id, shift_template_id), occurrence_indexes in occurrence_indexes_by_physician_template.items():
        contract = contract_by_physician.get(physician_id)
        if contract is None:
            continue
        same_shift_rule = _same_shift_rule(contract)
        if same_shift_rule is None:
            continue
        max_streak, penalty = same_shift_rule
        streak_score, streaks = _same_shift_streak_score(
            sorted(occurrence_indexes),
            max_streak,
            penalty,
        )
        score += streak_score
        template_instances = instances_by_template[shift_template_id]
        physician = physicians_by_id.get(physician_id)
        for streak_indexes, excess_count in streaks:
            streak_instances = [
                template_instances[index]
                for index in streak_indexes
                if index < len(template_instances)
            ]
            if not streak_instances:
                continue
            violations.append(
                {
                    'physician_id': physician_id,
                    'physician': _physician_display_name(physician) if physician else str(physician_id),
                    'shift_template_id': shift_template_id,
                    'shift_template': streak_instances[0].shift_template.generated_name(),
                    'shift_instance_ids': [
                        instance.id
                        for instance in streak_instances
                    ],
                    'dates_involved': [
                        instance.date.isoformat()
                        for instance in streak_instances
                    ],
                    'excess_count': excess_count,
                    'configured_limit': max_streak,
                    'actual_value': len(streak_instances),
                    'penalty_weight': float(penalty),
                    'penalty': float(penalty),
                }
            )
    return score, violations


def _same_shift_candidate_delta(instances, physicians, state, contract_by_physician, physician_id, instance):
    contract = contract_by_physician.get(physician_id)
    if contract is None:
        return Decimal('0')
    positions = _template_occurrence_positions(instances)
    current_position = positions.get(instance.id)
    if current_position is None:
        return Decimal('0')
    shift_template_id, occurrence_index = current_position
    current_indexes = []
    for existing_instance_id, physician_ids in state.items():
        if physician_id not in physician_ids:
            continue
        existing_position = positions.get(existing_instance_id)
        if existing_position is None:
            continue
        existing_template_id, existing_occurrence_index = existing_position
        if existing_template_id == shift_template_id:
            current_indexes.append(existing_occurrence_index)
    same_shift_rule = _same_shift_rule(contract)
    if same_shift_rule is None:
        return Decimal('0')
    max_streak, penalty = same_shift_rule
    current_score, _streaks = _same_shift_streak_score(
        sorted(current_indexes),
        max_streak,
        penalty,
    )
    projected_score, _streaks = _same_shift_streak_score(
        sorted(current_indexes + [occurrence_index]),
        max_streak,
        penalty,
    )
    return projected_score - current_score


def _same_shift_candidate_delta_from_indexes(
    contract, positions, indexes_by_physician_template, physician_id, instance,
):
    """Calculate same-shift delta without rebuilding occurrence positions or assignment history."""
    current_position = positions.get(instance.id)
    if contract is None or current_position is None:
        return Decimal('0')
    shift_template_id, occurrence_index = current_position
    current_indexes = indexes_by_physician_template.get(
        (physician_id, shift_template_id),
        [],
    )
    same_shift_rule = _same_shift_rule(contract)
    if same_shift_rule is None:
        return Decimal('0')
    max_streak, penalty = same_shift_rule
    current_score, _streaks = _same_shift_streak_score(
        sorted(current_indexes), max_streak, penalty,
    )
    projected_score, _streaks = _same_shift_streak_score(
        sorted([*current_indexes, occurrence_index]), max_streak, penalty,
    )
    return projected_score - current_score


def _proportionality_measure(
    actual_counts, opportunity_counts, weight, *, include_context=True,
):
    """Return the raw score and block-specific normalization context.

    The floor is the best distribution possible with the physician's whole
    number of assignments, ignoring date-level scheduling constraints. The
    neutral baseline is the expected score if those assignments followed the
    eligible opportunity shares independently. The optimizer uses that
    baseline to compare facility and time-of-day imbalance on compatible
    scales while leaving both raw scores unchanged for reporting.
    """
    assigned_total_int = int(sum(actual_counts.values()))
    opportunity_total_int = int(sum(opportunity_counts.values()))
    if assigned_total_int <= 0 or opportunity_total_int <= 0:
        return {
            'score': Decimal('0'),
            'theoretical_floor': Decimal('0'),
            'neutral_baseline': Decimal('0'),
        }

    assigned_total = Decimal(assigned_total_int)
    opportunity_total = Decimal(opportunity_total_int)
    if not include_context:
        squared_deviation = Decimal('0')
        for category in set(actual_counts) | set(opportunity_counts):
            expected = (
                assigned_total
                * Decimal(opportunity_counts.get(category, 0))
                / opportunity_total
            )
            deviation = Decimal(actual_counts.get(category, 0)) - expected
            squared_deviation += deviation * deviation
        opportunity_shares = (
            Decimal(count) / opportunity_total
            for count in opportunity_counts.values()
            if int(count) > 0
        )
        return {
            'score': weight * squared_deviation / assigned_total,
            'theoretical_floor': Decimal('0'),
            'neutral_baseline': weight * (
                Decimal('1') - sum(
                    (share * share for share in opportunity_shares),
                    Decimal('0'),
                )
            ),
        }

    categories = [
        category
        for category, count in opportunity_counts.items()
        if int(count) > 0
    ]
    expected_by_category = {
        category: (
            assigned_total
            * Decimal(opportunity_counts.get(category, 0))
            / opportunity_total
        )
        for category in categories
    }

    squared_deviation = Decimal('0')
    for category in set(actual_counts) | set(opportunity_counts):
        expected = expected_by_category.get(category, Decimal('0'))
        deviation = Decimal(actual_counts.get(category, 0)) - expected
        squared_deviation += deviation * deviation

    score = weight * squared_deviation / assigned_total

    # Convex integer allocation: floor each fractional expectation, then give
    # the remaining assignments to the largest fractional remainders.
    categories = sorted(categories, key=str)
    ideal_integer_counts = {
        category: int(expected.to_integral_value(rounding=ROUND_FLOOR))
        for category, expected in expected_by_category.items()
    }
    remaining = assigned_total_int - sum(ideal_integer_counts.values())
    remainder_order = sorted(
        categories,
        key=lambda category: (
            -(
                expected_by_category[category]
                - Decimal(ideal_integer_counts[category])
            ),
            str(category),
        ),
    )
    for category in remainder_order[:remaining]:
        ideal_integer_counts[category] += 1
    floor_squared_deviation = sum(
        (
            (Decimal(ideal_integer_counts[category]) - expected) ** 2
            for category, expected in expected_by_category.items()
        ),
        Decimal('0'),
    )

    opportunity_shares = [
        Decimal(opportunity_counts[category]) / opportunity_total
        for category in categories
    ]
    neutral_baseline = weight * (
        Decimal('1')
        - sum((share * share for share in opportunity_shares), Decimal('0'))
    )
    return {
        'score': score,
        'theoretical_floor': (
            weight * floor_squared_deviation / assigned_total
        ),
        'neutral_baseline': neutral_baseline,
    }


@lru_cache(maxsize=512)
def _feasible_proportionality_target_matrix(actual_rows, opportunity_rows):
    """Build jointly feasible fractional targets for one distribution dimension.

    Row totals are each physician's applicable assignments and column totals
    are the assignments that actually have to be distributed in each
    category.  Iterative proportional fitting preserves both margins while
    structural zeroes enforce facility eligibility and contract-governed
    template exclusions.  The current assignment support is included as a
    safety net, so a valid current schedule always defines a feasible matrix.
    """
    if not actual_rows:
        return ()
    row_count = len(actual_rows)
    category_count = len(actual_rows[0]) if actual_rows[0] else 0
    if not category_count:
        return tuple(() for _row in actual_rows)

    row_totals = [float(sum(row)) for row in actual_rows]
    column_totals = [
        float(sum(actual_rows[row_idx][category_idx] for row_idx in range(row_count)))
        for category_idx in range(category_count)
    ]
    allowed = [
        [
            bool(
                opportunity_rows[row_idx][category_idx] > 0
                or actual_rows[row_idx][category_idx] > 0
            )
            for category_idx in range(category_count)
        ]
        for row_idx in range(row_count)
    ]

    if not any(row_totals) or not any(column_totals):
        return tuple(
            tuple(0.0 for _category_idx in range(category_count))
            for _row_idx in range(row_count)
        )

    # Resolve forced rows and columns first. Without this reduction, iterative
    # fitting only approaches boundary solutions asymptotically (for example,
    # one A-only physician plus one A/B physician and one slot at each site).
    fixed = [[0.0] * category_count for _row_idx in range(row_count)]
    remaining_rows = list(row_totals)
    remaining_columns = list(column_totals)
    tolerance = 1e-12
    while True:
        changed = False
        for category_idx, target in enumerate(remaining_columns):
            if target <= tolerance:
                continue
            candidates = [
                row_idx
                for row_idx in range(row_count)
                if remaining_rows[row_idx] > tolerance
                and allowed[row_idx][category_idx]
            ]
            if len(candidates) == 1:
                row_idx = candidates[0]
                amount = target
                fixed[row_idx][category_idx] += amount
                remaining_rows[row_idx] -= amount
                remaining_columns[category_idx] = 0.0
                changed = True
        for row_idx, target in enumerate(remaining_rows):
            if target <= tolerance:
                continue
            candidates = [
                category_idx
                for category_idx in range(category_count)
                if remaining_columns[category_idx] > tolerance
                and allowed[row_idx][category_idx]
            ]
            if len(candidates) == 1:
                category_idx = candidates[0]
                amount = target
                fixed[row_idx][category_idx] += amount
                remaining_rows[row_idx] = 0.0
                remaining_columns[category_idx] -= amount
                changed = True
        if not changed:
            break

    matrix = [
        [
            (
                max(float(opportunity_rows[row_idx][category_idx]), 1.0)
                if allowed[row_idx][category_idx]
                and remaining_rows[row_idx] > tolerance
                and remaining_columns[category_idx] > tolerance
                else 0.0
            )
            for category_idx in range(category_count)
        ]
        for row_idx in range(row_count)
    ]

    # The current assignment matrix proves that the remaining margins are
    # feasible on this support. Fit the non-forced interior proportionally to
    # the optimizer opportunities.
    for _iteration in range(300):
        for row_idx, target in enumerate(remaining_rows):
            current = sum(matrix[row_idx])
            if current > 0:
                scale = target / current
                matrix[row_idx] = [value * scale for value in matrix[row_idx]]
        for category_idx, target in enumerate(remaining_columns):
            current = sum(matrix[row_idx][category_idx] for row_idx in range(row_count))
            if current > 0:
                scale = target / current
                for row_idx in range(row_count):
                    matrix[row_idx][category_idx] *= scale
        maximum_error = max(
            [
                abs(sum(matrix[row_idx]) - remaining_rows[row_idx])
                for row_idx in range(row_count)
            ]
            + [
                abs(
                    sum(matrix[row_idx][category_idx] for row_idx in range(row_count))
                    - remaining_columns[category_idx]
                )
                for category_idx in range(category_count)
            ]
        )
        if maximum_error <= 1e-9:
            break

    return tuple(
        tuple(fixed[row_idx][category_idx] + matrix[row_idx][category_idx] for category_idx in range(category_count))
        for row_idx in range(row_count)
    )


def _feasible_proportionality_percentage(
    actual_counts_by_physician,
    opportunity_counts_by_physician,
):
    """Return the percent of applicable assignments outside a feasible mix."""
    physician_ids = sorted(
        set(actual_counts_by_physician) | set(opportunity_counts_by_physician)
    )
    categories = sorted({
        category
        for rows in (actual_counts_by_physician, opportunity_counts_by_physician)
        for counts in rows.values()
        for category in counts
    }, key=str)
    if not physician_ids or not categories:
        return {
            'score': Decimal('0'),
            'theoretical_floor': Decimal('0'),
            'neutral_baseline': Decimal('0'),
        }

    actual_rows = tuple(
        tuple(int(actual_counts_by_physician[physician_id].get(category, 0)) for category in categories)
        for physician_id in physician_ids
    )
    opportunity_rows = tuple(
        tuple(int(opportunity_counts_by_physician[physician_id].get(category, 0)) for category in categories)
        for physician_id in physician_ids
    )
    target_rows = _feasible_proportionality_target_matrix(
        actual_rows,
        opportunity_rows,
    )
    assignment_total = sum(sum(row) for row in actual_rows)
    if assignment_total <= 0:
        return {
            'score': Decimal('0'),
            'theoretical_floor': Decimal('0'),
            'neutral_baseline': Decimal('0'),
        }
    absolute_deviation = sum(
        abs(float(actual_rows[row_idx][category_idx]) - target_rows[row_idx][category_idx])
        for row_idx in range(len(actual_rows))
        for category_idx in range(len(categories))
    )
    # Moving one assignment resolves one excess and one deficit, hence / 2.
    percentage = 100.0 * absolute_deviation / (2.0 * assignment_total)
    return {
        'score': Decimal(str(percentage)),
        'theoretical_floor': Decimal('0'),
        # Both dimensions are percentages, so a common 100-point baseline
        # preserves the configured 40/60 facility/time priority weighting.
        'neutral_baseline': Decimal('100'),
    }


def _proportionality_target(score, theoretical_floor, neutral_baseline):
    """Translate raw proportionality into an attainable-looking target band."""
    floor = max(Decimal(theoretical_floor), Decimal('0'))
    baseline = max(Decimal(neutral_baseline), floor)
    current = max(Decimal(score), floor)
    avoidable_range = baseline - floor
    if avoidable_range > 0:
        quality = (
            (baseline - current) / avoidable_range * Decimal('100')
        )
        quality = min(max(quality, Decimal('0')), Decimal('100'))
    else:
        quality = Decimal('100') if current <= floor else Decimal('0')
    target_max = floor + (
        avoidable_range * (Decimal('1') - PROPORTIONALITY_TARGET_QUALITY)
    )
    quality_ratio = quality / Decimal('100')
    if quality_ratio >= PROPORTIONALITY_TARGET_QUALITY:
        band = 'TARGET'
    elif quality_ratio >= PROPORTIONALITY_REASONABLE_QUALITY:
        band = 'REASONABLE'
    else:
        band = 'IMPROVEMENT_AVAILABLE'
    return {
        'target_min': floor,
        'target_max': target_max,
        'theoretical_floor': floor,
        'neutral_baseline': baseline,
        'quality_percent': quality,
        'quality_band': band,
    }


def _proportionality_target_payload(scoring):
    return {
        dimension: {
            key: value if key == 'quality_band' else float(value)
            for key, value in values.items()
        }
        for dimension, values in scoring.get(
            'proportionality_targets', {},
        ).items()
    }


def _weighted_proportionality_priority(breakdown, neutral_baselines):
    """Normalize each dimension, then favor time of day by 60% to 40%."""
    rows = (
        (
            FACILITY_PROPORTIONALITY_PRIORITY_WEIGHT,
            Decimal(str(breakdown.get('facility', 0))),
            Decimal(str(neutral_baselines.get('facility', 0))),
        ),
        (
            TIME_PROPORTIONALITY_PRIORITY_WEIGHT,
            Decimal(str(breakdown.get('time_of_day', 0))),
            Decimal(str(neutral_baselines.get('time_of_day', 0))),
        ),
    )
    usable = [row for row in rows if row[2] > 0]
    if not usable:
        return Decimal('0')
    usable_weight = sum((weight for weight, _score, _baseline in usable), Decimal('0'))
    return sum(
        (
            weight / usable_weight * score / baseline
            for weight, score, baseline in usable
        ),
        Decimal('0'),
    )


def _proportionality_priority_value(scoring):
    """Read the normalized objective, with compatibility for test fixtures."""
    return scoring.get(
        'proportionality_priority_score',
        scoring.get('proportionality_score', Decimal('0')),
    )


def _settings_have_spread_rule(value):
    if isinstance(value, dict):
        return any(
            (
                (
                    key != 'circadian_spread_violations'
                    and (key == 'spread_violations' or key.endswith('_spread_violations'))
                )
                and bool(item)
            )
            or _settings_have_spread_rule(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(_settings_have_spread_rule(item) for item in value)
    return False


def _violation_spread_enabled(contract, violation):
    """Resolve the Spread toggle for one authoritative violation row."""
    violation_type = violation.get('violation_type') or ''
    workload = contract.workload_settings if isinstance(contract.workload_settings, dict) else {}
    nights = contract.night_settings if isinstance(contract.night_settings, dict) else {}
    weekends = contract.weekend_settings if isinstance(contract.weekend_settings, dict) else {}

    scalar_keys = {
        'SAME_SHIFT_STREAK': ('workload', 'same_shifts_in_row_spread_violations'),
        'MIN_CONSECUTIVE_DAYS': ('workload', 'days_in_row_spread_violations'),
        'MAX_CONSECUTIVE_DAYS': ('workload', 'days_in_row_spread_violations'),
        'INSUFFICIENT_REST': ('workload', 'min_time_off_spread_violations'),
        'MIN_CONSECUTIVE_NIGHTS': ('nights', 'consecutive_night_shifts_spread_violations'),
        'MAX_CONSECUTIVE_NIGHTS': ('nights', 'consecutive_night_shifts_spread_violations'),
        'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT': ('nights', 'night_block_recovery_spread_violations'),
        'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK': ('nights', 'night_block_recovery_spread_violations'),
        'MIN_CONSECUTIVE_WEEKENDS': ('weekends', 'consecutive_weekends_spread_violations'),
        'MAX_CONSECUTIVE_WEEKENDS': ('weekends', 'consecutive_weekends_spread_violations'),
        'MIN_CONSECUTIVE_WEEKEND_SHIFTS': ('weekends', 'consecutive_weekend_shifts_spread_violations'),
        'MAX_CONSECUTIVE_WEEKEND_SHIFTS': ('weekends', 'consecutive_weekend_shifts_spread_violations'),
        'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF': ('weekends', 'friday_night_before_weekend_off_spread_violations'),
    }
    setting = scalar_keys.get(violation_type)
    if setting:
        settings = {'workload': workload, 'nights': nights, 'weekends': weekends}[setting[0]]
        return bool(settings.get(setting[1]))

    if violation_type.startswith('NIGHT_'):
        return any(
            bool(rule.get('spread_violations'))
            and (rule.get('period_type') or 'SCHEDULE_BLOCK') == violation.get('period_type')
            for rule in nights.get('period_rules') or []
            if isinstance(rule, dict)
        )
    if violation_type.startswith('WEEKEND_'):
        return any(
            bool(rule.get('spread_violations'))
            and (rule.get('period_type') or 'SCHEDULE_BLOCK') == violation.get('period_type')
            for rule in weekends.get('period_rules') or []
            if isinstance(rule, dict)
        )

    if violation_type.startswith('FACILITY_RULE_'):
        facility_settings = contract.facility_settings if isinstance(contract.facility_settings, dict) else {}
        return any(
            int(group.get('facility_id') or 0) == int(violation.get('facility_id') or 0)
            and any(
                bool(rule.get('spread_violations'))
                and (rule.get('period_type') or 'SCHEDULE_BLOCK') == violation.get('period_type')
                for rule in group.get('period_rules') or []
                if isinstance(rule, dict)
            )
            for group in facility_settings.get('rules') or []
            if isinstance(group, dict)
        )
    if violation_type.startswith('SHIFT_GROUP_'):
        shift_settings = contract.shift_settings if isinstance(contract.shift_settings, dict) else {}
        for group in shift_settings.get('rules') or []:
            if not isinstance(group, dict):
                continue
            if (group.get('label') or '') != (violation.get('shift_rule_label') or ''):
                continue
            if violation_type == 'SHIFT_GROUP_SAME_SHIFT_STREAK':
                return bool(group.get('spread_violations'))
            return any(
                bool(rule.get('spread_violations'))
                and (rule.get('period_type') or 'SCHEDULE_BLOCK') == violation.get('period_type')
                for rule in group.get('period_rules') or []
                if isinstance(rule, dict)
            )
    return False


def _spread_priority_from_rows(rows, contract_by_physician):
    """Return repeat-violation depth without changing official penalties.

    A physician's first violation for a rule contributes zero. The second
    contributes one, the third contributes two more, and so on. Minimizing
    this value therefore exhausts the first violation tier across applicable
    users before assigning a second tier to any one user.
    """
    depths = defaultdict(lambda: defaultdict(Decimal))
    for row in rows:
        physician_id = row.get('physician_id')
        contract = contract_by_physician.get(physician_id)
        if contract is None or not (
            bool(row.get('spread_violations'))
            or _violation_spread_enabled(contract, row)
        ):
            continue
        weight = Decimal(str(row.get('penalty_weight') or 0))
        penalty = Decimal(str(
            row.get('penalty') or row.get('penalty_amount')
            or row.get('score_contribution') or 0
        ))
        if weight <= 0 or penalty <= 0:
            continue
        depth = max(penalty / weight, Decimal('1'))
        group_key = (
            row.get('violation_type'), row.get('period_type'),
            row.get('rule_area'), row.get('facility_id'),
            row.get('shift_rule_label'), row.get('units'),
        )
        depths[group_key][physician_id] += depth
    return sum(
        (depth * (depth - 1) / Decimal('2')
         for users in depths.values() for depth in users.values()),
        Decimal('0'),
    )


def _spread_priority_value(scoring):
    return scoring.get('spread_priority_score', Decimal('0'))


def _secondary_priority_value(scoring):
    return (
        _spread_priority_value(scoring),
        _proportionality_priority_value(scoring),
    )


def _circadian_violation_report(
    instances, physicians, state, contract_by_physician, *, details=False,
):
    """Score backward rotation beyond the fixed one-hour allowance.

    The circadian floor is the prior assignment's start plus 23 hours. This
    permits a shift on the next work date to start one hour earlier while
    remaining independent of the separate minimum-rest rule. Same-date
    assignments are not circadian transitions, and a long enough gap resets
    the comparison naturally.
    """
    instances_by_id = {instance.id: instance for instance in instances}
    current_by_physician = defaultdict(list)
    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None:
            continue
        for physician_id in physician_ids:
            current_by_physician[physician_id].append(instance)

    boundary_context = _published_boundary_context(instances)
    score = Decimal('0')
    violations = []
    for physician in physicians:
        contract = contract_by_physician.get(physician.id)
        if contract is None:
            continue
        settings = (
            contract.workload_settings
            if isinstance(contract.workload_settings, dict)
            else {}
        )
        weight = _configured_positive_penalty(
            settings, 'circadian_penalty_weight', Decimal('0'),
        )
        if not settings.get('circadian_enabled') or weight <= 0:
            continue

        current_instances = current_by_physician.get(physician.id, [])
        current_ids = {instance.id for instance in current_instances}
        ordered = sorted(
            [*boundary_context.get(physician.id, ()), *current_instances],
            key=lambda instance: (
                instance.start_datetime, instance.end_datetime, instance.id,
            ),
        )
        for left, right in zip(ordered, ordered[1:]):
            if left.date == right.date or right.id not in current_ids:
                continue
            circadian_floor = left.start_datetime + timedelta(hours=23)
            if right.start_datetime >= circadian_floor:
                continue
            score += weight
            if not details:
                continue
            shortfall_hours = Decimal(str(
                (circadian_floor - right.start_datetime).total_seconds() / 3600
            ))
            violations.append({
                'physician_id': physician.id,
                'physician': _physician_display_name(physician),
                **_contract_rule_identity(contract),
                'violation_type': 'CIRCADIAN_BACKWARD_ROTATION',
                'period_type': 'SHIFT_TRANSITION',
                'period_start': left.date.isoformat(),
                'period_end': right.date.isoformat(),
                'dates_involved': [left.date.isoformat(), right.date.isoformat()],
                'assignment_details': [
                    _assignment_debug_payload(left),
                    _assignment_debug_payload(right),
                ],
                'shift_instance_ids': [left.id, right.id],
                'configured_limit': '1-hour backward start-time allowance',
                'actual_value': float(shortfall_hours),
                'units': 'HOURS_BEFORE_CIRCADIAN_FLOOR',
                'penalty_weight': float(weight),
                'penalty': float(weight),
                'explanation': (
                    'The next assignment begins more than one hour earlier '
                    'than the prior assignment\'s start-time phase.'
                ),
            })
    return {'score': score, 'violations': violations}


def _distribution_score(
    instances,
    physicians,
    state,
    contract_by_physician,
    eligible_facilities_by_physician,
    include_internal_night_heuristics=False,
    default_weekend_target_override=None,
    default_night_target_override=None,
    opportunity_state=None,
    include_proportionality_targets=False,
):
    """Score default distribution goals after explicit scheduling rules.

    The default facility and time-of-day targets follow the actual shift-slot
    supply that remains after manual-only clinicians (for example,
    nocturnists) have been assigned.  Targets are proportional to that supply,
    not equal across facilities or time bands.  A physician's facility
    eligibility further limits their comparison pool.

    Shift templates governed by an explicit contract shift-group rule are
    excluded for that physician.  This keeps the default objective from
    competing with scheduler-authored distribution rules.
    """
    instances_by_id = {instance.id: instance for instance in instances}
    assignments_by_physician = defaultdict(list)
    weekend_counts = defaultdict(int)
    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None:
            continue
        for physician_id in physician_ids:
            assignments_by_physician[physician_id].append(instance)
            if instance.date.strftime('%A') in (instance.shift_template.weekend_days or []):
                weekend_counts[physician_id] += 1

    consecutive_days_score = Decimal('0')
    facility_counts_by_physician = {}
    time_counts_by_physician = {}
    facility_opportunities_by_physician = {}
    time_opportunities_by_physician = {}
    total_weekend_assignments = sum(weekend_counts.values())
    default_weekend_target = default_weekend_target_override if default_weekend_target_override is not None else (
        Decimal(total_weekend_assignments) / Decimal(len(physicians))
        if physicians
        else Decimal('0')
    )

    manual_only_physician_ids = {
        physician_id
        for physician_id, contract in contract_by_physician.items()
        if getattr(contract, 'manual_assignment_only', False)
    }
    supply_state = opportunity_state if opportunity_state is not None else state

    def governed_template_ids(contract):
        raw_settings = getattr(contract, 'shift_settings', {})
        settings = raw_settings if isinstance(raw_settings, dict) else {}
        governed = set()
        for group in settings.get('rules') or ():
            if not isinstance(group, dict):
                continue
            has_effective_rule = any(
                isinstance(rule, dict)
                and (
                    _decimal_or_none(rule.get('min_value')) is not None
                    or _decimal_or_none(rule.get('max_value')) is not None
                )
                for rule in (group.get('period_rules') or ())
            )
            if not has_effective_rule:
                continue
            governed.update(
                int(template_id)
                for template_id in (group.get('shift_template_ids') or ())
                if str(template_id).isdigit()
            )
        return governed

    def time_band(instance):
        start = getattr(
            instance.shift_template,
            'start_time',
            instance.start_datetime.time(),
        )
        if start.hour < 9:
            return 'BEFORE_9_AM'
        if 10 <= start.hour < 14:
            return '10_AM_TO_1_59_PM'
        if start.hour >= 14:
            return '2_PM_OR_LATER'
        # Preserve scalability for templates starting from 9:00-9:59 even
        # though the current production template catalog has none.
        return '9_AM_TO_9_59_AM'

    # Manual-only assignments are immutable during one optimizer invocation,
    # so the remaining supply can be summarized once by template instead of
    # rescanning every dated shift for every physician and every candidate.
    supply_cache_key = tuple(sorted(manual_only_physician_ids))
    supply_cache = (
        getattr(instances[0], '_proportional_supply_cache', None)
        if instances else None
    )
    if not isinstance(supply_cache, dict) or supply_cache.get('key') != supply_cache_key:
        by_template = {}
        for instance in instances:
            manual_only_occupants = sum(
                1
                for physician_id in supply_state.get(instance.id, ())
                if physician_id in manual_only_physician_ids
            )
            available_slots = max(
                int(instance.required_staffing) - manual_only_occupants,
                0,
            )
            if not available_slots:
                continue
            row = by_template.setdefault(instance.shift_template_id, {
                'facility_id': instance.facility_id,
                'time_band': time_band(instance),
                'available_slots': 0,
            })
            row['available_slots'] += available_slots
        supply_cache = {'key': supply_cache_key, 'by_template': by_template}
        if instances:
            setattr(instances[0], '_proportional_supply_cache', supply_cache)
    supply_by_template = supply_cache['by_template']

    for physician in physicians:
        physician_instances = assignments_by_physician[physician.id]
        contract = contract_by_physician.get(physician.id)
        if contract is None:
            continue

        workload_settings = (
            contract.workload_settings
            if isinstance(contract.workload_settings, dict)
            else {}
        )
        min_days = _decimal_or_none(workload_settings.get('min_days_in_row'))
        min_days_penalty = _decimal_or_none(
            workload_settings.get('min_days_in_row_penalty_weight')
        )
        max_days = _decimal_or_none(workload_settings.get('max_days_in_row'))
        max_days_penalty = _decimal_or_none(
            workload_settings.get('max_days_in_row_penalty_weight')
        )
        if (
            (min_days is not None and min_days >= 2
             and min_days_penalty is not None and min_days_penalty > 0)
            or (max_days is not None and max_days > 0
                and max_days_penalty is not None and max_days_penalty > 0)
        ):
            current_dates = {instance.date for instance in physician_instances}
            prior_dates = {
                instance.date
                for instance in _published_boundary_context(instances).get(
                    physician.id, ()
                )
            }
            # Charge only the incremental excess introduced inside this block.
            # A prior-block excess is context, not a debt transferred forward.
            if min_days is not None and min_days >= 2 and min_days_penalty and min_days_penalty > 0:
                combined_minimum_score = _streak_shortfall_score(
                    sorted(current_dates | prior_dates), int(min_days), min_days_penalty,
                )
                prior_minimum_score = _streak_shortfall_score(
                    sorted(prior_dates), int(min_days), min_days_penalty,
                )
                consecutive_days_score += max(
                    combined_minimum_score - prior_minimum_score, Decimal('0'),
                )
            if max_days is not None and max_days > 0 and max_days_penalty and max_days_penalty > 0:
                combined_score = _streak_excess_score(
                    sorted(current_dates | prior_dates),
                    max(int(max_days), 1),
                    max_days_penalty,
                )
                prior_score = _streak_excess_score(
                    sorted(prior_dates),
                    max(int(max_days), 1),
                    max_days_penalty,
                )
                consecutive_days_score += max(
                    combined_score - prior_score,
                    Decimal('0'),
                )

        governed_ids = governed_template_ids(contract)
        unguided_assignments = [
            instance for instance in physician_instances
            if instance.shift_template_id not in governed_ids
        ]
        eligible_facility_ids = eligible_facilities_by_physician.get(
            physician.id, set(),
        )
        facility_counts = defaultdict(int)
        time_counts = defaultdict(int)
        for instance in unguided_assignments:
            facility_counts[instance.facility_id] += 1
            time_counts[time_band(instance)] += 1

        facility_opportunities = defaultdict(int)
        time_opportunities = defaultdict(int)
        for template_id, opportunity in supply_by_template.items():
            if (
                template_id in governed_ids
                or opportunity['facility_id'] not in eligible_facility_ids
            ):
                continue
            available_slots = opportunity['available_slots']
            facility_opportunities[opportunity['facility_id']] += available_slots
            time_opportunities[opportunity['time_band']] += available_slots

        facility_counts_by_physician[physician.id] = facility_counts
        time_counts_by_physician[physician.id] = time_counts
        facility_opportunities_by_physician[physician.id] = facility_opportunities
        time_opportunities_by_physician[physician.id] = time_opportunities

    facility_measure = _feasible_proportionality_percentage(
        facility_counts_by_physician,
        facility_opportunities_by_physician,
    )
    time_measure = _feasible_proportionality_percentage(
        time_counts_by_physician,
        time_opportunities_by_physician,
    )


    same_shift_score, _violations = _same_shift_violation_report(
        instances,
        physicians,
        state,
        contract_by_physician,
    )
    # Only contract-configured penalties belong in the authoritative objective.
    # Internal night-clustering guidance may order construction candidates, but
    # including it here makes persisted assignments score differently when a
    # continuation run reloads them.  _night_candidate_delta retains that
    # guidance without allowing it to alter global score acceptance.
    night_report = _night_violation_report(
        instances,
        physicians,
        state,
        contract_by_physician,
        include_internal_heuristics=False,
        default_target_override=default_night_target_override,
    )
    circadian_report = _circadian_violation_report(
        instances, physicians, state, contract_by_physician,
    )
    return {
        'consecutive_days_score': consecutive_days_score,
        'circadian_score': circadian_report['score'],
        'same_shift_score': same_shift_score,
        'shift_rule_score': _shift_period_report(
            instances, physicians, state, contract_by_physician,
        )['score'],
        'night_score': night_report['score'],
        'weekend_score': _weekend_volume_report(
            instances, physicians, state, contract_by_physician, default_weekend_target,
        )['score'],
        'facility_distribution_score': facility_measure['score'],
        'time_distribution_score': time_measure['score'],
        'facility_distribution_floor': facility_measure['theoretical_floor'],
        'time_distribution_floor': time_measure['theoretical_floor'],
        'facility_neutral_baseline': facility_measure['neutral_baseline'],
        'time_neutral_baseline': time_measure['neutral_baseline'],
    }


def _score_schedule(
    instances,
    physicians,
    state,
    targets,
    contract_by_physician,
    requests_by_physician_date,
    eligible_facilities_by_physician,
    minimum_rest_by_physician,
    include_internal_night_heuristics=False,
    include_proportionality_targets=False,
):
    score_cache = _SCORE_CACHE.get()
    if include_proportionality_targets:
        # Rich reporting context is calculated only for user-facing reports,
        # never on the optimizer's hot candidate-scoring path.
        score_cache = None
    cache_key = None
    if score_cache is not None:
        cache_key = _score_cache_key(
            state,
            include_internal_night_heuristics=include_internal_night_heuristics,
        )
        cached = score_cache.get(cache_key)
        if cached is not None:
            score_cache.move_to_end(cache_key)
            _SCORE_CACHE_HITS.set(_SCORE_CACHE_HITS.get() + 1)
            return cached
        _SCORE_CACHE_MISSES.set(_SCORE_CACHE_MISSES.get() + 1)
    _FULL_SCORE_EVALUATIONS.set(_FULL_SCORE_EVALUATIONS.get() + 1)
    manual_assignment_only_physician_ids = {
        physician_id
        for physician_id, contract in contract_by_physician.items()
        if getattr(contract, 'manual_assignment_only', False)
    }


    scoring_physicians = [
        physician for physician in physicians
        if physician.id not in manual_assignment_only_physician_ids
    ]
    scoring_contract_by_physician = {
        physician_id: contract
        for physician_id, contract in contract_by_physician.items()
        if physician_id not in manual_assignment_only_physician_ids
    }
    instance_by_id = {instance.id: instance for instance in instances}
    physician_hours = defaultdict(lambda: Decimal('0'))
    physician_shifts = defaultdict(int)
    physician_night_shifts = defaultdict(int)
    coverage_score = Decimal('0')
    workload_score = Decimal('0')
    request_score_total = Decimal('0')
    request_violations = 0
    request_rewards = 0
    fixed_request_on_unmet = 0

    for instance in instances:
        assigned_physician_ids = state[instance.id]
        coverage_score += Decimal(
            max(instance.required_staffing - len(assigned_physician_ids), 0)
        ) * Decimal(COVERAGE_PENALTY)
        for physician_id in assigned_physician_ids:
            if physician_id in manual_assignment_only_physician_ids:
                continue
            physician_hours[physician_id] += _shift_hours(instance)
            physician_shifts[physician_id] += 1
            if instance.shift_template.night_shift:
                physician_night_shifts[physician_id] += 1
            contract = contract_by_physician.get(physician_id)
            if contract is None:
                continue
            request_score, violations, rewards = _request_score(
                _requests_for_shift(
                    requests_by_physician_date,
                    physician_id,
                    instance,
                ),
                contract,
            )
            request_score_total += request_score
            request_violations += violations
            request_rewards += rewards

    workload_score_rows = _workload_score_rows(
        scoring_physicians,
        instances,
        state,
        physician_hours,
        physician_shifts,
        physician_night_shifts,
        targets,
    )
    workload_score = sum(
        (
            Decimal(row['score_contribution_exact'])
            for row in workload_score_rows
        ),
        Decimal('0'),
    )
    # There is no implicit "must use every physician" contract rule.
    underutilization_score = Decimal('0')

    for (physician_id, request_date), schedule_requests in requests_by_physician_date.items():
        if physician_id in manual_assignment_only_physician_ids:
            continue
        physician_instance_ids = [
            instance_id
            for instance_id, physician_ids in state.items()
            if physician_id in physician_ids
        ]
        physician_instances = [
            instance_by_id[instance_id]
            for instance_id in physician_instance_ids
            if instance_id in instance_by_id
        ]
        for schedule_request in schedule_requests:
            if schedule_request.request_type == ScheduleRequest.RequestType.DAY_ON:
                request_satisfied = any(
                    instance.date == request_date for instance in physician_instances
                )
                if not request_satisfied:
                    contract = contract_by_physician.get(physician_id)
                    if contract is not None:
                        request_score_total += _request_weight(contract, schedule_request.weight)
                        request_violations += 1
                        if schedule_request.weight == ScheduleRequest.Weight.FIXED:
                            fixed_request_on_unmet += 1
                else:
                    request_rewards += 1
            elif schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_ON:
                template_ids = {template.id for template in schedule_request.shift_templates.all()}
                request_satisfied = any(
                    instance.date == request_date
                    and instance.shift_template_id in template_ids
                    for instance in physician_instances
                )
                if not request_satisfied:
                    contract = contract_by_physician.get(physician_id)
                    if contract is not None:
                        request_score_total += _request_weight(contract, schedule_request.weight)
                        request_violations += 1
                        if schedule_request.weight == ScheduleRequest.Weight.FIXED:
                            fixed_request_on_unmet += 1
                else:
                    request_rewards += 1

    validation = _validate_schedule(
        instances,
        physicians,
        state,
        eligible_facilities_by_physician,
        minimum_rest_by_physician,
        manual_assignment_only_physician_ids,
    )
    rest_score = Decimal(validation.get('final_rest_penalty', 0))
    overlap_score = Decimal(validation['final_overlap_violations']) * Decimal(OVERLAP_VIOLATION_PENALTY)
    invalid_assignment_score = (
        Decimal(validation['final_duplicate_violations']) * Decimal(OVERLAP_VIOLATION_PENALTY)
        + Decimal(validation['final_overstaffed_violations']) * Decimal(COVERAGE_PENALTY)
        + Decimal(validation['final_facility_ineligible_violations']) * Decimal(FACILITY_ELIGIBILITY_PENALTY)
        + Decimal(validation['final_inactive_physician_violations']) * Decimal(INACTIVE_PHYSICIAN_PENALTY)
    )
    distribution_scores = _distribution_score(
        instances,
        scoring_physicians,
        state,
        contract_by_physician,
        eligible_facilities_by_physician,
        include_internal_night_heuristics=include_internal_night_heuristics,
        include_proportionality_targets=include_proportionality_targets,
    )
    proportionality_breakdown = {
        'facility': distribution_scores.pop(
            'facility_distribution_score', Decimal('0'),
        ),
        'time_of_day': distribution_scores.pop(
            'time_distribution_score', Decimal('0'),
        ),
    }
    proportionality_score = sum(
        proportionality_breakdown.values(), Decimal('0'),
    )
    facility_floor = distribution_scores.pop(
        'facility_distribution_floor', Decimal('0'),
    )
    facility_baseline = distribution_scores.pop(
        'facility_neutral_baseline', Decimal('0'),
    )
    time_floor = distribution_scores.pop(
        'time_distribution_floor', Decimal('0'),
    )
    time_baseline = distribution_scores.pop(
        'time_neutral_baseline', Decimal('0'),
    )
    proportionality_priority_score = _weighted_proportionality_priority(
        proportionality_breakdown,
        {
            'facility': facility_baseline,
            'time_of_day': time_baseline,
        },
    )
    proportionality_targets = (
        {
            'facility': _proportionality_target(
                proportionality_breakdown['facility'],
                facility_floor,
                facility_baseline,
            ),
            'time_of_day': _proportionality_target(
                proportionality_breakdown['time_of_day'],
                time_floor,
                time_baseline,
            ),
        }
        if include_proportionality_targets
        else {}
    )
    # Retain the legacy score-breakdown keys as explicit zeroes. They are not
    # penalties; the actionable values live in proportionality_breakdown.
    distribution_scores['facility_distribution_score'] = Decimal('0')
    distribution_scores['time_distribution_score'] = Decimal('0')
    _same_shift_score, same_shift_violations = _same_shift_violation_report(
        instances,
        scoring_physicians,
        state,
        scoring_contract_by_physician,
    )
    spread_priority_score = Decimal('0')
    if any(
        _settings_have_spread_rule(settings)
        for contract in scoring_contract_by_physician.values()
        for settings in (
            getattr(contract, 'workload_settings', {}),
            getattr(contract, 'facility_settings', {}),
            getattr(contract, 'shift_settings', {}),
            getattr(contract, 'night_settings', {}),
            getattr(contract, 'weekend_settings', {}),
        )
    ):
        spread_rows = []
        for workload_row in workload_score_rows:
            for rule_row in workload_row.get('rule_rows') or []:
                if Decimal(str(rule_row.get('score_contribution_exact') or 0)) <= 0:
                    continue
                spread_rows.append({
                    **rule_row,
                    'physician_id': workload_row['physician_id'],
                    'violation_type': (
                        'WORKLOAD_UNDER_MINIMUM'
                        if rule_row.get('deviation_direction') == 'below_minimum'
                        else 'WORKLOAD_OVER_MAXIMUM'
                    ),
                    'penalty': rule_row.get('score_contribution', 0),
                    'rule_area': 'Workload',
                })
        spread_rows.extend(
            {**row, 'violation_type': 'SAME_SHIFT_STREAK'}
            for row in same_shift_violations
        )
        spread_rows.extend(
            _shift_period_report(
                instances, scoring_physicians, state,
                scoring_contract_by_physician, details=True,
            )['violations']
        )
        spread_rows.extend(
            _night_violation_report(
                instances, scoring_physicians, state,
                scoring_contract_by_physician,
            ).get('night_violations', ())
        )
        spread_rows.extend(
            _weekend_volume_report(
                instances, scoring_physicians, state,
                scoring_contract_by_physician, details=True,
            )['violations']
        )
        spread_rows.extend(
            _consecutive_day_violation_rows(
                instances, scoring_physicians, state,
                scoring_contract_by_physician,
            )
        )
        spread_rows.extend(_validate_schedule(
            instances,
            physicians,
            state,
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
            manual_assignment_only_physician_ids,
            details=True,
        ).get('violations') or ())
        spread_priority_score = _spread_priority_from_rows(
            spread_rows, scoring_contract_by_physician,
        )
    score = (
        coverage_score
        + workload_score
        + request_score_total
        + underutilization_score
        + rest_score
        + overlap_score
        + invalid_assignment_score
        + sum(distribution_scores.values(), Decimal('0'))
    )

    result = {
        'score': score,
        'breakdown': {
            'coverage_score': coverage_score,
            'workload_score': workload_score,
            'underutilization_score': underutilization_score,
            'request_score': request_score_total,
            'rest_score': rest_score,
            'overlap_score': overlap_score,
            'invalid_assignment_score': invalid_assignment_score,
            **distribution_scores,
            'total_score': score,
        },
        'request_violations': request_violations,
        'fixed_request_on_unmet': fixed_request_on_unmet,
        'request_rewards': request_rewards,
        'physician_hours': physician_hours,
        'physician_shifts': physician_shifts,
        'physician_night_shifts': physician_night_shifts,
        'workload_score_rows': workload_score_rows,
        'validation': validation,
        'same_shift_violations': same_shift_violations,
        # Spread is a lexicographic fairness objective. It never changes the
        # official penalty score and is considered before proportionality.
        'spread_priority_score': spread_priority_score,
        # Proportionality is deliberately outside the authoritative penalty
        # breakdown.  It is a lexicographic tie-breaker only: optimizer moves
        # may lower it when, and only when, the official score does not rise.
        'proportionality_score': proportionality_score,
        'proportionality_priority_score': proportionality_priority_score,
        'proportionality_breakdown': proportionality_breakdown,
        'proportionality_targets': proportionality_targets,
    }
    if score_cache is not None:
        score_cache[cache_key] = result
        score_cache.move_to_end(cache_key)
        if len(score_cache) > SCORE_CACHE_MAX_ENTRIES:
            score_cache.popitem(last=False)
            _SCORE_CACHE_EVICTIONS.set(_SCORE_CACHE_EVICTIONS.get() + 1)
    return result


def _fixed_shift_on_request_workload_floor(
    instances, physicians, targets, requests_by_physician_date,
    eligible_facilities_by_physician, state=None,
    manual_assignment_only_physician_ids=None,
):
    """Prove workload penalties forced by exact Fixed Shift On requests.

    The result is deliberately conservative. A request contributes only when
    its date/template selection resolves to one eligible shift instance. Any
    ambiguous or missing request is reported but is not used in the floor.
    """
    physician_by_id = {physician.id: physician for physician in physicians}
    manual_assignment_only_physician_ids = set(
        manual_assignment_only_physician_ids or ()
    )
    instances_by_date_template = defaultdict(list)
    instances_by_id = {}
    for instance in instances:
        instances_by_id[instance.id] = instance
        instances_by_date_template[(instance.date, instance.shift_template_id)].append(instance)

    forced_instance_requests = defaultdict(lambda: defaultdict(set))
    resolved_requests = []
    unresolved_requests = []
    fixed_request_count = 0
    for (physician_id, request_date), requests in requests_by_physician_date.items():
        for schedule_request in requests:
            if not (
                schedule_request.weight == ScheduleRequest.Weight.FIXED
                and schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_ON
            ):
                continue
            fixed_request_count += 1
            template_ids = {
                template.id for template in schedule_request.shift_templates.all()
            }
            candidates = []
            for template_id in template_ids:
                candidates.extend(instances_by_date_template.get((request_date, template_id), ()))
            eligible_facility_ids = eligible_facilities_by_physician.get(physician_id)
            # A Shift On request is the assignment authority for a manual-only
            # physician. Their optimizer eligibility is deliberately empty so
            # search cannot add work, but that must not make a real shift
            # instance disappear from request diagnostics.
            if (
                physician_id not in manual_assignment_only_physician_ids
                and eligible_facility_ids is not None
            ):
                candidates = [
                    instance for instance in candidates
                    if _is_instance_eligible(
                        instance, physician_id, eligible_facilities_by_physician,
                    )
                ]
            candidates = list({instance.id: instance for instance in candidates}.values())
            request_payload = {
                'request_id': schedule_request.id,
                'physician_id': physician_id,
                'date': request_date.isoformat(),
                'shift_template_ids': sorted(template_ids),
            }
            if len(candidates) != 1:
                unresolved_requests.append({
                    **request_payload,
                    'reason': 'no_matching_shift_instance' if not candidates else 'ambiguous_matching_shift_instances',
                    'candidate_shift_instance_ids': sorted(instance.id for instance in candidates),
                })
                continue
            instance = candidates[0]
            forced_instance_requests[physician_id][instance.id].add(schedule_request.id)
            resolved_requests.append({
                **request_payload,
                'shift_instance_id': instance.id,
                'facility_id': instance.facility_id,
                'hours': float(_shift_hours(instance)),
                'satisfied_in_viewed_schedule': (
                    physician_id in state.get(instance.id, ()) if state is not None else None
                ),
            })

    assessment_rows = []
    floor_rows = []
    score_floor = Decimal('0')
    for physician_id, forced_by_instance in forced_instance_requests.items():
        target = targets.get(physician_id) or {}
        forced_instances = [
            instances_by_id[instance_id]
            for instance_id in forced_by_instance
            if instance_id in instances_by_id
        ]
        for rule in target.get('rules') or ():
            for window_start, window_end in _period_windows(instances, rule['period_type']):
                effective_rule = _effective_workload_rule(rule, window_start, window_end)
                maximum = effective_rule['max_value']
                if maximum is None:
                    continue
                window_instances = [
                    instance for instance in forced_instances
                    if window_start <= instance.date <= window_end
                ]
                if not window_instances:
                    continue
                required_value = (
                    Decimal(len(window_instances))
                    if effective_rule['units'] == 'SHIFTS'
                    else sum((_shift_hours(instance) for instance in window_instances), Decimal('0'))
                )
                excess = max(required_value - maximum, Decimal('0'))
                penalty = excess * effective_rule['max_penalty_weight']
                assigned_instances = (
                    [
                        instance for instance in instances
                        if window_start <= instance.date <= window_end
                        and physician_id in state.get(instance.id, ())
                    ]
                    if state is not None else []
                )
                actual_value = (
                    Decimal(len(assigned_instances))
                    if state is not None and effective_rule['units'] == 'SHIFTS'
                    else sum((_shift_hours(instance) for instance in assigned_instances), Decimal('0'))
                    if state is not None else None
                )
                actual_excess = (
                    max(actual_value - maximum, Decimal('0'))
                    if actual_value is not None else None
                )
                actual_penalty = (
                    actual_excess * effective_rule['max_penalty_weight']
                    if actual_excess is not None else None
                )
                physician = physician_by_id.get(physician_id)
                row = {
                    'physician_id': physician_id,
                    'physician': _physician_display_name(physician) if physician is not None else str(physician_id),
                    'period_type': rule['period_type'],
                    'period_start': window_start.isoformat(),
                    'period_end': window_end.isoformat(),
                    'units': effective_rule['units'],
                    'fixed_request_required_value': float(required_value),
                    'effective_max_value': float(maximum),
                    'unavoidable_excess': float(excess),
                    'penalty_weight': float(effective_rule['max_penalty_weight']),
                    'score_floor_contribution': float(penalty),
                    'actual_assigned_value': float(actual_value) if actual_value is not None else None,
                    'actual_excess': float(actual_excess) if actual_excess is not None else None,
                    'actual_penalty': float(actual_penalty) if actual_penalty is not None else None,
                    'potentially_avoidable_penalty': (
                        float(max(actual_penalty - penalty, Decimal('0')))
                        if actual_penalty is not None else None
                    ),
                    'shift_instance_ids': sorted(instance.id for instance in window_instances),
                    'request_ids': sorted({
                        request_id
                        for instance in window_instances
                        for request_id in forced_by_instance[instance.id]
                    }),
                }
                assessment_rows.append(row)
                if penalty > 0:
                    floor_rows.append(row)
                score_floor += penalty

    satisfied = [
        row for row in resolved_requests
        if row['satisfied_in_viewed_schedule'] is True
    ]
    unsatisfied = [
        row for row in resolved_requests
        if row['satisfied_in_viewed_schedule'] is False
    ]
    return {
        'fixed_shift_on_request_count': fixed_request_count,
        'resolved_request_count': len(resolved_requests),
        'unresolved_request_count': len(unresolved_requests),
        'satisfied_request_count': len(satisfied) if state is not None else None,
        'unsatisfied_request_count': len(unsatisfied) if state is not None else None,
        'all_resolved_requests_satisfied': not unsatisfied if state is not None else None,
        'score_floor': float(score_floor),
        'score_floor_exact': str(score_floor),
        'assessment_rows': assessment_rows,
        'floor_rows': floor_rows,
        'resolved_requests': resolved_requests,
        'unresolved_requests': unresolved_requests,
    }


def _selected_physician_score(
    instances, all_physicians, selected_physician_ids, state, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
    *, return_components=False,
):
    """Exact additive official-score contribution for selected physicians."""
    selected_ids = set(selected_physician_ids)
    selected_physicians = [
        physician for physician in all_physicians if physician.id in selected_ids
    ]
    filtered_state = defaultdict(list, {
        instance_id: [pid for pid in physician_ids if pid in selected_ids]
        for instance_id, physician_ids in state.items()
    })
    instances_by_id = {instance.id: instance for instance in instances}
    physician_hours = defaultdict(lambda: Decimal('0'))
    physician_shifts = defaultdict(int)
    physician_night_shifts = defaultdict(int)
    request_score_total = Decimal('0')
    total_nights = 0
    total_weekends = 0

    for instance in instances:
        for _physician_id in state[instance.id]:
            if instance.shift_template.night_shift:
                total_nights += 1
            if instance.date.strftime('%A') in (instance.shift_template.weekend_days or []):
                total_weekends += 1
        for physician_id in filtered_state[instance.id]:
            physician_hours[physician_id] += _shift_hours(instance)
            physician_shifts[physician_id] += 1
            if instance.shift_template.night_shift:
                physician_night_shifts[physician_id] += 1
            contract = contract_by_physician.get(physician_id)
            if contract is not None:
                request_score, _violations, _rewards = _request_score(
                    _requests_for_shift(
                        requests_by_physician_date, physician_id, instance,
                    ),
                    contract,
                )
                request_score_total += request_score

    workload_rows = _workload_score_rows(
        selected_physicians, instances, filtered_state,
        physician_hours, physician_shifts, physician_night_shifts, targets,
    )
    workload_score = sum(
        (Decimal(row['score_contribution_exact']) for row in workload_rows),
        Decimal('0'),
    )
    underutilization_score = Decimal('0')

    for (physician_id, request_date), schedule_requests in requests_by_physician_date.items():
        if physician_id not in selected_ids:
            continue
        physician_instances = [
            instances_by_id[instance_id]
            for instance_id, physician_ids in filtered_state.items()
            if physician_id in physician_ids and instance_id in instances_by_id
        ]
        contract = contract_by_physician.get(physician_id)
        if contract is None:
            continue
        for schedule_request in schedule_requests:
            missed = False
            if schedule_request.request_type == ScheduleRequest.RequestType.DAY_ON:
                missed = not any(
                    instance.date == request_date for instance in physician_instances
                )
            elif schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_ON:
                template_ids = {
                    template.id for template in schedule_request.shift_templates.all()
                }
                missed = not any(
                    instance.date == request_date
                    and instance.shift_template_id in template_ids
                    for instance in physician_instances
                )
            if missed:
                request_score_total += _request_weight(contract, schedule_request.weight)

    validation = _validate_schedule(
        instances, selected_physicians, filtered_state,
        eligible_facilities_by_physician, minimum_rest_by_physician,
    )
    validation_score = (
        Decimal(validation.get('final_rest_penalty', 0))
        + Decimal(validation['final_overlap_violations']) * Decimal(OVERLAP_VIOLATION_PENALTY)
        + Decimal(validation['final_duplicate_violations']) * Decimal(OVERLAP_VIOLATION_PENALTY)
        + Decimal(validation['final_facility_ineligible_violations']) * Decimal(FACILITY_ELIGIBILITY_PENALTY)
        + Decimal(validation['final_inactive_physician_violations']) * Decimal(INACTIVE_PHYSICIAN_PENALTY)
    )
    physician_count = len(all_physicians)
    distribution_scores = _distribution_score(
        instances, selected_physicians, filtered_state,
        contract_by_physician, eligible_facilities_by_physician,
        default_weekend_target_override=(
            Decimal(total_weekends) / Decimal(physician_count)
            if physician_count else Decimal('0')
        ),
        default_night_target_override=(
            Decimal(total_nights) / Decimal(physician_count)
            if physician_count else Decimal('0')
        ),
        opportunity_state=state,
    )
    distribution_scores.pop('facility_distribution_score', None)
    distribution_scores.pop('time_distribution_score', None)
    component_scores = {
        'workload_score': workload_score,
        'request_score': request_score_total,
        'underutilization_score': underutilization_score,
        'validation_score': validation_score,
        'consecutive_days_score': distribution_scores.get(
            'consecutive_days_score', Decimal('0'),
        ),
        'circadian_score': distribution_scores.get(
            'circadian_score', Decimal('0'),
        ),
        'same_shift_score': distribution_scores.get(
            'same_shift_score', Decimal('0'),
        ),
        'shift_rule_score': distribution_scores.get(
            'shift_rule_score', Decimal('0'),
        ),
        'night_score': distribution_scores.get('night_score', Decimal('0')),
        'weekend_score': distribution_scores.get(
            'weekend_score', Decimal('0'),
        ),
    }
    total = (
        workload_score + request_score_total + underutilization_score
        + validation_score + sum(distribution_scores.values(), Decimal('0'))
    )
    if return_components:
        return {**component_scores, 'total_score': total}
    return total


def _selected_physician_score_delta(
    instances, physicians, state, trial_state, physician_ids, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
):
    before = _selected_physician_score(
        instances, physicians, physician_ids, state, targets,
        contract_by_physician, requests_by_physician_date,
        eligible_facilities_by_physician, minimum_rest_by_physician,
    )
    after = _selected_physician_score(
        instances, physicians, physician_ids, trial_state, targets,
        contract_by_physician, requests_by_physician_date,
        eligible_facilities_by_physician, minimum_rest_by_physician,
    )
    return after - before


def _optimizer_pairs(state, manual_pairs):
    pairs = []
    for instance_id, physician_ids in state.items():
        for physician_id in physician_ids:
            if (instance_id, physician_id) not in manual_pairs:
                pairs.append((instance_id, physician_id))
    return sorted(pairs)


def _bounded_pairwise_candidates(left_pairs, right_pairs, limit):
    """Keep traversal order without materializing the Cartesian neighborhood."""
    return islice((
        (left_instance_id, left_physician_id, right_instance_id, right_physician_id)
        for left_instance_id, left_physician_id in left_pairs
        for right_instance_id, right_physician_id in right_pairs
    ), max(0, limit))


def _project_workload_change(periods, day, hours, direction):
    """Ranking estimate only; accepted moves still require official full scoring."""
    delta = Decimal('0')
    for start, end, assigned, rule in periods:
        if not start <= day <= end:
            continue
        changed = assigned + direction * (Decimal('1') if rule['units'] == 'SHIFTS' else hours)

        def penalty(value):
            if rule['min_value'] is not None and value < rule['min_value']:
                return (rule['min_value'] - value) * rule['min_penalty_weight']
            if rule['max_value'] is not None and value > rule['max_value']:
                return (value - rule['max_value']) * rule['max_penalty_weight']
            return Decimal('0')

        delta += penalty(changed) - penalty(assigned)
    return delta


def _repair_workload_transfers(
    *, instances, physicians, state, manual_pairs, targets, contract_by_physician,
    requests_by_physician_date, eligible_facilities_by_physician,
    minimum_rest_by_physician, should_stop, candidate_limit=2000, on_improvement=None,
):
    """Revisit period-specific overload after every verified improving transfer."""
    by_id = {instance.id: instance for instance in instances}
    args = (targets, contract_by_physician, requests_by_physician_date,
            eligible_facilities_by_physician, minimum_rest_by_physician)
    scoring = _score_schedule(instances, physicians, state, *args)
    attempts = 0
    accepts = []
    reason = 'no_improving_transfer'

    def relevant(row, instance):
        return row['period_start'] <= instance.date.isoformat() <= row['period_end']

    while attempts < candidate_limit and not should_stop():
        rows = {row['physician_id']: row for row in scoring['workload_score_rows']}
        # Rows follow rule/window order, including simultaneously enforced periods.
        periods = {}
        for pid, row in rows.items():
            rules = [
                (start, end, _effective_workload_rule(rule, start, end))
                for rule in targets[pid].get('rules', [])
                for start, end in _period_windows(instances, rule['period_type'])
            ]
            periods[pid] = [
                (start, end, Decimal(str(result['assigned_value'])), rule)
                for (start, end, rule), result in zip(rules, row['rule_rows'])
            ]
        projections = {}

        def projection(pid, instance, direction):
            hours = _shift_hours(instance)
            key = (pid, instance.date, hours, direction)
            if key not in projections:
                projections[key] = _project_workload_change(
                    periods[pid], instance.date, hours, direction,
                )
            return projections[key]

        def candidates():
            for instance in instances:
                if should_stop():
                    return
                if instance.is_locked_open:
                    continue
                for donor in state[instance.id]:
                    if donor not in rows or (instance.id, donor) in manual_pairs:
                        continue
                    if not any(row['deviation_direction'] == 'above_maximum'
                               and relevant(row, instance) for row in rows[donor]['rule_rows']):
                        continue
                    removed = projection(donor, instance, -1)
                    for receiver in rows:
                        if should_stop():
                            return
                        if receiver in state[instance.id]:
                            continue
                        delta = removed + projection(receiver, instance, 1)
                        if delta < 0:
                            yield delta, instance.id, donor, receiver

        # Keep memory bounded rather than materializing the transfer neighborhood.
        ranked = nsmallest(candidate_limit - attempts, candidates())
        accepted = False
        for predicted_delta, instance_id, donor, receiver in ranked:
            instance = by_id[instance_id]
            if should_stop() or attempts >= candidate_limit:
                break
            attempts += 1
            if not _can_assign_in_state(
                state, by_id, instance, receiver,
                eligible_facilities_by_physician, minimum_rest_by_physician,
            ):
                continue
            trial = _copy_state(state)
            _replace_in_state(trial, instance.id, donor, receiver)
            delta = _selected_physician_score_delta(
                instances, physicians, state, trial, {donor, receiver}, *args,
            )
            if delta >= 0 or should_stop():
                continue
            verified = _score_schedule(instances, physicians, trial, *args)
            if (_has_hard_invalids(verified) or verified['score'] >= scoring['score']
                    or verified['breakdown']['workload_score'] >= scoring['breakdown']['workload_score']):
                continue
            accepts.append({
                'shift_instance_id': instance.id, 'from_physician_id': donor,
                'to_physician_id': receiver, 'score_before': float(scoring['score']),
                'score_after': float(verified['score']),
                'predicted_workload_delta': float(predicted_delta),
            })
            state, scoring = trial, verified
            if on_improvement is not None:
                on_improvement(state, scoring)
            accepted = True
            break
        if not accepted:
            break
    if should_stop():
        reason = 'time_budget'
    elif attempts >= candidate_limit:
        reason = 'candidate_budget'
    return state, scoring, {'attempts': attempts, 'accepts': accepts, 'stopped_reason': reason}


def _run_productive_repair_rounds(repair, *, state, elapsed, deadline,
                                  candidate_limit, round_seconds=4, max_rounds=5, stop_requested=None, **kwargs):
    """Renew a short time slice only after progress; never exceed the shared deadline."""
    started = elapsed()
    debug = {'attempts': 0, 'accepts': [], 'rounds': [], 'stopped_reason': 'time_budget'}
    scoring = None
    for _ in range(max_rounds):
        now = elapsed()
        remaining = candidate_limit - debug['attempts']
        if now >= deadline or remaining <= 0 or (stop_requested is not None and stop_requested()):
            break
        round_deadline = min(deadline, now + round_seconds)
        state, scoring, result = repair(
            state=state, candidate_limit=remaining,
            should_stop=lambda: elapsed() >= round_deadline or (stop_requested is not None and stop_requested()), **kwargs,
        )
        debug['attempts'] += result['attempts']
        debug['accepts'].extend(result['accepts'])
        debug['rounds'].append({
            'runtime_seconds': elapsed() - now, 'attempts': result['attempts'],
            'improvements': len(result['accepts']), 'stopped_reason': result['stopped_reason'],
        })
        debug['stopped_reason'] = result['stopped_reason']
        if not result['accepts'] or result['stopped_reason'] != 'time_budget':
            break
    if debug['attempts'] >= candidate_limit:
        debug['stopped_reason'] = 'candidate_budget'
    elif elapsed() >= deadline:
        debug['stopped_reason'] = 'time_budget'
    elif len(debug['rounds']) == max_rounds and debug['stopped_reason'] == 'time_budget':
        debug['stopped_reason'] = 'round_budget'
    debug['runtime_seconds'] = elapsed() - started
    return state, scoring, debug


def _repair_night_minimum_distribution(
    *, instances, physicians, state, manual_pairs, targets, contract_by_physician,
    requests_by_physician_date, eligible_facilities_by_physician,
    minimum_rest_by_physician, should_stop, candidate_limit=500, on_improvement=None,
):
    """Move nights toward contract minimum deficits using verified legal improvements."""
    by_id = {instance.id: instance for instance in instances}
    locked_open = {instance.id for instance in instances if instance.is_locked_open}
    args = (targets, contract_by_physician, requests_by_physician_date,
            eligible_facilities_by_physician, minimum_rest_by_physician)
    scoring = _score_schedule(instances, physicians, state, *args)
    attempts, accepts = 0, []

    def covers(row, instance):
        day = instance.date.isoformat()
        return row['period_start'] <= day <= row['period_end']

    while attempts < candidate_limit and not should_stop():
        status = _night_minimum_status(
            instances, physicians, state, contract_by_physician,
        )
        under_rows = status['physicians_under_night_minimum']
        over_rows = status['physicians_over_night_minimum']
        if not under_rows or not over_rows:
            break

        night_pairs = [
            (instance_id, physician_id)
            for instance_id, physician_id in _optimizer_pairs(state, manual_pairs)
            if instance_id not in locked_open
            and by_id[instance_id].shift_template.night_shift
        ]
        non_night_pairs = [
            (instance_id, physician_id)
            for instance_id, physician_id in _optimizer_pairs(state, manual_pairs)
            if instance_id not in locked_open
            and not by_id[instance_id].shift_template.night_shift
        ]
        candidates = []
        for night_instance_id, donor in night_pairs:
            night_instance = by_id[night_instance_id]
            donor_surplus = max(
                (row['actual'] - row['minimum'] for row in over_rows
                 if row['physician_id'] == donor and covers(row, night_instance)),
                default=0,
            )
            if donor_surplus <= 0:
                continue
            for under_row in under_rows:
                receiver = under_row['physician_id']
                if receiver == donor or receiver in state[night_instance_id]:
                    continue
                if not covers(under_row, night_instance):
                    continue
                deficit = under_row['minimum'] - under_row['actual']
                priority = (-deficit * under_row['penalty_weight'], -donor_surplus,
                            night_instance_id, donor, receiver)
                candidates.append((priority, night_instance_id, donor, receiver, None))
                for non_night_instance_id, owner in non_night_pairs:
                    if owner == receiver:
                        candidates.append((priority, night_instance_id, donor, receiver,
                                           non_night_instance_id))
        candidates.sort(key=lambda item: item[0])

        accepted = False
        for _, night_instance_id, donor, receiver, non_night_instance_id in candidates:
            if attempts >= candidate_limit or should_stop():
                break
            attempts += 1
            night_instance = by_id[night_instance_id]
            trial = _copy_state(state)
            _replace_in_state(trial, night_instance_id, donor, receiver)
            if not _can_assign_in_state(
                trial, by_id, night_instance, receiver,
                eligible_facilities_by_physician, minimum_rest_by_physician,
                exclude_instance_id=night_instance_id,
            ):
                continue
            move_kind = 'reassignment'
            if non_night_instance_id is not None:
                non_night_instance = by_id[non_night_instance_id]
                _replace_in_state(trial, non_night_instance_id, receiver, donor)
                if not _can_assign_in_state(
                    trial, by_id, non_night_instance, donor,
                    eligible_facilities_by_physician, minimum_rest_by_physician,
                    exclude_instance_id=non_night_instance_id,
                ):
                    continue
                move_kind = 'exchange'
            verified = _score_schedule(instances, physicians, trial, *args)
            if _has_hard_invalids(verified) or verified['score'] >= scoring['score']:
                continue
            accepts.append({
                'kind': move_kind,
                'night_shift_instance_id': night_instance_id,
                'non_night_shift_instance_id': non_night_instance_id,
                'from_physician_id': donor,
                'to_physician_id': receiver,
                'score_before': float(scoring['score']),
                'score_after': float(verified['score']),
            })
            state, scoring = trial, verified
            if on_improvement is not None:
                on_improvement(state, scoring)
            accepted = True
            break
        if not accepted:
            break

    reason = 'no_improving_move'
    if should_stop():
        reason = 'time_budget'
    elif attempts >= candidate_limit:
        reason = 'candidate_budget'
    return state, scoring, {
        'attempts': attempts, 'accepts': accepts, 'stopped_reason': reason,
    }


def _night_minimum_reassignment_candidates(
    instances, physicians, state, manual_pairs, contract_by_physician,
    candidate_limit=500,
):
    """Return V1's night-minimum donor/receiver reassignment targets."""
    by_id = {instance.id: instance for instance in instances}
    locked_open = {instance.id for instance in instances if instance.is_locked_open}
    status = _night_minimum_status(
        instances, physicians, state, contract_by_physician,
    )
    under_rows = status['physicians_under_night_minimum']
    over_rows = status['physicians_over_night_minimum']
    if not under_rows or not over_rows:
        return []

    def covers(row, instance):
        day = instance.date.isoformat()
        return row['period_start'] <= day <= row['period_end']

    candidates = []
    for night_instance_id, donor in _optimizer_pairs(state, manual_pairs):
        if night_instance_id in locked_open:
            continue
        night_instance = by_id[night_instance_id]
        if not night_instance.shift_template.night_shift:
            continue
        donor_surplus = max(
            (
                row['actual'] - row['minimum']
                for row in over_rows
                if row['physician_id'] == donor and covers(row, night_instance)
            ),
            default=0,
        )
        if donor_surplus <= 0:
            continue
        for under_row in under_rows:
            receiver = under_row['physician_id']
            if (
                receiver == donor
                or receiver in state[night_instance_id]
                or not covers(under_row, night_instance)
            ):
                continue
            deficit = under_row['minimum'] - under_row['actual']
            candidates.append((
                (
                    -deficit * under_row['penalty_weight'],
                    -donor_surplus,
                    night_instance_id,
                    donor,
                    receiver,
                ),
                night_instance_id,
                donor,
                receiver,
            ))
    candidates.sort(key=lambda row: row[0])
    return [
        {
            'source': 'night_minimum',
            'instance_id': instance_id,
            'old_physician_id': donor,
            'new_physician_id': receiver,
        }
        for _priority, instance_id, donor, receiver in candidates[
            :max(int(candidate_limit), 0)
        ]
    ]


def _repair_night_spacing_swaps(
    *, instances, physicians, state, manual_pairs, targets, contract_by_physician,
    requests_by_physician_date, eligible_facilities_by_physician,
    minimum_rest_by_physician, should_stop, candidate_limit=500, maximum_only=False, on_improvement=None,
):
    """Bounded recovery or maximum repairs; preserve workload and official validity."""
    by_id = {instance.id: instance for instance in instances}
    locked_open = {instance.id for instance in instances if instance.is_locked_open}
    groups = defaultdict(list)
    for instance in instances:
        groups[(instance.date.year, instance.date.month, _shift_hours(instance))].append(instance)
    args = (targets, contract_by_physician, requests_by_physician_date,
            eligible_facilities_by_physician, minimum_rest_by_physician)
    scoring = _score_schedule(instances, physicians, state, *args)
    attempts, accepts = 0, []
    while attempts < candidate_limit and not should_stop():
        report = _night_violation_report(instances, physicians, state, contract_by_physician)
        maximum_excess = sum(max(0, row['actual_value'] - row['configured_limit'])
                             for row in report['night_violations']
                             if row['violation_type'] == 'NIGHT_OVER_MAXIMUM') if maximum_only else 0
        night_counts = Counter(pid for instance in instances if instance.shift_template.night_shift
                               for pid in state[instance.id]) if maximum_only else {}
        sources = {}
        for row in report['night_violations']:
            kinds = ('NIGHT_OVER_MAXIMUM',) if maximum_only else (
                'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT',
                'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK',
            )
            if row['violation_type'] not in kinds:
                continue
            for sid in row.get('shift_instance_ids', []):
                pair = (sid, row['physician_id'])
                if sid in by_id and pair not in manual_pairs and sid not in locked_open:
                    sources[pair] = sources.get(pair, Decimal('0')) + Decimal(str(row['penalty']))
        accepted = False
        visited = set()
        for (sid, donor), _ in sorted(sources.items(), key=lambda item: (-item[1], item[0])):
            left = by_id[sid]
            if donor not in state[sid]:
                continue
            if maximum_only and not left.shift_template.night_shift:
                continue
            candidates = groups[(left.date.year, left.date.month, _shift_hours(left))]
            if maximum_only:
                candidates = sorted(
                    (right for right in candidates if not right.shift_template.night_shift),
                    key=lambda right: (min((night_counts[pid] for pid in state[right.id]), default=0),
                                       abs((right.date - left.date).days), right.id),
                )
            for right in candidates:
                if right.id == sid or right.id in locked_open:
                    continue
                for receiver in state[right.id]:
                    if should_stop() or attempts >= candidate_limit:
                        break
                    if receiver == donor or (right.id, receiver) in manual_pairs:
                        continue
                    key = tuple(sorted(((sid, donor), (right.id, receiver))))
                    if key in visited:
                        continue
                    visited.add(key)
                    attempts += 1
                    result = evaluate_plateau_pairwise_swap(
                        instances=instances, physicians=physicians, state=state,
                        instances_by_id=by_id, manual_pairs=manual_pairs,
                        locked_open_instance_ids=locked_open, targets=targets,
                        contract_by_physician=contract_by_physician,
                        requests_by_physician_date=requests_by_physician_date,
                        eligible_facilities_by_physician=eligible_facilities_by_physician,
                        minimum_rest_by_physician=minimum_rest_by_physician,
                        current_score=scoring['score'], left_instance_id=sid,
                        left_physician_id=donor, right_instance_id=right.id,
                        right_physician_id=receiver,
                    )
                    verified = result.get('scoring')
                    if (not result.get('legal') or not verified or _has_hard_invalids(verified)
                            or verified['score'] >= scoring['score']
                            or verified['breakdown']['night_score'] >= scoring['breakdown']['night_score']
                            or verified['breakdown']['workload_score'] > scoring['breakdown']['workload_score']):
                        continue
                    if maximum_only:
                        trial_report = _night_violation_report(
                            instances, physicians, result['state'], contract_by_physician,
                        )
                        trial_excess = sum(max(0, row['actual_value'] - row['configured_limit'])
                                           for row in trial_report['night_violations']
                                           if row['violation_type'] == 'NIGHT_OVER_MAXIMUM')
                        if trial_excess >= maximum_excess:
                            continue
                    accepts.append({
                        'left_instance_id': sid, 'right_instance_id': right.id,
                        'left_physician_id': donor, 'right_physician_id': receiver,
                        'score_before': float(scoring['score']), 'score_after': float(verified['score']),
                        'night_delta': float(verified['breakdown']['night_score'] - scoring['breakdown']['night_score']),
                    })
                    state, scoring = result['state'], verified
                    if on_improvement is not None:
                        on_improvement(state, scoring)
                    accepted = True
                    break
                if accepted or should_stop() or attempts >= candidate_limit:
                    break
            if accepted or should_stop() or attempts >= candidate_limit:
                break
        if not accepted:
            break
    reason = 'time_budget' if should_stop() else ('candidate_budget' if attempts >= candidate_limit else 'no_improving_swap')
    return state, scoring, {'attempts': attempts, 'accepts': accepts, 'stopped_reason': reason}


def _round_robin_candidates(streams):
    pending = deque(iter(stream) for stream in streams)
    while pending:
        stream = pending.popleft()
        try:
            candidate = next(stream)
        except StopIteration:
            continue
        yield candidate
        pending.append(stream)


def _repair_recovery_day_swaps(
    *, instances, physicians, state, manual_pairs, targets, contract_by_physician,
    requests_by_physician_date, eligible_facilities_by_physician,
    minimum_rest_by_physician, should_stop, candidate_limit=600, on_improvement=None,
):
    """Try nearby equal-hour day swaps fairly across recovery-conflict physicians."""
    by_id = {x.id: x for x in instances}
    locked_open = {x.id for x in instances if x.is_locked_open}
    groups = defaultdict(list)
    for x in instances:
        if not x.shift_template.night_shift:
            groups[(x.date.year, x.date.month, _shift_hours(x))].append(x)
    args = (targets, contract_by_physician, requests_by_physician_date,
            eligible_facilities_by_physician, minimum_rest_by_physician)
    scoring = _score_schedule(instances, physicians, state, *args)
    attempts, accepts = 0, []
    last_donor = None
    while attempts < candidate_limit and not should_stop():
        sources = defaultdict(set)
        for row in _night_violation_report(instances, physicians, state, contract_by_physician)['night_violations']:
            if row['violation_type'] != 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT':
                continue
            sid = (row.get('next_assignment') or {}).get('shift_instance_id')
            pid = row['physician_id']
            if (sid in by_id and not by_id[sid].shift_template.night_shift
                    and sid not in locked_open and (sid, pid) not in manual_pairs
                    and pid in state[sid]):
                sources[pid].add(sid)

        def source_candidates(pid, sid):
            left = by_id[sid]
            candidates = groups[(left.date.year, left.date.month, _shift_hours(left))]
            for right in sorted(candidates, key=lambda x: (abs((x.date - left.date).days), x.id)):
                if should_stop():
                    return
                if right.date == left.date or right.id in locked_open:
                    continue
                for receiver in state[right.id]:
                    if receiver != pid and (right.id, receiver) not in manual_pairs:
                        yield sid, pid, right.id, receiver

        # One candidate per physician per cycle; also rotate their own conflicts.
        pids = sorted(sources)
        if last_donor in pids:
            offset = pids.index(last_donor) + 1
            pids = pids[offset:] + pids[:offset]
        def physician_candidates(pid):
            return _round_robin_candidates(source_candidates(pid, sid) for sid in sorted(sources[pid]))

        streams = [physician_candidates(pid) for pid in pids]
        visited = set()
        accepted = False
        for sid, donor, rid, receiver in _round_robin_candidates(streams):
            if should_stop() or attempts >= candidate_limit:
                break
            key = tuple(sorted(((sid, donor), (rid, receiver))))
            if key in visited:
                continue
            visited.add(key)
            attempts += 1
            result = evaluate_plateau_pairwise_swap(
                instances=instances, physicians=physicians, state=state,
                instances_by_id=by_id, manual_pairs=manual_pairs,
                locked_open_instance_ids=locked_open, targets=targets,
                contract_by_physician=contract_by_physician,
                requests_by_physician_date=requests_by_physician_date,
                eligible_facilities_by_physician=eligible_facilities_by_physician,
                minimum_rest_by_physician=minimum_rest_by_physician,
                current_score=scoring['score'], left_instance_id=sid,
                left_physician_id=donor, right_instance_id=rid, right_physician_id=receiver,
            )
            verified = result.get('scoring')
            if (not result.get('legal') or not verified or _has_hard_invalids(verified)
                    or verified['score'] >= scoring['score']
                    or verified['breakdown']['night_score'] >= scoring['breakdown']['night_score']
                    or verified['breakdown']['workload_score'] > scoring['breakdown']['workload_score']):
                continue
            accepts.append({'left_instance_id': sid, 'right_instance_id': rid,
                            'left_physician_id': donor, 'right_physician_id': receiver,
                            'score_before': float(scoring['score']), 'score_after': float(verified['score'])})
            state, scoring = result['state'], verified
            if on_improvement is not None:
                on_improvement(state, scoring)
            last_donor = donor
            accepted = True
            break
        if not accepted:
            break
    reason = 'time_budget' if should_stop() else ('candidate_budget' if attempts >= candidate_limit else 'no_improving_swap')
    return state, scoring, {'attempts': attempts, 'accepts': accepts, 'stopped_reason': reason}


def _copy_state(state):
    copied = defaultdict(list)
    for instance_id, physician_ids in state.items():
        copied[instance_id] = list(physician_ids)
    return copied


def _physician_workload_rows(physician_ids, scoring, targets):
    rows = []
    for physician_id in physician_ids:
        target = targets[physician_id]
        workload_value = _workload_value(
            target,
            scoring['physician_hours'],
            scoring['physician_shifts'],
            physician_id,
        )
        rows.append((workload_value - (target['target'] or Decimal('0')), physician_id))
    return rows


def _middle_out(items):
    if not items:
        return []
    middle = len(items) // 2
    ordered = [items[middle]]
    for offset in range(1, len(items)):
        left = middle - offset
        right = middle + offset
        if left >= 0:
            ordered.append(items[left])
        if right < len(items):
            ordered.append(items[right])
    return ordered


def _same_shift_break_candidates(instances, physicians, state, manual_pairs, contract_by_physician):
    candidates = []
    _score, violations = _same_shift_violation_report(
        instances,
        physicians,
        state,
        contract_by_physician,
    )
    for violation in violations:
        physician_id = violation['physician_id']
        movable_instance_ids = [
            instance_id
            for instance_id in violation['shift_instance_ids']
            if (instance_id, physician_id) not in manual_pairs
        ]
        for instance_id in _middle_out(movable_instance_ids):
            candidates.append((physician_id, instance_id))
    return candidates


def _request_repair_candidates(instances, physicians, state, manual_pairs, contract_by_physician, requests_by_physician_date):
    rows = _request_scoring_rows(
        instances,
        physicians,
        state,
        contract_by_physician,
        requests_by_physician_date,
    )
    candidates = []
    for row in rows:
        if row['violation_type'] not in {'REQUEST_DAY_OFF_VIOLATION', 'REQUEST_SHIFT_OFF_VIOLATION'}:
            continue
        for instance_id in row.get('shift_instance_ids') or []:
            physician_id = row['physician_id']
            if (instance_id, physician_id) in manual_pairs:
                continue
            candidates.append(
                (
                    -Decimal(str(row.get('penalty', 0))),
                    physician_id,
                    instance_id,
                )
            )

    # Unmet request-on rows do not refer to an existing assignment, so they
    # cannot be handled by the violation-row loop above. Add the current owner
    # of each matching shift as a reassignment source. This is especially
    # important for FIXED requests: increasing their penalty is otherwise
    # ineffective because the optimizer never proposes the requested move.
    instances_by_date = defaultdict(list)
    for instance in instances:
        instances_by_date[instance.date].append(instance)
    for (physician_id, request_date), schedule_requests in requests_by_physician_date.items():
        contract = contract_by_physician.get(physician_id)
        if contract is None or getattr(contract, 'manual_assignment_only', False):
            continue
        for schedule_request in schedule_requests:
            if schedule_request.request_type not in {
                ScheduleRequest.RequestType.DAY_ON,
                ScheduleRequest.RequestType.SHIFT_ON,
            }:
                continue
            matching_instances = instances_by_date.get(request_date, [])
            if schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_ON:
                template_ids = {
                    template.id for template in schedule_request.shift_templates.all()
                }
                matching_instances = [
                    instance for instance in matching_instances
                    if instance.shift_template_id in template_ids
                ]
            if any(physician_id in state[instance.id] for instance in matching_instances):
                continue
            penalty = _request_weight(contract, schedule_request.weight)
            if (
                penalty <= 0
                and schedule_request.weight != ScheduleRequest.Weight.FIXED
            ):
                continue
            for instance in matching_instances:
                for current_owner_id in state[instance.id]:
                    if (instance.id, current_owner_id) in manual_pairs:
                        continue
                    candidates.append((-penalty, current_owner_id, instance.id))

    result = []
    seen = set()
    for _penalty, physician_id, instance_id in sorted(candidates):
        key = (physician_id, instance_id)
        if key in seen:
            continue
        seen.add(key)
        result.append(key)
    return result


def _request_on_repair_candidates(instances, state, manual_pairs, contract_by_physician, requests_by_physician_date):
    """Return unmet request-on moves while retaining the intended recipient."""
    instances_by_date = defaultdict(list)
    for instance in instances:
        instances_by_date[instance.date].append(instance)

    candidates = []
    for (physician_id, request_date), schedule_requests in requests_by_physician_date.items():
        contract = contract_by_physician.get(physician_id)
        if contract is None or getattr(contract, 'manual_assignment_only', False):
            continue
        for schedule_request in schedule_requests:
            if schedule_request.request_type not in {
                ScheduleRequest.RequestType.DAY_ON,
                ScheduleRequest.RequestType.SHIFT_ON,
            }:
                continue
            matching_instances = instances_by_date.get(request_date, [])
            if schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_ON:
                template_ids = {
                    template.id for template in schedule_request.shift_templates.all()
                }
                matching_instances = [
                    instance for instance in matching_instances
                    if instance.shift_template_id in template_ids
                ]
            if any(physician_id in state[instance.id] for instance in matching_instances):
                continue
            penalty = _request_weight(contract, schedule_request.weight)
            if (
                penalty <= 0
                and schedule_request.weight != ScheduleRequest.Weight.FIXED
            ):
                continue
            for instance in matching_instances:
                for current_owner_id in state[instance.id]:
                    if (instance.id, current_owner_id) in manual_pairs:
                        continue
                    candidates.append(
                        (-penalty, physician_id, current_owner_id, instance.id)
                    )

    result = []
    seen = set()
    for _penalty, physician_id, current_owner_id, instance_id in sorted(candidates):
        key = (physician_id, current_owner_id, instance_id)
        if key in seen:
            continue
        seen.add(key)
        result.append(key)
    return result


def _fixed_request_on_unmet_count(instances, state, requests_by_physician_date):
    """Count unmet FIXED day/shift-on requests for lexicographic optimization."""
    instances_by_id = {instance.id: instance for instance in instances}
    assigned_by_physician = defaultdict(list)
    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None:
            continue
        for physician_id in physician_ids:
            assigned_by_physician[physician_id].append(instance)

    unmet = 0
    for (physician_id, request_date), schedule_requests in requests_by_physician_date.items():
        physician_instances = assigned_by_physician.get(physician_id, ())
        for schedule_request in schedule_requests:
            if schedule_request.weight != ScheduleRequest.Weight.FIXED:
                continue
            if schedule_request.request_type == ScheduleRequest.RequestType.DAY_ON:
                satisfied = any(instance.date == request_date for instance in physician_instances)
            elif schedule_request.request_type == ScheduleRequest.RequestType.SHIFT_ON:
                template_ids = {template.id for template in schedule_request.shift_templates.all()}
                satisfied = any(
                    instance.date == request_date and instance.shift_template_id in template_ids
                    for instance in physician_instances
                )
            else:
                continue
            if not satisfied:
                unmet += 1
    return unmet


def _workload_repair_candidates(instances, state, manual_pairs, scoring):
    rows = scoring.get('workload_score_rows', [])
    by_physician = {row['physician_id']: row for row in rows}
    over_rows = [
        row for row in rows
        if row.get('deviation_direction') == 'above_maximum'
    ]
    receiver_rows = [
        row for row in rows
        if row.get('deviation_direction') in {'below_minimum', 'inside_range'}
    ]
    over_ids = {row['physician_id'] for row in over_rows}
    receiver_ids = {row['physician_id'] for row in receiver_rows}
    receiver_priority = {
        row['physician_id']: (
            0 if row.get('deviation_direction') == 'below_minimum' else 1,
            -Decimal(str(row.get('score_contribution_exact', row.get('score_contribution', 0)))),
            Decimal(str(row.get('assigned_hours', 0))),
            row['physician_id'],
        )
        for row in receiver_rows
    }
    candidates = []
    for instance in sorted(instances, key=lambda item: (-_shift_hours(item), item.date, item.id)):
        for physician_id in state[instance.id]:
            if physician_id not in over_ids:
                continue
            if (instance.id, physician_id) in manual_pairs:
                continue
            for receiver_id in sorted(
                receiver_ids,
                key=lambda item: (
                    -Decimal(str(by_physician.get(physician_id, {}).get('score_contribution_exact', 0))),
                    receiver_priority.get(item, (2, Decimal('0'), Decimal('0'), item)),
                ),
            ):
                if receiver_id == physician_id:
                    continue
                candidates.append((physician_id, receiver_id, instance.id))
    return candidates


def _workload_range_counts(scoring):
    rows = scoring.get('workload_score_rows', [])
    return {
        'over': sum(1 for row in rows if row.get('deviation_direction') == 'above_maximum'),
        'under': sum(1 for row in rows if row.get('deviation_direction') == 'below_minimum'),
    }


def _workload_repair_swap_candidates(instances, state, manual_pairs, scoring):
    rows = scoring.get('workload_score_rows', [])
    over_rows = sorted(
        [
            row for row in rows
            if row.get('deviation_direction') == 'above_maximum'
        ],
        key=lambda row: (
            -Decimal(str(row.get('score_contribution_exact', row.get('score_contribution', 0)))),
            -Decimal(str(row.get('assigned_hours', 0))),
            row['physician_id'],
        ),
    )
    receiver_rows = sorted(
        [
            row for row in rows
            if row.get('deviation_direction') in {'below_minimum', 'inside_range'}
        ],
        key=lambda row: (
            0 if row.get('deviation_direction') == 'below_minimum' else 1,
            -Decimal(str(row.get('score_contribution_exact', row.get('score_contribution', 0)))),
            Decimal(str(row.get('assigned_hours', 0))),
            row['physician_id'],
        ),
    )
    over_ids = {row['physician_id'] for row in over_rows}
    receiver_ids = {row['physician_id'] for row in receiver_rows}
    assignments_by_physician = defaultdict(list)
    for instance_id, physician_id in _optimizer_pairs(state, manual_pairs):
        if physician_id not in over_ids and physician_id not in receiver_ids:
            continue
        instance = next((item for item in instances if item.id == instance_id), None)
        if instance is None:
            continue
        assignments_by_physician[physician_id].append(instance)

    candidates = []
    for over_row in over_rows:
        over_id = over_row['physician_id']
        over_instances = sorted(
            assignments_by_physician.get(over_id, []),
            key=lambda item: (-_shift_hours(item), item.date, item.id),
        )
        for receiver_row in receiver_rows:
            receiver_id = receiver_row['physician_id']
            if receiver_id == over_id:
                continue
            receiver_instances = sorted(
                assignments_by_physician.get(receiver_id, []),
                key=lambda item: (_shift_hours(item), item.date, item.id),
            )
            for over_instance in over_instances:
                over_hours = _shift_hours(over_instance)
                for receiver_instance in receiver_instances:
                    if over_instance.id == receiver_instance.id:
                        continue
                    if over_hours <= _shift_hours(receiver_instance):
                        continue
                    candidates.append((over_id, receiver_id, over_instance.id, receiver_instance.id))
    return candidates


def _consecutive_day_break_candidates(state, instances_by_id, manual_pairs, contract_by_physician):
    candidates = []
    dates_by_physician = defaultdict(lambda: defaultdict(list))
    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None:
            continue
        for physician_id in physician_ids:
            dates_by_physician[physician_id][instance.date].append(instance)

    for physician_id, instances_by_date in dates_by_physician.items():
        contract = contract_by_physician.get(physician_id)
        if contract is None:
            continue
        settings = contract.workload_settings if isinstance(contract.workload_settings, dict) else {}
        max_streak_value = _decimal_or_none(settings.get('max_days_in_row'))
        penalty_value = _decimal_or_none(settings.get('max_days_in_row_penalty_weight'))
        if (
            max_streak_value is None or max_streak_value <= 0
            or penalty_value is None or penalty_value <= 0
        ):
            continue
        max_streak = max(int(max_streak_value), 1)
        streak_dates = []
        previous_date = None
        for current_date in sorted(instances_by_date):
            if previous_date is None or current_date == previous_date + timedelta(days=1):
                streak_dates.append(current_date)
            else:
                if len(streak_dates) > max_streak:
                    for streak_date in _middle_out(streak_dates):
                        movable = [
                            item for item in instances_by_date[streak_date]
                            if (item.id, physician_id) not in manual_pairs
                        ]
                        candidates.extend((physician_id, item.id) for item in _middle_out(movable))
                streak_dates = [current_date]
            previous_date = current_date
        if len(streak_dates) > max_streak:
            for streak_date in _middle_out(streak_dates):
                movable = [
                    item for item in instances_by_date[streak_date]
                    if (item.id, physician_id) not in manual_pairs
                ]
                candidates.extend((physician_id, item.id) for item in _middle_out(movable))
    return candidates


def _repair_general_constraint_reassignments(
    *, instances, physicians, state, manual_pairs, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
    should_stop=lambda: False, candidate_limit=600, on_improvement=None,
):
    """Revisit non-night constraints during extended search.

    Sources are constraint-specific, but acceptance uses the complete score so
    improving one rule cannot make the overall schedule worse.
    """
    current = _copy_state(state)
    instances_by_id = {instance.id: instance for instance in instances}
    current_scoring = _score_schedule(
        instances, physicians, current, targets, contract_by_physician,
        requests_by_physician_date, eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    source_groups = (
        ('request', _request_repair_candidates(
            instances, physicians, current, manual_pairs, contract_by_physician,
            requests_by_physician_date)),
        ('weekend', _weekend_repair_candidates(
            instances, physicians, current, manual_pairs,
            contract_by_physician)),
        ('same_shift', _same_shift_break_candidates(
            instances, physicians, current, manual_pairs, contract_by_physician)),
        ('consecutive_days', _consecutive_day_break_candidates(
            current, instances_by_id, manual_pairs, contract_by_physician)),
    )
    sources, seen = [], set()
    for source_kind, candidates in source_groups:
        for physician_id, instance_id in candidates:
            key = (physician_id, instance_id)
            if key not in seen:
                seen.add(key)
                sources.append((source_kind, physician_id, instance_id))

    debug = {'attempts': 0, 'legal_candidates': 0, 'scored_candidates': 0,
             'accepts': [], 'stopped_reason': 'candidates_exhausted',
             'source_counts': {name: len(rows) for name, rows in source_groups}}
    physician_ids = sorted(physician.id for physician in physicians)
    for source_kind, from_physician_id, instance_id in sources:
        if should_stop() or debug['attempts'] >= candidate_limit:
            debug['stopped_reason'] = 'runtime_or_candidate_limit'
            break
        instance = instances_by_id.get(instance_id)
        if instance is None or from_physician_id not in current[instance_id]:
            continue
        if (instance_id, from_physician_id) in manual_pairs:
            continue
        for to_physician_id in physician_ids:
            if should_stop() or debug['attempts'] >= candidate_limit:
                debug['stopped_reason'] = 'runtime_or_candidate_limit'
                break
            if to_physician_id == from_physician_id or to_physician_id in current[instance_id]:
                continue
            debug['attempts'] += 1
            trial = _copy_state(current)
            _replace_in_state(trial, instance_id, from_physician_id, to_physician_id)
            if not _can_assign_in_state(
                trial, instances_by_id, instance, to_physician_id,
                eligible_facilities_by_physician, minimum_rest_by_physician,
                exclude_instance_id=instance_id,
            ):
                continue
            debug['legal_candidates'] += 1
            trial_scoring = _score_schedule(
                instances, physicians, trial, targets, contract_by_physician,
                requests_by_physician_date, eligible_facilities_by_physician,
                minimum_rest_by_physician,
            )
            debug['scored_candidates'] += 1
            if trial_scoring['score'] >= current_scoring['score']:
                continue
            debug['accepts'].append({
                'source': source_kind, 'shift_instance_id': instance_id,
                'from_physician_id': from_physician_id,
                'to_physician_id': to_physician_id,
                'score_before': float(current_scoring['score']),
                'score_after': float(trial_scoring['score']),
            })
            current, current_scoring = trial, trial_scoring
            if on_improvement:
                on_improvement(current, current_scoring)
            break
    return current, current_scoring, debug


def _repair_general_constraint_swaps(
    *, instances, physicians, state, manual_pairs, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
    should_stop=lambda: False, candidate_limit=600, on_improvement=None,
):
    """Exchange two movable assignments to escape single-move local minima.

    Constraint reports identify promising source assignments; legality and the
    complete objective decide whether an exchange is accepted.
    """
    current = _copy_state(state)
    instances_by_id = {instance.id: instance for instance in instances}
    current_scoring = _score_schedule(
        instances, physicians, current, targets, contract_by_physician,
        requests_by_physician_date, eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    source_groups = (
        ('request', _request_repair_candidates(
            instances, physicians, current, manual_pairs, contract_by_physician,
            requests_by_physician_date)),
        ('weekend', _weekend_repair_candidates(
            instances, physicians, current, manual_pairs,
            contract_by_physician)),
        ('same_shift', _same_shift_break_candidates(
            instances, physicians, current, manual_pairs, contract_by_physician)),
        ('consecutive_days', _consecutive_day_break_candidates(
            current, instances_by_id, manual_pairs, contract_by_physician)),
    )
    sources, seen = [], set()
    for source_kind, candidates in source_groups:
        for physician_id, instance_id in candidates:
            key = (physician_id, instance_id)
            if key not in seen:
                seen.add(key)
                sources.append((source_kind, physician_id, instance_id))

    assignments_by_physician = defaultdict(list)
    for instance_id, physician_ids in current.items():
        instance = instances_by_id.get(instance_id)
        if instance is None:
            continue
        for physician_id in physician_ids:
            if (instance_id, physician_id) not in manual_pairs:
                assignments_by_physician[physician_id].append(instance)

    debug = {'attempts': 0, 'accepts': [], 'stopped_reason': 'candidates_exhausted',
             'source_counts': {name: len(rows) for name, rows in source_groups}}
    physician_ids = sorted(physician.id for physician in physicians)
    for source_kind, left_physician_id, left_instance_id in sources:
        if should_stop() or debug['attempts'] >= candidate_limit:
            debug['stopped_reason'] = 'runtime_or_candidate_limit'
            break
        left_instance = instances_by_id.get(left_instance_id)
        if left_instance is None or left_physician_id not in current[left_instance_id]:
            continue
        if (left_instance_id, left_physician_id) in manual_pairs:
            continue
        for right_physician_id in physician_ids:
            if should_stop() or debug['attempts'] >= candidate_limit:
                debug['stopped_reason'] = 'runtime_or_candidate_limit'
                break
            if right_physician_id == left_physician_id or right_physician_id in current[left_instance_id]:
                continue
            right_instances = sorted(
                assignments_by_physician.get(right_physician_id, ()),
                key=lambda item: (
                    abs(_shift_hours(item) - _shift_hours(left_instance)),
                    abs((item.date - left_instance.date).days),
                    item.id,
                ),
            )
            for right_instance in right_instances:
                if should_stop() or debug['attempts'] >= candidate_limit:
                    debug['stopped_reason'] = 'runtime_or_candidate_limit'
                    break
                if right_instance.id == left_instance_id:
                    continue
                if left_physician_id in current[right_instance.id]:
                    continue
                if right_physician_id not in current[right_instance.id]:
                    continue
                if (right_instance.id, right_physician_id) in manual_pairs:
                    continue
                debug['attempts'] += 1
                trial = _copy_state(current)
                _replace_in_state(trial, left_instance_id, left_physician_id, right_physician_id)
                _replace_in_state(trial, right_instance.id, right_physician_id, left_physician_id)
                if not _can_assign_in_state(
                    trial, instances_by_id, left_instance, right_physician_id,
                    eligible_facilities_by_physician, minimum_rest_by_physician,
                    exclude_instance_id=left_instance_id,
                ):
                    continue
                if not _can_assign_in_state(
                    trial, instances_by_id, right_instance, left_physician_id,
                    eligible_facilities_by_physician, minimum_rest_by_physician,
                    exclude_instance_id=right_instance.id,
                ):
                    continue
                trial_scoring = _score_schedule(
                    instances, physicians, trial, targets, contract_by_physician,
                    requests_by_physician_date, eligible_facilities_by_physician,
                    minimum_rest_by_physician,
                )
                if trial_scoring['score'] >= current_scoring['score']:
                    continue
                debug['accepts'].append({
                    'source': source_kind,
                    'left_shift_instance_id': left_instance_id,
                    'left_physician_id': left_physician_id,
                    'right_shift_instance_id': right_instance.id,
                    'right_physician_id': right_physician_id,
                    'score_before': float(current_scoring['score']),
                    'score_after': float(trial_scoring['score']),
                })
                current, current_scoring = trial, trial_scoring
                assignments_by_physician[left_physician_id] = [
                    item for item in assignments_by_physician[left_physician_id]
                    if item.id != left_instance_id
                ] + [right_instance]
                assignments_by_physician[right_physician_id] = [
                    item for item in assignments_by_physician[right_physician_id]
                    if item.id != right_instance.id
                ] + [left_instance]
                if on_improvement:
                    on_improvement(current, current_scoring)
                break
            else:
                continue
            if debug['accepts'] and debug['accepts'][-1]['left_shift_instance_id'] == left_instance_id:
                break
    return current, current_scoring, debug


def _repair_proportional_distribution_swaps(
    *, instances, physicians, state, manual_pairs, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
    should_stop=lambda: False, candidate_limit=600, on_improvement=None,
):
    """Prefer a more proportional legal swap on an official-score plateau.

    This repair is deliberately lexicographic.  It never accepts a higher
    authoritative penalty score; proportional facility/time distribution is
    consulted only after that score is unchanged.
    """
    current = _copy_state(state)
    instances_by_id = {instance.id: instance for instance in instances}
    locked_open = {instance.id for instance in instances if instance.is_locked_open}
    current_scoring = _score_schedule(
        instances, physicians, current, targets, contract_by_physician,
        requests_by_physician_date, eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    assignments_by_physician = defaultdict(list)
    for instance_id, physician_ids in current.items():
        instance = instances_by_id.get(instance_id)
        if instance is None or instance_id in locked_open:
            continue
        for physician_id in physician_ids:
            if (instance_id, physician_id) not in manual_pairs:
                assignments_by_physician[physician_id].append(instance)

    def band(instance):
        hour = instance.shift_template.start_time.hour
        if hour < 9:
            return 'early'
        if 10 <= hour < 14:
            return 'midday'
        if hour >= 14:
            return 'late'
        return 'nine'

    attempts = 0
    accepts = []
    physician_ids = sorted(assignments_by_physician)
    while attempts < candidate_limit and not should_stop():
        accepted = False
        for left_index, left_physician_id in enumerate(physician_ids):
            if accepted or should_stop() or attempts >= candidate_limit:
                break
            left_rows = assignments_by_physician[left_physician_id]
            for right_physician_id in physician_ids[left_index + 1:]:
                if accepted or should_stop() or attempts >= candidate_limit:
                    break
                right_rows = assignments_by_physician[right_physician_id]
                candidates = []
                for left in left_rows:
                    for right in right_rows:
                        if left.id == right.id:
                            continue
                        category_changes = (
                            left.facility_id != right.facility_id
                            or band(left) != band(right)
                        )
                        if not category_changes:
                            continue
                        candidates.append((
                            (
                                0 if _shift_hours(left) == _shift_hours(right) else 1,
                                abs(_shift_hours(left) - _shift_hours(right)),
                                abs((left.date - right.date).days),
                                left.id,
                                right.id,
                            ),
                            left,
                            right,
                        ))
                for _priority, left, right in sorted(candidates):
                    if should_stop() or attempts >= candidate_limit:
                        break
                    attempts += 1
                    result = evaluate_plateau_pairwise_swap(
                        instances=instances,
                        physicians=physicians,
                        state=current,
                        instances_by_id=instances_by_id,
                        manual_pairs=manual_pairs,
                        locked_open_instance_ids=locked_open,
                        targets=targets,
                        contract_by_physician=contract_by_physician,
                        requests_by_physician_date=requests_by_physician_date,
                        eligible_facilities_by_physician=eligible_facilities_by_physician,
                        minimum_rest_by_physician=minimum_rest_by_physician,
                        current_score=current_scoring['score'],
                        left_instance_id=left.id,
                        left_physician_id=left_physician_id,
                        right_instance_id=right.id,
                        right_physician_id=right_physician_id,
                        allow_proportional_tiebreak=True,
                    )
                    if not result.get('legal') or not result.get('improving'):
                        continue
                    trial_scoring = result['scoring']
                    # This phase must never trade an authoritative penalty for
                    # proportionality, even by a fractional amount.
                    if trial_scoring['score'] > current_scoring['score']:
                        continue
                    accepts.append({
                        'left_shift_instance_id': left.id,
                        'left_physician_id': left_physician_id,
                        'right_shift_instance_id': right.id,
                        'right_physician_id': right_physician_id,
                        'official_score_before': float(current_scoring['score']),
                        'official_score_after': float(trial_scoring['score']),
                        'proportionality_before': float(
                            _proportionality_priority_value(current_scoring)
                        ),
                        'proportionality_after': float(
                            _proportionality_priority_value(trial_scoring)
                        ),
                    })
                    current = result['state']
                    current_scoring = trial_scoring
                    assignments_by_physician[left_physician_id] = [
                        item for item in left_rows if item.id != left.id
                    ] + [right]
                    assignments_by_physician[right_physician_id] = [
                        item for item in right_rows if item.id != right.id
                    ] + [left]
                    if on_improvement:
                        on_improvement(current, current_scoring)
                    accepted = True
                    break
        if not accepted:
            break

    reason = 'time_budget' if should_stop() else (
        'candidate_budget' if attempts >= candidate_limit else 'no_improving_swap'
    )
    return current, current_scoring, {
        'attempts': attempts,
        'accepts': accepts,
        'stopped_reason': reason,
    }


def _solve_bounded_multi_physician_neighborhood(
    *, instances, physicians, state, scoring, manual_pairs, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
    rng, time_limit_seconds=4, focus_physician_ids=None,
    focus_instance_ids=None,
    focus_start=None, focus_end=None, cohort_size=10,
    allow_non_improving=False, maximum_score_increase=None,
    diversification_bias=False, should_stop=None, clock=monotonic,
    include_circadian_objective=False, maximum_reassignments=None,
):
    """Rebuild a coupled cohort atomically with CP-SAT.

    Ordinary repairs cross only one edge of the assignment graph at a time.
    This neighborhood can move hundreds of related assignments together, then
    accepts the result only after the authoritative full scorer validates it.
    """
    debug = {'attempts': 0, 'candidates': 0, 'accepted': False}
    should_stop = should_stop or (lambda: False)
    neighborhood_deadline = clock() + max(float(time_limit_seconds), 0)

    def deadline_reached(stage):
        if should_stop() or clock() >= neighborhood_deadline:
            debug['stopped'] = True
            debug['stopped_stage'] = stage
            return True
        return False

    if deadline_reached('before_model_build'):
        return _copy_state(state), scoring, debug
    optimizer_managed_physicians = [
        physician for physician in physicians
        if not getattr(
            contract_by_physician.get(physician.id),
            'manual_assignment_only',
            False,
        )
    ]
    penalty_by_physician = defaultdict(lambda: Decimal('0'))
    for row in scoring.get('workload_score_rows', []):
        penalty_by_physician[row['physician_id']] += Decimal(
            row.get('score_contribution_exact', '0')
        )
    night_report = _night_violation_report(
        instances, physicians, state, contract_by_physician,
    )
    for violation in night_report.get('night_violations', []):
        penalty_by_physician[violation['physician_id']] += Decimal(str(
            violation.get('penalty_amount', violation.get('penalty', 0))
        ))
    for violation in scoring.get('same_shift_violations', []):
        penalty_by_physician[violation['physician_id']] += Decimal(str(
            violation.get('penalty_amount', violation.get('penalty', 0))
        ))
    for violation in _weekend_volume_report(
        instances, physicians, state, contract_by_physician, details=True,
    ).get('violations', []):
        penalty_by_physician[violation['physician_id']] += Decimal(str(
            violation.get('penalty_amount', violation.get('penalty', 0))
        ))
    for violation in _shift_period_report(
        instances, physicians, state, contract_by_physician, details=True,
    ).get('violations', []):
        penalty_by_physician[violation['physician_id']] += Decimal(str(
            violation.get('penalty_amount', violation.get('penalty', 0))
        ))
    for violation in _request_scoring_rows(
        instances, physicians, state, contract_by_physician,
        requests_by_physician_date,
    ):
        penalty_by_physician[violation['physician_id']] += Decimal(str(
            violation.get('penalty_amount', violation.get('penalty', 0))
        ))

    if deadline_reached('after_violation_analysis'):
        return _copy_state(state), scoring, debug

    workload_rows = {
        row['physician_id']: row for row in scoring.get('workload_score_rows', [])
    }
    ranked = sorted(
        optimizer_managed_physicians,
        key=lambda physician: (
            penalty_by_physician[physician.id],
            Decimal(str(workload_rows.get(physician.id, {}).get('assigned_hours', 0))),
        ),
        reverse=True,
    )
    focus_physician_ids = set(focus_physician_ids or ())
    focus_instance_ids = set(focus_instance_ids or ())
    source_ids = [
        physician.id for physician in ranked
        if physician.id in focus_physician_ids
    ][:max(2, cohort_size // 2)]
    source_ids.extend(
        physician.id for physician in ranked
        if penalty_by_physician[physician.id] > 0
        and physician.id not in source_ids
    )
    source_ids = source_ids[:max(2, cohort_size // 2)]
    if not source_ids:
        return _copy_state(state), scoring, debug
    # Prefer receivers already connected to the violated assignments.  These
    # physicians are more likely to enable a useful exchange chain than an
    # arbitrary low-workload receiver, while the latter remains available as
    # a fallback.  This keeps the neighborhood generic across facilities,
    # contracts, and schedule-block lengths.
    connected_template_ids = {
        instance.shift_template_id
        for instance in instances
        if (focus_start is None or instance.date >= focus_start)
        and (focus_end is None or instance.date <= focus_end)
        and (
            instance.id in focus_instance_ids
            or any(pid in source_ids for pid in state.get(instance.id, ()))
        )
    }
    connected_facility_ids = {
        instance.facility_id
        for instance in instances
        if (
            instance.id in focus_instance_ids
            or instance.shift_template_id in connected_template_ids
        )
    }
    connected_owner_ids = {
        pid
        for instance in instances
        if instance.shift_template_id in connected_template_ids
        for pid in state.get(instance.id, ())
        if pid not in source_ids
    }
    receiver_pool = sorted(
        (
            p for p in optimizer_managed_physicians
            if p.id not in source_ids
            and eligible_facilities_by_physician.get(p.id)
        ),
        key=lambda physician: (
            0 if physician.id in connected_owner_ids else 1,
            0 if connected_facility_ids.intersection(
                eligible_facilities_by_physician.get(physician.id, set())
            ) else 1,
            0 if workload_rows.get(physician.id, {}).get('deviation_direction') == 'below_minimum' else 1,
            Decimal(str(workload_rows.get(physician.id, {}).get('assigned_hours', 0))),
            physician.id,
        ),
    )[:max(cohort_size * 2, cohort_size)]
    # Sample from a strong receiver pool so repeated neighborhoods do not use
    # the same physicians merely because their current hours sort first.
    receiver_count = max(cohort_size - len(source_ids), 0)
    priority_receivers = [
        physician for physician in receiver_pool
        if physician.id in connected_owner_ids
    ]
    receivers = priority_receivers[:receiver_count]
    remaining_receiver_count = receiver_count - len(receivers)
    selected_receiver_ids = {physician.id for physician in receivers}
    remaining_receiver_pool = [
        physician for physician in receiver_pool
        if physician.id not in selected_receiver_ids
    ]
    if remaining_receiver_count > 0 and remaining_receiver_pool:
        receivers.extend(rng.sample(
            remaining_receiver_pool,
            min(remaining_receiver_count, len(remaining_receiver_pool)),
        ))
    cohort_ids = set(source_ids).union(p.id for p in receivers)
    debug['physician_ids'] = sorted(cohort_ids)
    debug['focus_physician_ids'] = sorted(focus_physician_ids)
    debug['focus_instance_ids'] = sorted(focus_instance_ids)
    debug['connected_owner_ids'] = sorted(connected_owner_ids)
    debug['focus_start'] = focus_start.isoformat() if focus_start else None
    debug['focus_end'] = focus_end.isoformat() if focus_end else None

    instances_by_id = {instance.id: instance for instance in instances}
    movable = []
    for instance in instances:
        if deadline_reached('collect_movable_assignments'):
            return _copy_state(state), scoring, debug
        if focus_start is not None and instance.date < focus_start:
            continue
        if focus_end is not None and instance.date > focus_end:
            continue
        for physician_id in state[instance.id]:
            if physician_id in cohort_ids and (instance.id, physician_id) not in manual_pairs:
                movable.append((instance, physician_id))
    if len(movable) < 2 or len(movable) > 350:
        debug['skipped_reason'] = 'neighborhood_size'
        return _copy_state(state), scoring, debug

    movable_pairs = {(instance.id, owner_id) for instance, owner_id in movable}
    external_indexes = {
        physician_id: _AssignmentIntervalIndex(
            minimum_rest_by_physician[physician_id],
        )
        for physician_id in cohort_ids
    }
    for instance in instances:
        if deadline_reached('index_fixed_assignments'):
            return _copy_state(state), scoring, debug
        for physician_id in state[instance.id]:
            if physician_id in cohort_ids and (instance.id, physician_id) not in movable_pairs:
                external_indexes[physician_id].append(
                    (
                        instance.start_datetime,
                        instance.end_datetime,
                        _required_rest_hours_after(
                            minimum_rest_by_physician[physician_id], instance,
                        ),
                    )
                )

    model = cp_model.CpModel()
    variables = {}
    slot_candidates = defaultdict(list)
    request_assignment_terms = []
    for slot, (instance, owner_id) in enumerate(movable):
        if deadline_reached('create_assignment_variables'):
            return _copy_state(state), scoring, debug
        for physician_id in cohort_ids:
            if not _is_instance_eligible(instance, physician_id, eligible_facilities_by_physician):
                continue
            if external_indexes[physician_id].conflicts(
                instance, minimum_rest_by_physician[physician_id],
            ):
                continue
            variable = model.new_bool_var(f'x_{slot}_{physician_id}')
            variables[slot, physician_id] = variable
            slot_candidates[slot].append(variable)
            contract = contract_by_physician.get(physician_id)
            if contract is not None:
                assignment_request_score, _violations, _rewards = _request_score(
                    _requests_for_shift(
                        requests_by_physician_date, physician_id, instance,
                    ),
                    contract,
                )
                if assignment_request_score:
                    request_assignment_terms.append(
                        int(Decimal(assignment_request_score) * 60) * variable
                    )
        if not slot_candidates[slot]:
            debug['skipped_reason'] = 'no_candidate_for_slot'
            return _copy_state(state), scoring, debug
        model.add_exactly_one(slot_candidates[slot])

    if maximum_reassignments is not None:
        maximum_reassignments = max(int(maximum_reassignments), 0)
        changed_assignments = []
        for slot, (_instance, owner_id) in enumerate(movable):
            owner_variable = variables.get((slot, owner_id))
            if owner_variable is None:
                changed_assignments.append(1)
            else:
                changed_assignments.append(1 - owner_variable)
            for physician_id in cohort_ids:
                variable = variables.get((slot, physician_id))
                if variable is not None:
                    model.add_hint(variable, int(physician_id == owner_id))
        model.add(sum(changed_assignments) <= maximum_reassignments)
        debug['maximum_reassignments'] = maximum_reassignments

    slots_by_instance = defaultdict(list)
    for slot, (instance, _owner_id) in enumerate(movable):
        slots_by_instance[instance.id].append(slot)
    for slots in slots_by_instance.values():
        for physician_id in cohort_ids:
            same_instance = [
                variables[slot, physician_id]
                for slot in slots if (slot, physician_id) in variables
            ]
            if len(same_instance) > 1:
                model.add_at_most_one(same_instance)

    for left_slot, (left, _left_owner) in enumerate(movable):
        if deadline_reached('create_pair_constraints'):
            return _copy_state(state), scoring, debug
        for right_slot in range(left_slot + 1, len(movable)):
            right = movable[right_slot][0]
            for physician_id in cohort_ids:
                left_var = variables.get((left_slot, physician_id))
                right_var = variables.get((right_slot, physician_id))
                if left_var is None or right_var is None:
                    continue
                index = _AssignmentIntervalIndex(
                    minimum_rest_by_physician[physician_id],
                )
                index.append((
                    left.start_datetime,
                    left.end_datetime,
                    _required_rest_hours_after(
                        minimum_rest_by_physician[physician_id], left,
                    ),
                ))
                if index.conflicts(right, minimum_rest_by_physician[physician_id]):
                    model.add(left_var + right_var <= 1)

    fixed_by_physician = defaultdict(list)
    for instance in instances:
        for physician_id in state[instance.id]:
            if physician_id in cohort_ids and (instance.id, physician_id) not in movable_pairs:
                fixed_by_physician[physician_id].append(instance)

    # Reusable assignment expressions for the remaining configured rule
    # families.  A physician may have more than one eligible slot for a date
    # or template occurrence, so model the OR explicitly instead of assuming
    # one generated shift per day.
    movable_vars_by_physician_date = defaultdict(list)
    movable_vars_by_physician_instance = defaultdict(list)
    for slot, (instance, _owner_id) in enumerate(movable):
        for physician_id in cohort_ids:
            variable = variables.get((slot, physician_id))
            if variable is None:
                continue
            movable_vars_by_physician_date[physician_id, instance.date].append(variable)
            movable_vars_by_physician_instance[
                physician_id, instance.id
            ].append(variable)

    all_dates = sorted({instance.date for instance in instances})
    worked_by_physician_date = {}
    non_night_by_physician_date = {}
    for physician_id in cohort_ids:
        if deadline_reached('create_daily_assignment_variables'):
            return _copy_state(state), scoring, debug
        fixed_dates = {instance.date for instance in fixed_by_physician[physician_id]}
        fixed_non_night_dates = {
            instance.date
            for instance in fixed_by_physician[physician_id]
            if not instance.shift_template.night_shift
        }
        for day in all_dates:
            date_vars = movable_vars_by_physician_date.get((physician_id, day), [])
            if day in fixed_dates:
                worked_by_physician_date[physician_id, day] = 1
            elif not date_vars:
                worked_by_physician_date[physician_id, day] = 0
            else:
                worked = model.new_bool_var(f'worked_{physician_id}_{day.isoformat()}')
                for variable in date_vars:
                    model.add(worked >= variable)
                model.add(worked <= sum(date_vars))
                worked_by_physician_date[physician_id, day] = worked

            non_night_vars = [
                variable
                for slot, (instance, _owner_id) in enumerate(movable)
                if instance.date == day
                and not instance.shift_template.night_shift
                and (variable := variables.get((slot, physician_id))) is not None
            ]
            if day in fixed_non_night_dates:
                non_night_by_physician_date[physician_id, day] = 1
            elif not non_night_vars:
                non_night_by_physician_date[physician_id, day] = 0
            else:
                non_night = model.new_bool_var(
                    f'non_night_{physician_id}_{day.isoformat()}'
                )
                for variable in non_night_vars:
                    model.add(non_night >= variable)
                model.add(non_night <= sum(non_night_vars))
                non_night_by_physician_date[physician_id, day] = non_night

    def model_or(values, name):
        if any(isinstance(value, int) and value == 1 for value in values):
            return 1
        variables_only = [value for value in values if not isinstance(value, int)]
        if not variables_only:
            return 0
        result = model.new_bool_var(name)
        for value in variables_only:
            model.add(result >= value)
        model.add(result <= sum(variables_only))
        return result

    def model_and(left, right, name):
        if isinstance(left, int):
            return right if left else 0
        if isinstance(right, int):
            return left if right else 0
        result = model.new_bool_var(name)
        model.add(result <= left)
        model.add(result <= right)
        model.add(result >= left + right - 1)
        return result

    objective_terms = list(request_assignment_terms)
    if include_circadian_objective:
        current_instance_ids = {instance.id for instance in instances}
        boundary_context = _published_boundary_context(instances)
        fixed_ids_by_physician = {
            physician_id: {
                instance.id
                for instance in fixed_by_physician[physician_id]
            }
            for physician_id in cohort_ids
        }
        for physician_id in cohort_ids:
            if deadline_reached('create_circadian_constraints'):
                return _copy_state(state), scoring, debug
            contract = contract_by_physician.get(physician_id)
            settings = (
                contract.workload_settings
                if contract is not None
                and isinstance(contract.workload_settings, dict)
                else {}
            )
            weight = _configured_positive_penalty(
                settings, 'circadian_penalty_weight', Decimal('0'),
            )
            if not settings.get('circadian_enabled') or weight <= 0:
                continue

            ordered = sorted(
                [*boundary_context.get(physician_id, ()), *instances],
                key=lambda instance: (
                    instance.start_datetime,
                    instance.end_datetime,
                    instance.id,
                ),
            )
            assigned = []
            for instance in ordered:
                if instance.id not in current_instance_ids:
                    assigned.append(1)
                elif instance.id in fixed_ids_by_physician[physician_id]:
                    assigned.append(1)
                else:
                    assigned.append(model_or(
                        movable_vars_by_physician_instance.get(
                            (physician_id, instance.id),
                            [],
                        ),
                        f'circadian_assignment_{physician_id}_{instance.id}',
                    ))

            for left_index, left in enumerate(ordered):
                left_assigned = assigned[left_index]
                if isinstance(left_assigned, int) and left_assigned == 0:
                    continue
                circadian_floor = left.start_datetime + timedelta(hours=23)
                for right_index in range(left_index + 1, len(ordered)):
                    right = ordered[right_index]
                    if right.start_datetime >= circadian_floor:
                        break
                    if (
                        right.id not in current_instance_ids
                        or left.date == right.date
                    ):
                        continue
                    right_assigned = assigned[right_index]
                    if isinstance(right_assigned, int) and right_assigned == 0:
                        continue
                    edge = model_and(
                        left_assigned,
                        right_assigned,
                        f'circadian_edge_{physician_id}_{left.id}_{right.id}',
                    )
                    for middle_index in range(left_index + 1, right_index):
                        middle_assigned = assigned[middle_index]
                        if isinstance(middle_assigned, int):
                            if middle_assigned == 1:
                                edge = 0
                                break
                            continue
                        edge = model_and(
                            edge,
                            1 - middle_assigned,
                            f'circadian_edge_clear_{physician_id}_{left.id}_{right.id}_{middle_index}',
                        )
                    if isinstance(edge, int) and edge == 0:
                        continue
                    objective_terms.append(int(weight * 60) * edge)

    # DAY_ON and SHIFT_ON are scored for absence, not per assignment. Model
    # their satisfaction explicitly so the neighborhood cannot trade away a
    # high-priority requested shift merely to repair workload.
    for (physician_id, request_date), requests in requests_by_physician_date.items():
        if deadline_reached('create_request_constraints'):
            return _copy_state(state), scoring, debug
        if physician_id not in cohort_ids:
            continue
        contract = contract_by_physician.get(physician_id)
        if contract is None:
            continue
        for request in requests:
            if request.request_type not in {
                ScheduleRequest.RequestType.DAY_ON,
                ScheduleRequest.RequestType.SHIFT_ON,
            }:
                continue
            template_ids = (
                {template.id for template in request.shift_templates.all()}
                if request.request_type == ScheduleRequest.RequestType.SHIFT_ON
                else None
            )
            fixed_satisfied = any(
                instance.date == request_date
                and (template_ids is None or instance.shift_template_id in template_ids)
                for instance in fixed_by_physician[physician_id]
            )
            if fixed_satisfied:
                continue
            satisfying = [
                variables[slot, physician_id]
                for slot, (instance, _owner_id) in enumerate(movable)
                if (slot, physician_id) in variables
                and instance.date == request_date
                and (template_ids is None or instance.shift_template_id in template_ids)
            ]
            if not satisfying:
                continue
            satisfied = model.new_bool_var(
                f'request_{request.id}_{physician_id}_satisfied'
            )
            model.add(sum(satisfying) >= satisfied)
            model.add(sum(satisfying) <= len(satisfying) * satisfied)
            currently_satisfied = any(
                physician_id in state[instance.id]
                and instance.date == request_date
                and (template_ids is None or instance.shift_template_id in template_ids)
                for instance in instances
            )
            if (
                request.weight == ScheduleRequest.Weight.FIXED
                and currently_satisfied
            ):
                model.add(satisfied == 1)
            unmet = model.new_bool_var(f'request_{request.id}_{physician_id}_unmet')
            model.add(unmet + satisfied == 1)
            objective_terms.append(
                int(Decimal(_request_weight(contract, request.weight)) * 60) * unmet
            )
    # Model the configured workload windows exactly in integer minutes/shifts.
    for physician_id in cohort_ids:
        if deadline_reached('create_workload_constraints'):
            return _copy_state(state), scoring, debug
        for rule in (targets.get(physician_id) or {}).get('rules') or []:
            for window_start, window_end in _period_windows(instances, rule['period_type']):
                effective = _effective_workload_rule(rule, window_start, window_end)
                is_shifts = effective['units'] == 'SHIFTS'
                scale = 1 if is_shifts else 60
                fixed_value = sum(
                    1 if is_shifts else int(round(float(_shift_hours(instance) * 60)))
                    for instance in fixed_by_physician[physician_id]
                    if window_start <= instance.date <= window_end
                )
                terms = []
                for slot, (instance, _owner_id) in enumerate(movable):
                    variable = variables.get((slot, physician_id))
                    if variable is not None and window_start <= instance.date <= window_end:
                        value = 1 if is_shifts else int(round(float(_shift_hours(instance) * 60)))
                        terms.append(value * variable)
                total = fixed_value + sum(terms)
                maximum_possible = fixed_value + sum(
                    1 if is_shifts else int(round(float(_shift_hours(instance) * 60)))
                    for slot, (instance, _owner_id) in enumerate(movable)
                    if (slot, physician_id) in variables
                    and window_start <= instance.date <= window_end
                )
                if effective['min_value'] is not None:
                    under = model.new_int_var(0, max(maximum_possible, 1), 'workload_under')
                    model.add(under >= int(round(float(effective['min_value']) * scale)) - total)
                    objective_terms.append(max(1, int(effective['min_penalty_weight'])) * under)
                if effective['max_value'] is not None:
                    over = model.new_int_var(0, max(maximum_possible, 1), 'workload_over')
                    model.add(over >= total - int(round(float(effective['max_value']) * scale)))
                    objective_terms.append(max(1, int(effective['max_penalty_weight'])) * over)

    # Contract shift-group ranges use the same week/month/schedule-block
    # windows and hour/shift units as the authoritative shift-rule scorer.
    for physician_id in cohort_ids:
        if deadline_reached('create_shift_group_constraints'):
            return _copy_state(state), scoring, debug
        contract = contract_by_physician.get(physician_id)
        raw_settings = getattr(contract, 'shift_settings', {}) if contract is not None else {}
        settings = raw_settings if isinstance(raw_settings, dict) else {}
        for group_index, group in enumerate(settings.get('rules') or []):
            if not isinstance(group, dict):
                continue
            template_ids = {
                int(template_id)
                for template_id in (group.get('shift_template_ids') or [])
                if str(template_id).isdigit()
            }
            if not template_ids:
                continue
            for rule in group.get('period_rules') or []:
                if not isinstance(rule, dict):
                    continue
                period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
                units = 'SHIFTS' if rule.get('units') == 'SHIFTS' else 'HOURS'
                normalized = {
                    'period_type': period_type,
                    'units': units,
                    'min_value': _decimal_or_none(rule.get('min_value')),
                    'max_value': _decimal_or_none(rule.get('max_value')),
                    'min_penalty_weight': _positive_decimal_or_default(
                        rule.get('min_penalty_weight'), Decimal('0'),
                    ),
                    'max_penalty_weight': _positive_decimal_or_default(
                        rule.get('max_penalty_weight'), Decimal('0'),
                    ),
                }
                if normalized['min_value'] is None and normalized['max_value'] is None:
                    continue
                for window_start, window_end in _period_windows(instances, period_type):
                    effective = _effective_workload_rule(
                        normalized, window_start, window_end,
                    )
                    is_shifts = units == 'SHIFTS'
                    scale = 1 if is_shifts else 60
                    fixed_value = sum(
                        1 if is_shifts else int(round(float(_shift_hours(instance) * 60)))
                        for instance in fixed_by_physician[physician_id]
                        if instance.shift_template_id in template_ids
                        and window_start <= instance.date <= window_end
                    )
                    terms = []
                    for slot, (instance, _owner_id) in enumerate(movable):
                        variable = variables.get((slot, physician_id))
                        if (
                            variable is not None
                            and instance.shift_template_id in template_ids
                            and window_start <= instance.date <= window_end
                        ):
                            value = (
                                1 if is_shifts
                                else int(round(float(_shift_hours(instance) * 60)))
                            )
                            terms.append(value * variable)
                    total = fixed_value + sum(terms)
                    maximum_possible = fixed_value + sum(
                        1 if is_shifts else int(round(float(_shift_hours(instance) * 60)))
                        for slot, (instance, _owner_id) in enumerate(movable)
                        if (slot, physician_id) in variables
                        and instance.shift_template_id in template_ids
                        and window_start <= instance.date <= window_end
                    )
                    if effective['min_value'] is not None:
                        under = model.new_int_var(
                            0, max(maximum_possible, int(effective['min_value'] * scale), 1),
                            f'shift_group_under_{physician_id}_{group_index}_{window_start.isoformat()}',
                        )
                        model.add(
                            under >= int(round(float(effective['min_value']) * scale)) - total
                        )
                        objective_terms.append(
                            max(1, int(effective['min_penalty_weight'])) * under
                        )
                    if effective['max_value'] is not None:
                        over = model.new_int_var(
                            0, max(maximum_possible, int(effective['max_value'] * scale), 1),
                            f'shift_group_over_{physician_id}_{group_index}_{window_start.isoformat()}',
                        )
                        model.add(
                            over >= total - int(round(float(effective['max_value']) * scale))
                        )
                        objective_terms.append(
                            max(1, int(effective['max_penalty_weight'])) * over
                        )

            max_same_shifts = _decimal_or_none(
                group.get('max_same_shifts_in_row')
            )
            same_shift_penalty = _decimal_or_none(
                group.get('max_same_shifts_in_row_penalty_weight')
            )
            if (
                max_same_shifts is not None
                and max_same_shifts > 0
                and same_shift_penalty is not None
                and same_shift_penalty > 0
            ):
                maximum = int(max_same_shifts)
                group_by_date = {}
                fixed_dates = {
                    instance.date
                    for instance in fixed_by_physician[physician_id]
                    if instance.shift_template_id in template_ids
                }
                for day in all_dates:
                    if day in fixed_dates:
                        group_by_date[day] = 1
                        continue
                    group_by_date[day] = model_or(
                        [
                            variables[slot, physician_id]
                            for slot, (instance, _owner_id) in enumerate(movable)
                            if (slot, physician_id) in variables
                            and instance.date == day
                            and instance.shift_template_id in template_ids
                        ],
                        f'shift_group_day_{physician_id}_{group_index}_{day.isoformat()}',
                    )
                for start_index in range(max(len(all_dates) - maximum, 0)):
                    window = all_dates[start_index:start_index + maximum + 1]
                    if not all(
                        next_day == day + timedelta(days=1)
                        for day, next_day in zip(window, window[1:])
                    ):
                        continue
                    current = group_by_date[window[0]]
                    previous = group_by_date.get(
                        window[0] - timedelta(days=1), 0,
                    )
                    streak_start = model_and(
                        current,
                        1 - previous,
                        f'shift_group_streak_start_{physician_id}_{group_index}_{start_index}',
                    )
                    values = [
                        streak_start,
                        *[group_by_date[day] for day in window[1:]],
                    ]
                    if any(
                        isinstance(value, int) and value == 0
                        for value in values
                    ):
                        continue
                    if all(
                        isinstance(value, int) and value == 1
                        for value in values
                    ):
                        objective_terms.append(int(same_shift_penalty * 60))
                        continue
                    excess = model.new_bool_var(
                        f'shift_group_streak_excess_{physician_id}_{group_index}_{start_index}'
                    )
                    for value in values:
                        model.add(excess <= value)
                    model.add(excess >= sum(values) - len(values) + 1)
                    objective_terms.append(int(same_shift_penalty * 60) * excess)

    # Facility-scoped ranges share the authoritative shift-rule component but
    # use Facility membership rather than Shift Template groups.
    for physician_id in cohort_ids:
        if deadline_reached('create_facility_rule_constraints'):
            return _copy_state(state), scoring, debug
        contract = contract_by_physician.get(physician_id)
        raw_settings = (
            getattr(contract, 'facility_settings', {})
            if contract is not None else {}
        )
        settings = raw_settings if isinstance(raw_settings, dict) else {}
        for group_index, group in enumerate(settings.get('rules') or []):
            if not isinstance(group, dict):
                continue
            try:
                facility_id = int(group.get('facility_id') or 0)
            except (TypeError, ValueError):
                continue
            if not facility_id:
                continue
            for rule in group.get('period_rules') or []:
                if not isinstance(rule, dict):
                    continue
                period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
                units = 'SHIFTS' if rule.get('units') == 'SHIFTS' else 'HOURS'
                normalized = {
                    'period_type': period_type,
                    'units': units,
                    'min_value': _decimal_or_none(rule.get('min_value')),
                    'max_value': _decimal_or_none(rule.get('max_value')),
                    'min_penalty_weight': _positive_decimal_or_default(
                        rule.get('min_penalty_weight'), Decimal('0'),
                    ),
                    'max_penalty_weight': _positive_decimal_or_default(
                        rule.get('max_penalty_weight'), Decimal('0'),
                    ),
                }
                if (
                    normalized['min_value'] is None
                    and normalized['max_value'] is None
                ):
                    continue
                for window_start, window_end in _period_windows(
                    instances, period_type,
                ):
                    effective = _effective_workload_rule(
                        normalized, window_start, window_end,
                    )
                    is_shifts = units == 'SHIFTS'
                    scale = 1 if is_shifts else 60
                    fixed_value = sum(
                        1 if is_shifts else int(round(float(
                            _shift_hours(instance) * 60
                        )))
                        for instance in fixed_by_physician[physician_id]
                        if instance.facility_id == facility_id
                        and window_start <= instance.date <= window_end
                    )
                    terms = []
                    maximum_possible = fixed_value
                    for slot, (instance, _owner_id) in enumerate(movable):
                        variable = variables.get((slot, physician_id))
                        if (
                            variable is None
                            or instance.facility_id != facility_id
                            or not window_start <= instance.date <= window_end
                        ):
                            continue
                        value = (
                            1 if is_shifts
                            else int(round(float(_shift_hours(instance) * 60)))
                        )
                        terms.append(value * variable)
                        maximum_possible += value
                    total = fixed_value + sum(terms)
                    if effective['min_value'] is not None:
                        under = model.new_int_var(
                            0,
                            max(
                                maximum_possible,
                                int(effective['min_value'] * scale),
                                1,
                            ),
                            f'facility_rule_under_{physician_id}_{group_index}_{window_start.isoformat()}',
                        )
                        model.add(
                            under >= int(round(float(
                                effective['min_value'] * scale
                            ))) - total
                        )
                        objective_terms.append(
                            max(1, int(effective['min_penalty_weight'])) * under
                        )
                    if effective['max_value'] is not None:
                        over = model.new_int_var(
                            0,
                            max(
                                maximum_possible,
                                int(effective['max_value'] * scale),
                                1,
                            ),
                            f'facility_rule_over_{physician_id}_{group_index}_{window_start.isoformat()}',
                        )
                        model.add(
                            over >= total - int(round(float(
                                effective['max_value'] * scale
                            )))
                        )
                        objective_terms.append(
                            max(1, int(effective['max_penalty_weight'])) * over
                        )

    # Weekend volume is part of the authoritative score and must participate
    # in reconstruction.  Previously, a CP candidate could cheaply fix a
    # workload or request violation by creating a much larger weekend cost.
    for physician_id in cohort_ids:
        if deadline_reached('create_weekend_constraints'):
            return _copy_state(state), scoring, debug
        contract = contract_by_physician.get(physician_id)
        if contract is None:
            continue
        settings = (
            contract.weekend_settings
            if isinstance(contract.weekend_settings, dict) else {}
        )
        for rule in settings.get('period_rules') or []:
            if not isinstance(rule, dict):
                continue
            period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
            for window_start, window_end in _period_windows(instances, period_type):
                fixed_count = sum(
                    1 for instance in fixed_by_physician[physician_id]
                    if window_start <= instance.date <= window_end
                    and instance.date.strftime('%A') in (
                        instance.shift_template.weekend_days or []
                    )
                )
                terms = []
                for slot, (instance, _owner_id) in enumerate(movable):
                    variable = variables.get((slot, physician_id))
                    if (
                        variable is not None
                        and window_start <= instance.date <= window_end
                        and instance.date.strftime('%A') in (
                            instance.shift_template.weekend_days or []
                        )
                    ):
                        terms.append(variable)
                total = fixed_count + sum(terms)
                maximum_possible = fixed_count + len(terms)
                for side in ('min', 'max'):
                    limit = _decimal_or_none(rule.get(f'{side}_volume'))
                    weight = _decimal_or_none(rule.get(f'{side}_penalty_weight'))
                    if limit is None or weight is None or weight <= 0:
                        continue
                    deviation = model.new_int_var(
                        0, max(maximum_possible, int(limit), 1),
                        f'weekend_{side}_{physician_id}_{window_start.isoformat()}',
                    )
                    if side == 'min':
                        model.add(deviation >= int(limit) - total)
                    else:
                        model.add(deviation >= total - int(limit))
                    objective_terms.append(int(weight * 60) * deviation)

        weekend_by_date = {}
        fixed_weekend_dates = {
            instance.date
            for instance in fixed_by_physician[physician_id]
            if instance.date.strftime('%A') in (
                instance.shift_template.weekend_days or []
            )
        }
        for day in all_dates:
            if day in fixed_weekend_dates:
                weekend_by_date[day] = 1
                continue
            values = [
                variables[slot, physician_id]
                for slot, (instance, _owner_id) in enumerate(movable)
                if (slot, physician_id) in variables
                and instance.date == day
                and day.strftime('%A') in (
                    instance.shift_template.weekend_days or []
                )
            ]
            weekend_by_date[day] = model_or(
                values,
                f'weekend_day_{physician_id}_{day.isoformat()}',
            )

        min_weekend_shifts = _configured_positive_int(
            settings, 'min_consecutive_weekend_shifts',
        )
        min_weekend_shift_weight = _configured_positive_penalty(
            settings,
            'min_consecutive_weekend_shifts_penalty_weight',
            Decimal('0'),
        )
        max_weekend_shifts = _configured_positive_int(
            settings, 'max_consecutive_weekend_shifts',
        )
        max_weekend_shift_weight = _configured_positive_penalty(
            settings,
            'max_consecutive_weekend_shifts_penalty_weight',
            Decimal('0'),
        )
        if min_weekend_shifts and min_weekend_shift_weight > 0:
            for day in all_dates:
                current = weekend_by_date.get(day, 0)
                if isinstance(current, int) and current == 0:
                    continue
                previous = weekend_by_date.get(day - timedelta(days=1), 0)
                block_start = model_and(
                    current,
                    1 - previous,
                    f'weekend_shift_start_{physician_id}_{day.isoformat()}',
                )
                complete = block_start
                for offset in range(1, min_weekend_shifts):
                    complete = model_and(
                        complete,
                        weekend_by_date.get(day + timedelta(days=offset), 0),
                        f'weekend_shift_complete_{physician_id}_{day.isoformat()}_{offset}',
                    )
                short = model_and(
                    block_start, 1 - complete,
                    f'weekend_shift_short_{physician_id}_{day.isoformat()}',
                )
                objective_terms.append(int(min_weekend_shift_weight * 60) * short)
        if max_weekend_shifts and max_weekend_shift_weight > 0:
            for start_index, start_day in enumerate(all_dates):
                window = all_dates[start_index:start_index + max_weekend_shifts + 1]
                if len(window) < max_weekend_shifts + 1:
                    continue
                if not all(
                    next_day == day + timedelta(days=1)
                    for day, next_day in zip(window, window[1:])
                ):
                    continue
                current = weekend_by_date.get(start_day, 0)
                previous = weekend_by_date.get(start_day - timedelta(days=1), 0)
                block_start = model_and(
                    current, 1 - previous,
                    f'weekend_shift_max_start_{physician_id}_{start_index}',
                )
                values = [block_start, *[weekend_by_date.get(day, 0) for day in window[1:]]]
                if any(isinstance(value, int) and value == 0 for value in values):
                    continue
                if all(isinstance(value, int) and value == 1 for value in values):
                    objective_terms.append(int(max_weekend_shift_weight * 60))
                    continue
                excess = model.new_bool_var(
                    f'weekend_shift_excess_{physician_id}_{start_index}'
                )
                for value in values:
                    model.add(excess <= value)
                model.add(excess >= sum(values) - len(values) + 1)
                objective_terms.append(int(max_weekend_shift_weight * 60) * excess)

        weekend_starts = sorted({
            _weekend_anchor(day)
            for day in all_dates
        })
        worked_weekend = {
            weekend_start: model_or(
                [
                    weekend_by_date.get(weekend_start + timedelta(days=offset), 0)
                    for offset in range(7)
                ],
                f'worked_weekend_{physician_id}_{weekend_start.isoformat()}',
            )
            for weekend_start in weekend_starts
        }
        min_weekends = _configured_positive_int(
            settings, 'min_consecutive_weekends',
        )
        min_weekends_weight = _configured_positive_penalty(
            settings, 'min_consecutive_weekends_penalty_weight', Decimal('0'),
        )
        max_weekends = _configured_positive_int(
            settings, 'max_consecutive_weekends',
        )
        max_weekends_weight = _configured_positive_penalty(
            settings, 'max_consecutive_weekends_penalty_weight', Decimal('0'),
        )
        if min_weekends and min_weekends_weight > 0:
            for weekend_start in weekend_starts:
                current = worked_weekend[weekend_start]
                if isinstance(current, int) and current == 0:
                    continue
                previous = worked_weekend.get(
                    weekend_start - timedelta(days=7), 0,
                )
                streak_start = model_and(
                    current,
                    1 - previous,
                    f'weekend_streak_start_{physician_id}_{weekend_start.isoformat()}',
                )
                complete = streak_start
                for offset in range(1, min_weekends):
                    complete = model_and(
                        complete,
                        worked_weekend.get(
                            weekend_start + timedelta(days=7 * offset), 0,
                        ),
                        f'weekend_streak_complete_{physician_id}_{weekend_start.isoformat()}_{offset}',
                    )
                short = model_and(
                    streak_start, 1 - complete,
                    f'weekend_streak_short_{physician_id}_{weekend_start.isoformat()}',
                )
                objective_terms.append(int(min_weekends_weight * 60) * short)
        if max_weekends and max_weekends_weight > 0:
            for start_index in range(max(len(weekend_starts) - max_weekends, 0)):
                window = weekend_starts[start_index:start_index + max_weekends + 1]
                if not all(
                    next_start == start + timedelta(days=7)
                    for start, next_start in zip(window, window[1:])
                ):
                    continue
                values = [worked_weekend[start] for start in window]
                if any(isinstance(value, int) and value == 0 for value in values):
                    continue
                if all(isinstance(value, int) and value == 1 for value in values):
                    objective_terms.append(int(max_weekends_weight * 60))
                    continue
                excess = model.new_bool_var(
                    f'weekend_streak_excess_{physician_id}_{start_index}'
                )
                for value in values:
                    model.add(excess <= value)
                model.add(excess >= sum(values) - len(values) + 1)
                objective_terms.append(int(max_weekends_weight * 60) * excess)

        friday_weight = _configured_positive_penalty(
            settings,
            'block_friday_night_before_weekend_off_penalty_weight',
            Decimal('0'),
        )
        if settings.get('block_friday_night_before_weekend_off') and friday_weight > 0:
            block_start = min(all_dates) if all_dates else None
            block_end = max(all_dates) if all_dates else None
            fixed_friday_nights = {
                instance.date
                for instance in fixed_by_physician[physician_id]
                if instance.date.weekday() == 4
                and instance.shift_template.night_shift
            }
            for friday in (day for day in all_dates if day.weekday() == 4):
                saturday = friday + timedelta(days=1)
                sunday = friday + timedelta(days=2)
                if block_start is None or friday < block_start or sunday > block_end:
                    continue
                friday_night = (
                    1 if friday in fixed_friday_nights else model_or(
                        [
                            variables[slot, physician_id]
                            for slot, (instance, _owner_id) in enumerate(movable)
                            if (slot, physician_id) in variables
                            and instance.date == friday
                            and instance.shift_template.night_shift
                        ],
                        f'friday_night_{physician_id}_{friday.isoformat()}',
                    )
                )
                weekend_work = model_or(
                    [
                        weekend_by_date.get(saturday, 0),
                        weekend_by_date.get(sunday, 0),
                    ],
                    f'weekend_work_{physician_id}_{friday.isoformat()}',
                )
                violation = model_and(
                    friday_night,
                    1 - weekend_work,
                    f'friday_before_weekend_off_{physician_id}_{friday.isoformat()}',
                )
                objective_terms.append(int(friday_weight * 60) * violation)

    # Each overlong adjacent-date streak contributes exactly one penalty.
    for physician_id in cohort_ids:
        if deadline_reached('create_consecutive_day_constraints'):
            return _copy_state(state), scoring, debug
        contract = contract_by_physician.get(physician_id)
        if contract is None:
            continue
        workload_settings = (
            contract.workload_settings
            if isinstance(contract.workload_settings, dict) else {}
        )
        max_days = _configured_positive_int(workload_settings, 'max_days_in_row')
        max_days_penalty = _configured_positive_penalty(
            workload_settings, 'max_days_in_row_penalty_weight', Decimal('0'),
        )
        if max_days is None or max_days_penalty <= 0:
            continue
        for start_index in range(max(len(all_dates) - max_days, 0)):
            window = all_dates[start_index:start_index + max_days + 1]
            if not all(
                next_day == day + timedelta(days=1)
                for day, next_day in zip(window, window[1:])
            ):
                continue
            current = worked_by_physician_date[physician_id, window[0]]
            previous = worked_by_physician_date.get(
                (physician_id, window[0] - timedelta(days=1)), 0,
            )
            streak_start = model_and(
                current, 1 - previous,
                f'consecutive_day_start_{physician_id}_{start_index}',
            )
            values = [streak_start, *[
                worked_by_physician_date[physician_id, day]
                for day in window[1:]
            ]]
            if all(isinstance(value, int) and value == 1 for value in values):
                objective_terms.append(int(max_days_penalty * 60))
                continue
            if any(isinstance(value, int) and value == 0 for value in values):
                continue
            excess = model.new_bool_var(
                f'consecutive_day_excess_{physician_id}_{start_index}'
            )
            for value in values:
                model.add(excess <= value)
            model.add(excess >= sum(values) - len(values) + 1)
            objective_terms.append(int(max_days_penalty * 60) * excess)

    # Same-template streak penalties use occurrence order rather than calendar
    # adjacency. This mirrors the authoritative report and remains valid for
    # templates that do not occur every day.
    instances_by_template = _instances_by_template(instances)
    for physician_id in cohort_ids:
        if deadline_reached('create_same_shift_constraints'):
            return _copy_state(state), scoring, debug
        contract = contract_by_physician.get(physician_id)
        same_shift_rule = _same_shift_rule(contract) if contract is not None else None
        if same_shift_rule is None:
            continue
        max_streak, penalty = same_shift_rule
        fixed_ids = {instance.id for instance in fixed_by_physician[physician_id]}
        for shift_template_id, template_instances in instances_by_template.items():
            assigned = []
            for instance in template_instances:
                if instance.id in fixed_ids:
                    assigned.append(1)
                    continue
                instance_vars = movable_vars_by_physician_instance.get(
                    (physician_id, instance.id), []
                )
                assigned.append(sum(instance_vars) if instance_vars else 0)
            for start_index in range(max(len(assigned) - max_streak, 0)):
                values = assigned[start_index:start_index + max_streak + 1]
                previous = assigned[start_index - 1] if start_index else 0
                streak_start = model_and(
                    values[0], 1 - previous,
                    f'same_shift_start_{physician_id}_{shift_template_id}_{start_index}',
                )
                values = [streak_start, *values[1:]]
                if any(isinstance(value, int) and value == 0 for value in values):
                    continue
                if all(isinstance(value, int) and value == 1 for value in values):
                    objective_terms.append(int(penalty * 60))
                    continue
                excess = model.new_bool_var(
                    f'same_shift_excess_{physician_id}_{shift_template_id}_{start_index}'
                )
                for value in values:
                    model.add(excess <= value)
                model.add(excess >= sum(values) - len(values) + 1)
                objective_terms.append(int(penalty * 60) * excess)

    # A block-start proxy lets the solver move several nights together instead
    # of producing the isolated-night states that trap pairwise hill climbing.
    night_slots_by_physician_date = defaultdict(list)
    fixed_night_dates = defaultdict(set)
    for physician_id, fixed_instances in fixed_by_physician.items():
        fixed_night_dates[physician_id] = {
            instance.date for instance in fixed_instances if instance.shift_template.night_shift
        }
    all_dates = sorted({instance.date for instance in instances})

    for slot, (instance, _owner_id) in enumerate(movable):
        if instance.shift_template.night_shift:
            for physician_id in cohort_ids:
                if (slot, physician_id) in variables:
                    night_slots_by_physician_date[physician_id, instance.date].append(
                        variables[slot, physician_id]
                    )
    for physician_id in cohort_ids:
        if deadline_reached('create_night_constraints'):
            return _copy_state(state), scoring, debug
        night_by_date = {}
        for day in all_dates:
            if day in fixed_night_dates[physician_id]:
                night_by_date[day] = 1
                continue
            date_vars = night_slots_by_physician_date.get((physician_id, day), [])
            if not date_vars:
                night_by_date[day] = 0
                continue
            night = model.new_bool_var(f'night_{physician_id}_{day.isoformat()}')
            model.add(night == sum(date_vars))
            night_by_date[day] = night
        contract = contract_by_physician.get(physician_id)
        settings = _night_settings(contract) if contract is not None else {}
        # Configured night-volume rules, including deduplication of equivalent
        # minimum rules, mirror the full scorer's period windows.
        seen_minimums = set()
        for rule in _unique_night_period_rules(settings):
            period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
            for window_start, window_end in _period_windows(instances, period_type):
                fixed_count = sum(
                    1 for instance in fixed_by_physician[physician_id]
                    if instance.shift_template.night_shift
                    and window_start <= instance.date <= window_end
                )
                terms = [
                    variable
                    for slot, (instance, _owner_id) in enumerate(movable)
                    if instance.shift_template.night_shift
                    and window_start <= instance.date <= window_end
                    and (variable := variables.get((slot, physician_id))) is not None
                ]
                total = fixed_count + sum(terms)
                maximum_possible = fixed_count + len(terms)
                min_shifts = _decimal_or_none(rule.get('min_shifts'))
                min_weight = _decimal_or_none(rule.get('min_penalty_weight'))
                minimum_key = (window_start, window_end, min_shifts)
                if (
                    min_shifts is not None and min_shifts > 0
                    and min_weight is not None and min_weight > 0
                    and minimum_key not in seen_minimums
                ):
                    seen_minimums.add(minimum_key)
                    under = model.new_int_var(
                        0, max(maximum_possible, int(min_shifts), 1),
                        f'night_under_{physician_id}_{window_start.isoformat()}',
                    )
                    model.add(under >= int(min_shifts) - total)
                    objective_terms.append(int(min_weight * 60) * under)
                max_shifts = _decimal_or_none(rule.get('max_shifts'))
                max_weight = _decimal_or_none(rule.get('max_penalty_weight'))
                if (
                    max_shifts is not None and max_shifts >= 0
                    and max_weight is not None and max_weight > 0
                ):
                    over = model.new_int_var(
                        0, max(maximum_possible, int(max_shifts), 1),
                        f'night_over_{physician_id}_{window_start.isoformat()}',
                    )
                    model.add(over >= total - int(max_shifts))
                    objective_terms.append(int(max_weight * 60) * over)
        min_consecutive = _configured_positive_int(
            settings, 'min_consecutive_night_shifts',
        )
        max_consecutive = _configured_positive_int(
            settings, 'max_consecutive_night_shifts',
        )
        max_consecutive_penalty = _configured_positive_penalty(
            settings,
            'max_consecutive_night_shifts_penalty_weight',
            DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
        )
        for start_index in range(
            0,
            max(len(all_dates) - max_consecutive, 0) if max_consecutive else 0,
        ):
            window = all_dates[start_index:start_index + max_consecutive + 1]
            if all(
                next_day == day + timedelta(days=1)
                for day, next_day in zip(window, window[1:])
            ):
                previous = night_by_date.get(window[0] - timedelta(days=1), 0)
                block_start = model_and(
                    night_by_date[window[0]], 1 - previous,
                    f'night_max_start_{physician_id}_{start_index}',
                )
                excess = model.new_bool_var(
                    f'night_excess_{physician_id}_{start_index}'
                )
                model.add(
                    excess >= block_start + sum(
                        night_by_date[day] for day in window[1:]
                    ) - max_consecutive
                )
                objective_terms.append(
                    int(max_consecutive_penalty * 60) * excess
                )
        block_starts = {}
        block_ends = {}
        for index, day in enumerate(all_dates):
            current_night = night_by_date[day]
            if isinstance(current_night, int) and current_night == 0:
                continue
            previous = night_by_date.get(day - timedelta(days=1), 0)
            block_start = model.new_bool_var(f'block_start_{physician_id}_{index}')
            model.add(block_start >= current_night - previous)
            model.add(block_start <= current_night)
            if isinstance(previous, int):
                if previous == 1:
                    model.add(block_start == 0)
            else:
                model.add(block_start <= 1 - previous)
            block_starts[day] = block_start
            following = night_by_date.get(day + timedelta(days=1), 0)
            block_end = model.new_bool_var(f'block_end_{physician_id}_{index}')
            model.add(block_end >= current_night - following)
            model.add(block_end <= current_night)
            if isinstance(following, int):
                if following == 1:
                    model.add(block_end == 0)
            else:
                model.add(block_end <= 1 - following)
            block_ends[day] = block_end
        if min_consecutive and min_consecutive > 1:
            min_consecutive_penalty = _configured_positive_penalty(
                settings,
                'min_consecutive_night_shifts_penalty_weight',
                DEFAULT_CONSECUTIVE_NIGHTS_PENALTY,
            )
            for day, block_start in block_starts.items():
                complete = block_start
                for offset in range(1, min_consecutive):
                    complete = model_and(
                        complete,
                        night_by_date.get(day + timedelta(days=offset), 0),
                        f'night_complete_{physician_id}_{day.isoformat()}_{offset}',
                    )
                missing = model_and(
                    block_start, 1 - complete,
                    f'night_short_{physician_id}_{day.isoformat()}',
                )
                objective_terms.append(int(min_consecutive_penalty * 60) * missing)

        # Recovery severity is the number of configured days still missing.
        # Only the earliest subsequent assignment/block is authoritative.
        days_after = _configured_positive_int(settings, 'days_off_after_night_block')
        days_after_weight = _configured_positive_penalty(
            settings, 'days_off_after_night_block_penalty_weight', Decimal('0'),
        )
        if days_after is not None and days_after_weight > 0:
            for day, block_end in block_ends.items():
                earlier_non_night = []
                for offset in range(1, days_after + 1):
                    on_day = non_night_by_physician_date.get(
                        (physician_id, day + timedelta(days=offset)), 0,
                    )
                    no_earlier = 1 - model_or(
                        earlier_non_night,
                        f'no_earlier_non_night_{physician_id}_{day.isoformat()}_{offset}',
                    )
                    first_on_day = model_and(
                        on_day, no_earlier,
                        f'first_non_night_{physician_id}_{day.isoformat()}_{offset}',
                    )
                    violation = model_and(
                        block_end, first_on_day,
                        f'night_recovery_{physician_id}_{day.isoformat()}_{offset}',
                    )
                    missing_days = days_after - (offset - 1)
                    objective_terms.append(
                        int(days_after_weight * missing_days * 60) * violation
                    )
                    earlier_non_night.append(on_day)

        days_before = _configured_positive_int(
            settings, 'days_off_before_next_night_shift',
        )
        days_before_weight = _configured_positive_penalty(
            settings, 'days_off_before_next_night_shift_penalty_weight', Decimal('0'),
        )
        if days_before is not None and days_before_weight > 0:
            for day, block_end in block_ends.items():
                earlier_block_starts = []
                for offset in range(2, days_before + 1):
                    on_day = block_starts.get(
                        day + timedelta(days=offset), 0,
                    )
                    no_earlier = 1 - model_or(
                        earlier_block_starts,
                        f'no_earlier_night_{physician_id}_{day.isoformat()}_{offset}',
                    )
                    first_on_day = model_and(
                        on_day, no_earlier,
                        f'first_night_{physician_id}_{day.isoformat()}_{offset}',
                    )
                    violation = model_and(
                        block_end, first_on_day,
                        f'next_night_recovery_{physician_id}_{day.isoformat()}_{offset}',
                    )
                    missing_days = days_before - (offset - 1)
                    objective_terms.append(
                        int(days_before_weight * missing_days * 60) * violation
                    )
                    earlier_block_starts.append(on_day)

    # Ordinary repair prefers assignment stability. During a diversified
    # restart, signed tie weights deliberately produce a different solution
    # among otherwise equivalent neighborhood optima.
    for slot, (_instance, owner_id) in enumerate(movable):
        if deadline_reached('create_stability_objective'):
            return _copy_state(state), scoring, debug
        for physician_id in cohort_ids:
            variable = variables.get((slot, physician_id))
            if variable is not None and physician_id != owner_id:
                tie_weight = (
                    rng.randint(-7, 7)
                    if diversification_bias
                    else rng.randint(1, 7)
                )
                objective_terms.append(tie_weight * variable)
    model.minimize(sum(objective_terms))

    remaining_seconds = neighborhood_deadline - clock()
    if should_stop() or remaining_seconds < 0.1:
        debug['stopped'] = True
        debug['stopped_stage'] = 'before_solver'
        return _copy_state(state), scoring, debug

    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = max(
        min(float(time_limit_seconds), remaining_seconds), 0.1,
    )
    solver.parameters.num_search_workers = 8
    solver.parameters.random_seed = rng.randrange(1, 2_000_000_000)
    debug['solver_workers'] = solver.parameters.num_search_workers
    status = solver.solve(model)
    debug['attempts'] = 1
    debug['solver_status'] = solver.status_name(status)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return _copy_state(state), scoring, debug

    trial = _copy_state(state)
    for instance, owner_id in movable:
        if owner_id in trial[instance.id]:
            trial[instance.id].remove(owner_id)
    for slot, (instance, _owner_id) in enumerate(movable):
        for physician_id in cohort_ids:
            variable = variables.get((slot, physician_id))
            if variable is not None and solver.boolean_value(variable):
                trial[instance.id].append(physician_id)
                break
    trial_scoring = _score_schedule(
        instances, physicians, trial, targets, contract_by_physician,
        requests_by_physician_date, eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    debug['candidates'] = 1
    debug['score_before'] = float(scoring['score'])
    debug['score_after'] = float(trial_scoring['score'])
    debug['breakdown_before'] = {
        key: float(value) for key, value in scoring['breakdown'].items()
    }
    debug['breakdown_after'] = {
        key: float(value) for key, value in trial_scoring['breakdown'].items()
    }
    score_increase = trial_scoring['score'] - scoring['score']
    debug['assignment_distance'] = sum(
        len(set(state[instance.id]).symmetric_difference(trial[instance.id]))
        for instance in instances
    ) // 2
    acceptable_increase = (
        maximum_score_increase is None
        or score_increase <= Decimal(str(maximum_score_increase))
    )
    if (
        _optimization_priority(trial_scoring) < _optimization_priority(scoring)
        or (
            allow_non_improving
            and debug['assignment_distance'] > 0
            and acceptable_increase
        )
    ):
        debug['accepted'] = True
        debug['accepted_for_diversification'] = score_increase >= 0
        return trial, trial_scoring, debug
    return _copy_state(state), scoring, debug


def _state_assignment_distance(left_state, right_state):
    """Count assignment ownership changes between two complete states."""
    instance_ids = set(left_state).union(right_state)
    return sum(
        len(
            set(left_state.get(instance_id, ())).symmetric_difference(
                right_state.get(instance_id, ())
            )
        )
        for instance_id in instance_ids
    ) // 2


def _constraint_boundary_padding_days(contract_by_physician, maximum=7):
    """Return bounded context needed around a reconstruction window.

    Temporal rules can be violated just outside a selected date range. Moving
    the boundary assignments as part of the same neighborhood gives CP-SAT a
    chance to repair that interaction instead of merely observing it as fixed
    context. The cap keeps long blocks computationally bounded.
    """
    configured = [1]
    for contract in contract_by_physician.values():
        night_settings = _night_settings(contract)
        workload_settings = (
            contract.workload_settings
            if isinstance(contract.workload_settings, dict) else {}
        )
        for key in (
            'min_consecutive_night_shifts',
            'max_consecutive_night_shifts',
            'days_off_after_night_block',
            'days_off_before_next_night_shift',
        ):
            value = _configured_positive_int(night_settings, key)
            if value is not None:
                configured.append(value)
        max_days = _configured_positive_int(workload_settings, 'max_days_in_row')
        if max_days is not None:
            configured.append(max_days)
    return min(max(configured), maximum)


def _adaptive_violation_focuses(
    *, instances, physicians, state, scoring, contract_by_physician,
    requests_by_physician_date,
    include_circadian=False,
):
    """Return weighted physician/date seeds for destroy-and-repair windows.

    These are derived from the authoritative score reports rather than from a
    schedule-block-specific rule.  A restart can therefore target whichever
    configured constraints are active in the current problem.
    """
    dates_by_iso = {instance.date.isoformat(): instance.date for instance in instances}
    focuses = []

    def add_focus(row, penalty=None):
        physician_id = row.get('physician_id')
        if physician_id is None:
            return
        dates = [
            dates_by_iso[value]
            for value in row.get('dates_involved', ())
            if value in dates_by_iso
        ]
        for key in ('period_start', 'period_end'):
            value = row.get(key)
            if value in dates_by_iso:
                dates.append(dates_by_iso[value])
        amount = Decimal(str(
            penalty
            if penalty is not None
            else row.get('penalty_amount', row.get('penalty', 0))
        ))
        if amount <= 0:
            return
        focuses.append({
            'physician_ids': {physician_id},
            'dates': sorted(set(dates)),
            'penalty': amount,
            'violation_type': row.get('violation_type', 'WORKLOAD'),
            'instance_ids': {
                int(instance_id)
                for instance_id in row.get('shift_instance_ids', ())
                if str(instance_id).isdigit()
            },
        })

    for row in scoring.get('workload_score_rows', ()):
        for rule_row in row.get('rule_rows', ()):
            if Decimal(str(rule_row.get('score_contribution', 0))) > 0:
                add_focus(
                    {'physician_id': row['physician_id'], **rule_row},
                    rule_row['score_contribution'],
                )
    for row in scoring.get('same_shift_violations', ()):
        add_focus({**row, 'violation_type': 'SAME_SHIFT_STREAK'})
    for row in _night_violation_report(
        instances, physicians, state, contract_by_physician,
    ).get('night_violations', ()):
        add_focus(row)
    for row in _weekend_volume_report(
        instances, physicians, state, contract_by_physician, details=True,
    ).get('violations', ()):
        add_focus(row)
    for row in _shift_period_report(
        instances, physicians, state, contract_by_physician, details=True,
    ).get('violations', ()):
        add_focus(row)
    for row in _request_scoring_rows(
        instances, physicians, state, contract_by_physician,
        requests_by_physician_date,
    ):
        add_focus(row)
    if include_circadian:
        for row in _circadian_violation_report(
            instances, physicians, state, contract_by_physician,
            details=True,
        ).get('violations', ()):
            add_focus(row)

    return sorted(
        focuses,
        key=lambda focus: (focus['penalty'], len(focus['dates'])),
        reverse=True,
    )


def _adaptive_repair_order(repairs, repair_stats, cycle):
    """Spend continuation time on repairs that are producing global progress.

    Every repair receives an initial trial.  Thereafter, productive repairs are
    ranked by authoritative score reduction per second.  Repeatedly
    unproductive repairs receive an exponentially increasing, bounded
    cooldown instead of consuming the same four-second slice every cycle.
    """
    ordered = []
    for original_index, repair_row in enumerate(repairs):
        repair_name = repair_row[0]
        stats = repair_stats.get(repair_name) or {}
        if int(stats.get('cooldown_until_cycle', 0)) > cycle:
            continue
        calls = int(stats.get('epoch_calls', stats.get('calls', 0)))
        gain = float(
            stats.get('recent_score_improvement', stats.get('score_improvement', 0)) or 0
        )
        runtime = max(float(
            stats.get('recent_runtime_seconds', stats.get('runtime_seconds', 0)) or 0
        ), 0.001)
        if calls == 0:
            category = 0  # Give every strategy one evidence-gathering slice.
            rate = 0.0
        elif gain > 0:
            category = -1
            rate = gain / runtime
        else:
            category = 1
            rate = 0.0
        ordered.append((
            category,
            -rate,
            int(stats.get('consecutive_no_gain_calls', 0)),
            original_index,
            repair_row,
        ))
    return [row[-1] for row in sorted(ordered)]


def _adaptive_repair_slice_seconds(stats):
    """Choose a bounded strategy slice from retained global-score evidence.

    New and productive strategies receive the full slice. Strategies that
    repeatedly fail to improve the retained global best still receive short
    exploratory retries, allowing them to become useful after another repair
    changes the schedule without repeatedly consuming a full slice.
    """
    calls = int(stats.get('epoch_calls', stats.get('calls', 0)) or 0)
    if calls == 0:
        if int(stats.get('consecutive_empty_calls', 0) or 0) >= 2:
            return 1.0
        if int(stats.get('consecutive_no_gain_calls', 0) or 0) >= 2:
            return 1.5
        return 4.0
    recent_gain = float(
        stats.get('recent_score_improvement', stats.get('score_improvement', 0)) or 0
    )
    if recent_gain > 0:
        return 4.0
    no_gain_calls = int(stats.get('consecutive_no_gain_calls', 0) or 0)
    if no_gain_calls >= 4:
        return 1.0
    if no_gain_calls >= 2:
        return 1.5
    return 2.0


def _record_adaptive_repair_productivity(
    stats, *, score_gain, runtime_seconds, cycle, attempts=None,
):
    """Update one repair's ROI and back it off after repeated zero-gain calls."""
    stats['runtime_seconds'] = (
        float(stats.get('runtime_seconds', 0) or 0) + float(runtime_seconds)
    )
    stats['score_improvement'] = float(stats.get('score_improvement', 0) or 0) + float(score_gain)
    stats['recent_runtime_seconds'] = (
        float(stats.get('recent_runtime_seconds', 0) or 0) * 0.7
        + float(runtime_seconds)
    )
    stats['recent_score_improvement'] = (
        float(stats.get('recent_score_improvement', 0) or 0) * 0.7
        + float(score_gain)
    )
    empty_call = attempts == 0
    if empty_call:
        stats['consecutive_empty_calls'] = (
            int(stats.get('consecutive_empty_calls', 0)) + 1
        )
    elif attempts is not None:
        stats['consecutive_empty_calls'] = 0
    if score_gain > 0:
        stats['consecutive_no_gain_calls'] = 0
        stats['cooldown_until_cycle'] = cycle
    else:
        zero_calls = int(stats.get('consecutive_no_gain_calls', 0)) + 1
        stats['consecutive_no_gain_calls'] = zero_calls
        if empty_call:
            # Some repairs spend most of their slice constructing an
            # authoritative report before discovering that the current state
            # contains no move to evaluate. Retrying one after every small
            # best or diversification wastes a large fraction of a long-block
            # run. Keep checking it periodically, but back it off immediately
            # and increasingly while it continues to return no candidates.
            empty_calls = int(stats['consecutive_empty_calls'])
            cooldown_cycles = min(12, 2 ** min(empty_calls + 1, 3))
            stats['cooldown_until_cycle'] = cycle + cooldown_cycles + 1
        elif zero_calls >= 2:
            cooldown_cycles = min(8, 2 ** min(zero_calls - 2, 3))
            stats['cooldown_until_cycle'] = cycle + cooldown_cycles + 1
    total_runtime = max(float(stats.get('recent_runtime_seconds', 0) or 0), 0.001)
    stats['score_improvement_per_second'] = (
        float(stats['recent_score_improvement']) / total_runtime
    )


def _run_adaptive_search_rounds(
    *, instances, physicians, initial_state, initial_scoring, manual_pairs, targets,
    contract_by_physician, requests_by_physician_date,
    eligible_facilities_by_physician, minimum_rest_by_physician,
    search_budget, rng, debug, progress_callback=None,
    distribution_focus=False,
):
    """Repeat the current continuation neighborhoods while retaining the best valid state."""
    best_state = _copy_state(initial_state)
    best_scoring = initial_scoring
    repairs = []
    if _unfilled_slot_count(instances, initial_state):
        repairs.append(('direct_coverage', _repair_direct_coverage, {}))
    standard_repairs = [
        ('weekend_support_swaps', _repair_weekend_support_swaps, {}),
        ('general_reassignments', _repair_general_constraint_reassignments, {}),
        ('general_swaps', _repair_general_constraint_swaps, {}),
        ('workload_transfers', _repair_workload_transfers, {}),
        ('night_minimum', _repair_night_minimum_distribution, {}),
        ('night_maximum', _repair_night_spacing_swaps, {'maximum_only': True}),
        ('night_recovery', _repair_recovery_day_swaps, {}),
        ('night_spacing', _repair_night_spacing_swaps, {}),
    ]
    proportional_repair = (
        'proportional_distribution', _repair_proportional_distribution_swaps, {},
    )
    repairs.extend(
        [proportional_repair, *standard_repairs]
        if distribution_focus
        else [*standard_repairs, proportional_repair]
    )
    repair_stats = debug.setdefault('repair_stats', {})
    debug.setdefault('restarts', 0)
    debug.setdefault('proactive_restarts', 0)
    debug.setdefault('best_chain_restarts', 0)
    debug.setdefault('seed_epochs', 0)
    debug.setdefault('pipeline_epoch_restarts', 0)
    debug.setdefault('pipeline_epochs', [])
    debug.setdefault('best_chain_details', [])
    debug.setdefault('restart_details', [])
    exploration_state = _copy_state(best_state)
    instances_by_id = {instance.id: instance for instance in instances}
    locked_open_instance_ids = {instance.id for instance in instances if instance.is_locked_open}
    budget_clock = getattr(search_budget, 'clock', monotonic)
    last_diversification_at = budget_clock()
    pipeline_epoch_number = 1
    pipeline_epoch_started_at = budget_clock()
    pipeline_epoch_start_score = best_scoring['score']
    pipeline_epoch_start_improvements = int(debug.get('improvements', 0))
    pipeline_epoch_start_primary_improvements = int(
        debug.get('primary_improvements', 0)
    )
    pipeline_epoch_start_proportionality_improvements = int(
        debug.get('proportionality_improvements', 0)
    )
    pipeline_epoch_seed = None
    pipeline_epoch_kind = 'initial'
    pipeline_epoch_open = True
    consecutive_exhausted_pipeline_epochs = 0
    debug['pipeline_epoch_controller'] = 'productivity_driven'
    debug['optimization_focus'] = (
        OptimizerRun.OptimizationFocus.DISTRIBUTION
        if distribution_focus
        else OptimizerRun.OptimizationFocus.STANDARD
    )
    debug.setdefault('primary_improvements', 0)
    debug.setdefault('proportionality_improvements', 0)
    debug['pipeline_epoch_seconds'] = None
    debug.setdefault('consecutive_exhausted_pipeline_epochs', 0)
    debug.setdefault('deep_pipeline_epoch_restarts', 0)
    debug.setdefault('deep_pipeline_epoch_details', [])
    debug.setdefault('structural_deep_pipeline_epoch_restarts', 0)
    debug.setdefault('structural_deep_restart_decisions', [])
    debug.setdefault('structural_focus_cursor', 0)
    debug.setdefault('coupled_weekend_repair_activations', 0)
    cycles_without_global_improvement = 0
    best_generation = 0
    primary_best_generation = 0
    proactive_restart_interval_seconds = min(
        30,
        max(float(getattr(search_budget, 'stall_seconds', 120)) / 4, 10),
    )

    def keep_progress(candidate_state, candidate_scoring):
        nonlocal best_state, best_scoring, best_generation, primary_best_generation
        candidate_priority = _state_result_priority(
            instances, candidate_state, candidate_scoring,
        )
        previous_priority = _state_result_priority(
            instances, best_state, best_scoring,
        )
        valid = (
            candidate_priority[0] == 0
            and all(pid in candidate_state[sid] for sid, pid in manual_pairs)
        )
        search_budget.observe(candidate_scoring['score'], valid=valid)
        if (
            valid
            and candidate_priority
            < previous_priority
        ):
            best_state = _copy_state(candidate_state)
            best_scoring = candidate_scoring
            best_generation += 1
            debug['improvements'] += 1
            if candidate_priority[:-1] < previous_priority[:-1]:
                primary_best_generation += 1
                debug['primary_improvements'] += 1
            else:
                debug['proportionality_improvements'] += 1
                if distribution_focus:
                    # In distribution focus, score-neutral proportionality
                    # progress renews the focus-mode search window. Standard
                    # mode deliberately does not let it postpone escalation.
                    search_budget.last_improvement = budget_clock()
                    if search_budget.restart_count:
                        search_budget.improved_since_restart = True
            if progress_callback is not None:
                progress_callback(best_scoring['score'])
            return True
        return False

    def diversify_from_best():
        """Leave the local basin with violation-directed destroy and repair.

        The global best remains untouched. The exploration state may become
        temporarily worse within a bounded temperature so subsequent repairs
        can cross a local-score barrier.
        """
        # Keep the entire diversification attempt bounded, not only its
        # constraint-solver phase. Pairwise kick evaluation can be expensive
        # on multi-month blocks because every candidate is fully rescored.
        # Without this shared deadline a single restart could run far beyond
        # the optimizer's absolute SearchBudget deadline.
        structural_restart = pipeline_epoch_kind == 'structural_deep'
        diversification_slice_seconds = 8 if structural_restart else 4
        diversification_deadline = min(
            budget_clock() + diversification_slice_seconds,
            search_budget.started_at + search_budget.total_seconds,
        )

        def diversification_should_stop():
            return (
                search_budget.reason() is not None
                or budget_clock() >= diversification_deadline
            )

        exploration = _copy_state(best_state)
        exploration_scoring = best_scoring
        focuses = _adaptive_violation_focuses(
            instances=instances, physicians=physicians, state=best_state,
            scoring=best_scoring,
            contract_by_physician=contract_by_physician,
            requests_by_physician_date=requests_by_physician_date,
        )
        focus = None
        if focuses:
            if structural_restart:
                # The one permitted structural restart works through the
                # dominant remaining rule families instead of repeating the
                # ordinary random top-twelve selection with a different seed.
                focus_pool = focuses[:min(3, len(focuses))]
                focus = focus_pool[
                    int(debug['structural_focus_cursor']) % len(focus_pool)
                ]
                debug['structural_focus_cursor'] += 1
            else:
                # Select among several expensive violations rather than repeatedly
                # rebuilding the same highest-scoring physician cohort.
                focus = rng.choice(focuses[:min(12, len(focuses))])
        schedule_start = min(instance.date for instance in instances)
        schedule_end = max(instance.date for instance in instances)
        window_days = rng.choice(
            (42, 56, 70, 84)
            if structural_restart
            else (14, 21, 28, 42)
        )
        focus_dates = focus['dates'] if focus else []
        anchor = rng.choice(focus_dates) if focus_dates else rng.choice(instances).date
        core_start = max(
            schedule_start,
            anchor - timedelta(days=rng.randrange(0, max(window_days // 3, 1) + 1)),
        )
        core_end = min(
            schedule_end,
            core_start + timedelta(days=window_days - 1),
        )
        boundary_padding = _constraint_boundary_padding_days(
            contract_by_physician,
        )
        focus_start = max(
            schedule_start, core_start - timedelta(days=boundary_padding),
        )
        focus_end = min(
            schedule_end, core_end + timedelta(days=boundary_padding),
        )
        # Later restarts are cooler: they may still leave the basin, but cannot
        # discard an increasingly large fraction of the best score.
        temperature_ratio = max(
            Decimal('0.04'),
            Decimal('0.16') - Decimal(debug.get('restarts', 0)) * Decimal('0.04'),
        )
        maximum_score_increase = max(
            Decimal('5000'), best_scoring['score'] * temperature_ratio,
        )
        cohort_size = rng.choice(
            (14, 16, 18) if structural_restart else (8, 10, 12)
        )
        solver_state, solver_scoring, solver_debug = (
            _solve_bounded_multi_physician_neighborhood(
                instances=instances, physicians=physicians,
                state=exploration, scoring=exploration_scoring,
                manual_pairs=manual_pairs, targets=targets,
                contract_by_physician=contract_by_physician,
                requests_by_physician_date=requests_by_physician_date,
                eligible_facilities_by_physician=eligible_facilities_by_physician,
                minimum_rest_by_physician=minimum_rest_by_physician,
                rng=rng,
                focus_physician_ids=(focus or {}).get('physician_ids'),
                focus_start=focus_start, focus_end=focus_end,
                cohort_size=cohort_size,
                allow_non_improving=True,
                maximum_score_increase=maximum_score_increase,
                diversification_bias=True,
                should_stop=diversification_should_stop,
                time_limit_seconds=min(
                    diversification_slice_seconds,
                    max(
                        diversification_deadline - budget_clock(),
                        0.1,
                    ),
                    max(
                        search_budget.total_seconds
                        - (search_budget.clock() - search_budget.started_at),
                        0.1,
                    ),
                ),
            )
        )
        if solver_debug.get('accepted'):
            exploration, exploration_scoring = solver_state, solver_scoring
            keep_progress(exploration, exploration_scoring)
        focus_physician_ids = set((focus or {}).get('physician_ids', ()))
        pairs = [
            pair for pair in _optimizer_pairs(exploration, manual_pairs)
            if (
                focus_start <= instances_by_id[pair[0]].date <= focus_end
                or pair[1] in focus_physician_ids
            )
        ]
        if len(pairs) < 2:
            return exploration, {
                'perturbed': _state_assignment_distance(best_state, exploration) > 0,
                'attempts': 0,
                'constraint_solver': solver_debug,
                'violation_focus': (focus or {}).get('violation_type'),
                'focus_physician_ids': sorted(focus_physician_ids),
                'focus_start': focus_start.isoformat(),
                'focus_end': focus_end.isoformat(),
                'core_focus_start': core_start.isoformat(),
                'core_focus_end': core_end.isoformat(),
                'boundary_padding_days': boundary_padding,
                'cohort_size': cohort_size,
                'maximum_score_increase': float(maximum_score_increase),
                'score_after_kick': float(exploration_scoring['score']),
                'distance_from_best': _state_assignment_distance(
                    best_state, exploration,
                ),
            }
        target_kicks = (
            min(12, max(6, len(pairs) // 180))
            if structural_restart
            else min(8, max(3, len(pairs) // 250))
        )
        total_attempts = 0
        applied = []
        for kick_index in range(target_kicks):
            if diversification_should_stop():
                break
            pairs = _optimizer_pairs(exploration, manual_pairs)
            candidates = []
            attempt_limit = min(
                140 if structural_restart else 80,
                len(pairs) * 2,
            )
            for _ in range(attempt_limit):
                if diversification_should_stop():
                    break
                total_attempts += 1
                left, right = rng.sample(pairs, 2)
                result = evaluate_plateau_pairwise_swap(
                    instances=instances, physicians=physicians, state=exploration,
                    instances_by_id=instances_by_id, manual_pairs=manual_pairs,
                    locked_open_instance_ids=locked_open_instance_ids,
                    targets=targets, contract_by_physician=contract_by_physician,
                    requests_by_physician_date=requests_by_physician_date,
                    eligible_facilities_by_physician=eligible_facilities_by_physician,
                    minimum_rest_by_physician=minimum_rest_by_physician,
                    current_score=exploration_scoring['score'],
                    left_instance_id=left[0], left_physician_id=left[1],
                    right_instance_id=right[0], right_physician_id=right[1],
                )
                if result.get('legal'):
                    projected_score = (
                        result.get('scoring') or {}
                    ).get('score', exploration_scoring['score'] + result.get('score_delta', 0))
                    if projected_score <= best_scoring['score'] + maximum_score_increase:
                        candidates.append((result.get('score_delta', Decimal('0')), left, right, result))
            if not candidates:
                break
            # Prefer a modest disruption, but deliberately continue after a
            # direct improvement so the restart actually enters a new basin.
            non_improving = [candidate for candidate in candidates if candidate[0] >= 0]
            candidate_pool = non_improving or candidates
            _delta, left, right, selected = min(candidate_pool, key=lambda row: row[0])
            exploration = selected['state']
            exploration_scoring = selected.get('scoring') or _score_schedule(
                instances, physicians, exploration, targets, contract_by_physician,
                requests_by_physician_date, eligible_facilities_by_physician,
                minimum_rest_by_physician,
            )
            keep_progress(exploration, exploration_scoring)
            applied.append({
                'kick': kick_index + 1,
                'left_shift_instance_id': left[0],
                'right_shift_instance_id': right[0],
                'score_after': float(exploration_scoring['score']),
            })

        return exploration, {
            'perturbed': bool(applied),
            'attempts': total_attempts,
            'constraint_solver': solver_debug,
            'violation_focus': (focus or {}).get('violation_type'),
            'focus_physician_ids': sorted(focus_physician_ids),
            'focus_start': focus_start.isoformat(),
            'focus_end': focus_end.isoformat(),
            'core_focus_start': core_start.isoformat(),
            'core_focus_end': core_end.isoformat(),
            'boundary_padding_days': boundary_padding,
            'cohort_size': cohort_size,
            'structural_restart': structural_restart,
            'maximum_score_increase': float(maximum_score_increase),
            'kicks_applied': len(applied),
            'kick_details': applied,
            'score_after_kick': float(exploration_scoring['score']),
            'distance_from_best': _state_assignment_distance(
                best_state, exploration,
            ),
        }

    active_repairs = list(repairs)

    def launch_diversification(trigger):
        nonlocal rng, active_repairs, exploration_state, last_diversification_at
        diversification_started = monotonic()
        restart_seed = rng.getrandbits(63)
        rng = random.Random(restart_seed)
        active_repairs = list(repairs)
        exploration_state, restart_detail = diversify_from_best()
        debug['restarts'] += 1
        if trigger == 'proactive':
            debug['proactive_restarts'] += 1
        # A reconstructed state changes the available moves, so previously
        # unproductive strategies deserve one new trial in the new basin.
        # The exception is a repair that could not produce even one candidate:
        # preserve that stronger cooldown and retry it periodically instead of
        # paying its setup cost after every diversification.
        for stats in repair_stats.values():
            if int(stats.get('consecutive_empty_calls', 0)):
                continue
            stats['cooldown_until_cycle'] = debug['cycles']
            # A new basin merits another trial, but it does not erase lifetime
            # evidence that a strategy has repeatedly failed to improve the
            # retained global best. Preserving this count prevents frequent
            # proactive restarts from restoring every strategy to a full
            # four-second slice while the cleared cooldown still permits the
            # strategy to prove that the new basin made it productive.
        debug['restart_details'].append({
            'restart': debug['restarts'],
            'trigger': trigger,
            'seed': restart_seed,
            'runtime_seconds': monotonic() - diversification_started,
            **restart_detail,
        })
        last_diversification_at = budget_clock()

    def continue_from_new_best(previous_score, trigger_repair):
        """Start a fresh seeded search from the newly improved global best."""
        nonlocal rng, active_repairs, exploration_state, last_diversification_at
        continuation_seed = rng.getrandbits(63)
        rng = random.Random(continuation_seed)
        exploration_state = _copy_state(best_state)
        active_repairs = list(repairs)
        # This is a continuation from a slightly better version of the same
        # basin, not a reconstructed schedule.  Preserve each repair's
        # productivity and cooldown evidence.  Clearing it here caused every
        # small gain to re-enable all of the expensive zero-yield repairs,
        # repeatedly spending four-second slices on strategies that had
        # already demonstrated that they could not help this neighborhood.
        # A true diversification restart below still reopens every strategy
        # once because it materially changes the available moves.
        debug['best_chain_restarts'] += 1
        debug['best_chain_details'].append({
            'chain': debug['best_chain_restarts'],
            'trigger_repair': trigger_repair,
            'seed': continuation_seed,
            'score_before': float(previous_score),
            'score_after': float(best_scoring['score']),
        })
        last_diversification_at = budget_clock()

    def finish_pipeline_epoch(trigger):
        nonlocal pipeline_epoch_open
        if not pipeline_epoch_open:
            return None
        detail = {
            'epoch': pipeline_epoch_number,
            'seed': pipeline_epoch_seed,
            'restart_mode': pipeline_epoch_kind,
            'trigger': trigger,
            'starting_score': float(pipeline_epoch_start_score),
            'ending_score': float(best_scoring['score']),
            'score_improvement': float(
                max(pipeline_epoch_start_score - best_scoring['score'], Decimal('0'))
            ),
            'improvements': (
                int(debug.get('improvements', 0))
                - pipeline_epoch_start_improvements
            ),
            'primary_improvements': (
                int(debug.get('primary_improvements', 0))
                - pipeline_epoch_start_primary_improvements
            ),
            'proportionality_improvements': (
                int(debug.get('proportionality_improvements', 0))
                - pipeline_epoch_start_proportionality_improvements
            ),
            'runtime_seconds': budget_clock() - pipeline_epoch_started_at,
        }
        detail['productive'] = _pipeline_epoch_is_productive(
            primary_improvements=detail['primary_improvements'],
            proportionality_improvements=(
                detail['proportionality_improvements']
            ),
            distribution_focus=distribution_focus,
        )
        debug['pipeline_epochs'].append(detail)
        pipeline_epoch_open = False
        return detail

    def renew_pipeline_epoch(trigger):
        """Reopen the complete repair portfolio from the global best."""
        nonlocal rng, active_repairs, exploration_state, last_diversification_at
        nonlocal pipeline_epoch_number, pipeline_epoch_started_at
        nonlocal pipeline_epoch_start_score, pipeline_epoch_start_improvements
        nonlocal pipeline_epoch_start_primary_improvements
        nonlocal pipeline_epoch_start_proportionality_improvements
        nonlocal pipeline_epoch_seed, pipeline_epoch_open
        nonlocal pipeline_epoch_kind
        nonlocal consecutive_exhausted_pipeline_epochs
        finished_epoch = finish_pipeline_epoch(trigger)
        consecutive_exhausted_pipeline_epochs, transition = (
            _pipeline_epoch_transition(
                consecutive_exhausted_pipeline_epochs,
                productive=bool(finished_epoch and finished_epoch['productive']),
                epoch_kind=pipeline_epoch_kind,
            )
        )
        debug['consecutive_exhausted_pipeline_epochs'] = (
            consecutive_exhausted_pipeline_epochs
        )
        structural_restart = False
        should_consider_structural_restart = (
            transition == 'stop' and pipeline_epoch_kind == 'deep'
        ) or (
            transition == 'deep_restart'
            and int(debug['deep_pipeline_epoch_restarts']) >= 1
        )
        if should_consider_structural_restart:
            structural_decision = _structural_deep_restart_decision(
                search_budget=search_budget,
                best_scoring=best_scoring,
                deep_restart_count=debug['deep_pipeline_epoch_restarts'],
                primary_improvements=debug.get('primary_improvements', 0),
                proportionality_improvements=debug.get(
                    'proportionality_improvements', 0,
                ),
                distribution_focus=distribution_focus,
                now=budget_clock(),
            )
            structural_decision.update({
                'after_epoch': pipeline_epoch_number,
                'after_restart_mode': pipeline_epoch_kind,
                'trigger': trigger,
            })
            debug['structural_deep_restart_decisions'].append(
                structural_decision,
            )
            if structural_decision['allowed']:
                transition = 'structural_deep_restart'
                structural_restart = True
            else:
                transition = 'stop'
        if transition == 'stop':
            # The permitted deep portfolios have exhausted their useful
            # evidence, or too little time/actionable penalty remains to
            # justify the one larger structural restart.
            debug['productivity_exhausted'] = True
            debug['restart_exhausted'] = True
            return False
        if (
            finished_epoch
            and not finished_epoch['productive']
            and not any(
                repair_name == 'weekend_support_cycles'
                for repair_name, _repair, _kwargs in repairs
            )
        ):
            # Escalate only after the ordinary neighborhoods complete a full
            # zero-gain epoch. Three-person cycles are more expensive, but can
            # cross a pairwise legality barrier while preserving each person's
            # assignment count.
            repairs.append((
                'weekend_support_cycles',
                _repair_weekend_support_cycles,
                {'candidate_limit': 250},
            ))
            debug['coupled_weekend_repair_activations'] += 1
        deep_restart = transition in (
            'deep_restart', 'structural_deep_restart',
        )
        pipeline_epoch_seed = rng.getrandbits(63)
        rng = random.Random(pipeline_epoch_seed)
        pipeline_epoch_number += 1
        pipeline_epoch_started_at = budget_clock()
        pipeline_epoch_start_score = best_scoring['score']
        pipeline_epoch_start_improvements = int(debug.get('improvements', 0))
        pipeline_epoch_start_primary_improvements = int(
            debug.get('primary_improvements', 0)
        )
        pipeline_epoch_start_proportionality_improvements = int(
            debug.get('proportionality_improvements', 0)
        )
        pipeline_epoch_kind = (
            'structural_deep'
            if structural_restart
            else ('deep' if deep_restart else 'soft')
        )
        pipeline_epoch_open = True
        exploration_state = _copy_state(best_state)
        active_repairs = list(repairs)
        # Reopen each strategy once for the new basin while preserving its
        # lifetime productivity evidence. That evidence prevents a fresh seed
        # from repeatedly spending most of its budget on proven low-yield
        # repairs, but the cleared cooldown still lets a strategy discover
        # newly available moves.
        if deep_restart:
            if structural_restart:
                _reset_adaptive_repair_structural_state(
                    repair_stats, debug['cycles'],
                )
                debug['structural_deep_pipeline_epoch_restarts'] += 1
            else:
                _reset_adaptive_repair_epoch_state(
                    repair_stats, debug['cycles'],
                )
            debug['deep_pipeline_epoch_restarts'] += 1
            debug['deep_pipeline_epoch_details'].append({
                'epoch': pipeline_epoch_number,
                'seed': pipeline_epoch_seed,
                'trigger': (
                    'conditional_structural_restart'
                    if structural_restart
                    else 'two_consecutive_zero_gain_epochs'
                ),
                'restart_mode': pipeline_epoch_kind,
                'starting_score': float(best_scoring['score']),
            })
        else:
            for stats in repair_stats.values():
                stats['cooldown_until_cycle'] = debug['cycles']
        search_budget.restart_count = 0
        search_budget.consecutive_unproductive_restarts = 0
        search_budget.improved_since_restart = False
        search_budget.restart_exhausted = False
        search_budget.last_improvement = budget_clock()
        debug['pipeline_epoch_restarts'] += 1
        debug['seed_epochs'] += 1
        last_diversification_at = budget_clock()
        if structural_restart:
            # Enter a demonstrably different basin immediately. Merely
            # changing the seed and replaying the same repairs was the failure
            # mode that caused the original early stop.
            launch_diversification('structural_deep')
        return True

    while True:
        stop_reason = search_budget.reason()
        if stop_reason in (
            'overall_runtime_limit', 'user_stop', 'score_zero',
            'proven_score_floor',
        ):
            break
        if stop_reason == 'stall_limit':
            if not search_budget.restart_after_stall():
                if search_budget.restart_exhausted:
                    # A batch of unproductive seeds does not prove that the
                    # current best is globally exhausted. Roll into another
                    # independently seeded batch while preserving the absolute
                    # runtime cap. This is the in-run equivalent of the manual
                    # optimizer restarts that previously found later gains.
                    elapsed = budget_clock() - search_budget.started_at
                    remaining = search_budget.total_seconds - elapsed
                    if remaining > 1:
                        renewed = renew_pipeline_epoch('stalled_search_batch')
                        cycles_without_global_improvement = 0
                        if renewed:
                            continue
                        break
                    debug['restart_exhausted'] = True
                    debug['consecutive_unproductive_restarts'] = (
                        search_budget.consecutive_unproductive_restarts
                    )
                break
            launch_diversification('stall')
            cycles_without_global_improvement = 0
            continue
        if stop_reason is not None:
            break
        if debug['cycles'] and (
            cycles_without_global_improvement >= 2
            or budget_clock() - last_diversification_at
            >= proactive_restart_interval_seconds
        ):
            launch_diversification('proactive')
            cycles_without_global_improvement = 0
            if search_budget.reason() is not None:
                continue
        debug['cycles'] += 1
        cycle_number = debug['cycles']
        cycle_score_before = best_scoring['score']
        cycle_generation_before = (
            best_generation if distribution_focus else primary_best_generation
        )
        cycle_instances = list(instances)
        rng.shuffle(cycle_instances)
        scheduled_repairs = _adaptive_repair_order(
            active_repairs, repair_stats, cycle_number,
        )
        if distribution_focus:
            # Distribution focus is an explicit scheduler choice. Give its
            # repair the first opportunity in every cycle where it is
            # eligible, while keeping every official-penalty repair available
            # and retaining all candidates through the same lexicographic
            # validity/penalty/proportionality comparison.
            scheduled_repairs.sort(
                key=lambda repair_row: (
                    repair_row[0] != 'proportional_distribution'
                ),
            )
        # If every repair is cooling down, diversify immediately rather than
        # spin through empty cycles until a cooldown expires.
        if not scheduled_repairs:
            launch_diversification('proactive')
            cycles_without_global_improvement = 0
            continue
        for repair_name, repair, options in scheduled_repairs:
            if search_budget.reason() is not None:
                break
            repair_started = monotonic()
            prior_stats = repair_stats.get(repair_name) or {}
            allocated_slice_seconds = _adaptive_repair_slice_seconds(prior_stats)
            slice_end = repair_started + allocated_slice_seconds
            score_before_repair = best_scoring['score']
            proportionality_before_repair = best_scoring.get(
                'proportionality_priority_score',
                best_scoring.get('proportionality_score', Decimal('0')),
            )
            priority_before_repair = _state_result_priority(
                instances, best_state, best_scoring,
            )
            repair_kwargs = {
                'instances': cycle_instances,
                'physicians': physicians,
                'state': exploration_state,
                'manual_pairs': manual_pairs,
                'targets': targets,
                'contract_by_physician': contract_by_physician,
                'requests_by_physician_date': requests_by_physician_date,
                'eligible_facilities_by_physician': eligible_facilities_by_physician,
                'minimum_rest_by_physician': minimum_rest_by_physician,
                'should_stop': lambda: (
                    search_budget.reason() is not None or monotonic() >= slice_end
                ),
                'candidate_limit': 600,
                'on_improvement': keep_progress,
            }
            # Strategy-specific options intentionally override controller
            # defaults. Building one mapping avoids duplicate keyword errors
            # when a bounded escalation selects a smaller candidate budget.
            repair_kwargs.update(options)
            exploration_state, _, repair_debug = repair(**repair_kwargs)
            debug['attempts'] += repair_debug['attempts']
            stats = repair_stats.setdefault(repair_name, {
                'calls': 0, 'attempts': 0, 'legal_candidates': 0,
                'scored_candidates': 0, 'accepts': 0, 'runtime_seconds': 0,
                'epoch_calls': 0,
            })
            stats['calls'] += 1
            stats['epoch_calls'] = int(stats.get('epoch_calls', 0)) + 1
            stats['allocated_slice_seconds'] = (
                float(stats.get('allocated_slice_seconds', 0) or 0)
                + allocated_slice_seconds
            )
            stats['last_allocated_slice_seconds'] = allocated_slice_seconds
            stats['attempts'] += repair_debug['attempts']
            stats['legal_candidates'] += repair_debug.get('legal_candidates', 0)
            stats['scored_candidates'] += repair_debug.get('scored_candidates', 0)
            stats['accepts'] += len(repair_debug['accepts'])
            repair_runtime = monotonic() - repair_started
            priority_after_repair = _state_result_priority(
                instances, best_state, best_scoring,
            )
            strategy_gain = max(
                score_before_repair - best_scoring['score'], Decimal('0'),
            )
            if strategy_gain <= 0 and priority_after_repair[:-1] < priority_before_repair[:-1]:
                strategy_gain = Decimal('1')
            elif (
                strategy_gain <= 0
                and distribution_focus
                and priority_after_repair[:-1] == priority_before_repair[:-1]
            ):
                strategy_gain = max(
                    proportionality_before_repair
                    - _proportionality_priority_value(best_scoring),
                    Decimal('0'),
                )
            _record_adaptive_repair_productivity(
                stats,
                score_gain=strategy_gain,
                runtime_seconds=repair_runtime,
                cycle=cycle_number,
                attempts=repair_debug['attempts'],
            )
            selected_generation = (
                best_generation if distribution_focus else primary_best_generation
            )
            if selected_generation > cycle_generation_before:
                continue_from_new_best(score_before_repair, repair_name)
                break
        selected_generation = (
            best_generation if distribution_focus else primary_best_generation
        )
        if selected_generation > cycle_generation_before:
            cycles_without_global_improvement = 0
        else:
            cycles_without_global_improvement += 1
    finish_pipeline_epoch(
        'productivity_exhausted'
        if debug.get('productivity_exhausted')
        else search_budget.reason() or 'search_complete'
    )
    return best_state, best_scoring, debug


def _night_fix_sources(instances_by_id, physicians, state, manual_pairs, contract_by_physician):
    instances = list(instances_by_id.values())
    report = _night_violation_report(
        instances,
        physicians,
        state,
        contract_by_physician,
    )
    violating_physician_ids = {
        violation['physician_id']
        for violation in report['night_violations']
    }
    night_counts = {
        item['physician_id']: item['night_shifts']
        for item in report['night_shifts_by_physician']
    }
    total_nights = report['total_night_shifts']
    average_nights = (
        Decimal(total_nights) / Decimal(len(physicians))
        if physicians
        else Decimal('0')
    )
    high_night_physician_ids = {
        physician_id
        for physician_id, count in night_counts.items()
        if Decimal(count) > average_nights + Decimal('1')
    }
    isolated_night_physician_ids = set()
    night_instances_by_physician = defaultdict(list)
    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None or not instance.shift_template.night_shift:
            continue
        for physician_id in physician_ids:
            night_instances_by_physician[physician_id].append(instance)
    for physician_id, night_instances in night_instances_by_physician.items():
        if any(len(block) == 1 for block in _night_blocks(night_instances)):
            isolated_night_physician_ids.add(physician_id)

    source_physician_ids = (
        violating_physician_ids
        .union(high_night_physician_ids)
        .union(isolated_night_physician_ids)
    )
    sources = []
    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None or not instance.shift_template.night_shift:
            continue
        for physician_id in physician_ids:
            if physician_id not in source_physician_ids:
                continue
            if (instance_id, physician_id) in manual_pairs:
                continue
            sources.append((night_counts.get(physician_id, 0), physician_id, instance_id))
    return [
        (physician_id, instance_id)
        for _night_count, physician_id, instance_id in sorted(sources, reverse=True)
    ], night_counts


def _violation_explanation(violation_type):
    explanations = {
        'SAME_SHIFT_STREAK': 'Physician is assigned to too many consecutive occurrences of the same shift template.',
        'SHIFT_GROUP_SAME_SHIFT_STREAK': 'Physician is assigned to shifts from the selected Shift Group on too many adjacent calendar days.',
        'MIN_CONSECUTIVE_DAYS': 'Physician is assigned a work streak shorter than the configured minimum.',
        'MAX_CONSECUTIVE_DAYS': 'Physician is assigned to more consecutive workdays than configured.',
        'CIRCADIAN_BACKWARD_ROTATION': 'The next assignment starts more than one hour earlier than the prior assignment\'s start-time phase.',
        'INSUFFICIENT_REST': 'Physician has less time off between assignments than configured.',
        'OVERLAPPING_ASSIGNMENTS': 'Physician is assigned to shifts whose times overlap.',
        'DUPLICATE_ASSIGNMENT': 'Physician is assigned more than once to the same shift.',
        'OVERSTAFFED_SHIFT': 'This assignment exceeds the shift\'s required staffing.',
        'INACTIVE_PHYSICIAN_ASSIGNMENT': 'Shift is assigned to an inactive physician.',
        'FACILITY_INELIGIBLE_ASSIGNMENT': 'Physician is assigned at an ineligible facility.',
        'FACILITY_RULE_UNDER_MINIMUM': 'Physician is below the configured Facility minimum for the period.',
        'FACILITY_RULE_OVER_MAXIMUM': 'Physician is above the configured Facility maximum for the period.',
        'NIGHT_UNDER_MINIMUM': 'Physician is below the configured minimum night-shift count for the period.',
        'NIGHT_OVER_MAXIMUM': 'Physician is above the configured maximum night-shift count for the period.',
        'MIN_CONSECUTIVE_NIGHTS': 'Physician is assigned to fewer consecutive night shifts than configured.',
        'MAX_CONSECUTIVE_NIGHTS': 'Physician is assigned to more consecutive night shifts than configured.',
        'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT': 'Physician returned to a non-night shift too soon after a night block.',
        'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK': 'Physician started another night block too soon after the prior night block.',
        'NIGHT_CONCENTRATION': 'Physician has a higher night-shift load than the v0 default distribution target.',
        'REQUEST_DAY_OFF_VIOLATION': 'Assigned shift conflicts with a Day Off request.',
        'REQUEST_SHIFT_OFF_VIOLATION': 'Assigned shift conflicts with a Shift Off request.',
        'REQUEST_DAY_ON_REWARD': 'Assigned shift satisfied a Day On request and reduced request score.',
        'REQUEST_SHIFT_ON_REWARD': 'Assigned shift satisfied a Shift On request and reduced request score.',
        'REQUEST_DAY_ON_UNMET': 'No assignment satisfied this Day On request.',
        'REQUEST_SHIFT_ON_UNMET': 'No assignment satisfied this Shift On request.',
    }
    return explanations.get(violation_type, 'Optimizer v0 scoring assigned this penalty.')


def _violation_score_component(violation_type):
    violation_type = violation_type or ''
    if violation_type == 'SAME_SHIFT_STREAK':
        return 'same_shift_score'
    if violation_type in {'MIN_CONSECUTIVE_DAYS', 'MAX_CONSECUTIVE_DAYS'}:
        return 'consecutive_days_score'
    if violation_type == 'CIRCADIAN_BACKWARD_ROTATION':
        return 'circadian_score'
    if violation_type == 'INSUFFICIENT_REST':
        return 'rest_score'
    if violation_type == 'OVERLAPPING_ASSIGNMENTS':
        return 'overlap_score'
    if violation_type in {
        'DUPLICATE_ASSIGNMENT',
        'OVERSTAFFED_SHIFT',
        'INACTIVE_PHYSICIAN_ASSIGNMENT',
        'FACILITY_INELIGIBLE_ASSIGNMENT',
    }:
        return 'invalid_assignment_score'
    if violation_type.startswith('SHIFT_GROUP_'):
        return 'shift_rule_score'
    if violation_type.startswith('FACILITY_RULE_'):
        return 'shift_rule_score'
    if violation_type.startswith('REQUEST_'):
        return 'request_score'
    if 'WEEKEND' in violation_type or violation_type == 'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF':
        return 'weekend_score'
    return 'night_score'


def _consecutive_day_violation_rows(
    instances, physicians, state, contract_by_physician,
):
    """Describe the exact per-physician rows behind consecutive-days score."""
    instances_by_id = {instance.id: instance for instance in instances}
    current_by_physician = defaultdict(list)
    for instance_id, physician_ids in state.items():
        instance = instances_by_id.get(instance_id)
        if instance is None:
            continue
        for physician_id in physician_ids:
            current_by_physician[physician_id].append(instance)

    boundary_context = _published_boundary_context(instances)
    rows = []
    for physician in physicians:
        contract = contract_by_physician.get(physician.id)
        if contract is None:
            continue
        settings = (
            contract.workload_settings
            if isinstance(contract.workload_settings, dict)
            else {}
        )
        configured_minimum = _decimal_or_none(settings.get('min_days_in_row'))
        minimum_penalty = _decimal_or_none(
            settings.get('min_days_in_row_penalty_weight')
        )
        configured_maximum = _decimal_or_none(settings.get('max_days_in_row'))
        maximum_penalty = _decimal_or_none(
            settings.get('max_days_in_row_penalty_weight')
        )
        minimum = (
            int(configured_minimum)
            if configured_minimum is not None and configured_minimum >= 2
            and minimum_penalty is not None and minimum_penalty > 0
            else None
        )
        maximum = (
            max(int(configured_maximum), 1)
            if configured_maximum is not None and configured_maximum > 0
            and maximum_penalty is not None and maximum_penalty > 0
            else None
        )
        if minimum is None and maximum is None:
            continue
        current_instances = current_by_physician.get(physician.id, [])
        current_dates = {instance.date for instance in current_instances}
        prior_instances = list(boundary_context.get(physician.id, ()))
        prior_dates = {instance.date for instance in prior_instances}
        combined_dates = sorted(current_dates | prior_dates)
        if not combined_dates:
            continue

        streaks = []
        streak = []
        for assigned_date in combined_dates:
            if streak and assigned_date != streak[-1] + timedelta(days=1):
                streaks.append(streak)
                streak = []
            streak.append(assigned_date)
        if streak:
            streaks.append(streak)

        instances_by_date = defaultdict(list)
        for instance in [*prior_instances, *current_instances]:
            instances_by_date[instance.date].append(instance)

        for streak_dates in streaks:
            actual = len(streak_dates)
            streak_prior_dates = sorted(
                assigned_date
                for assigned_date in streak_dates
                if assigned_date in prior_dates
            )
            involved_instances = sorted(
                (
                    instance
                    for assigned_date in streak_dates
                    for instance in instances_by_date[assigned_date]
                ),
                key=lambda instance: (
                    instance.date, instance.start_datetime, instance.id,
                ),
            )
            if minimum is not None and actual < minimum:
                penalty = minimum_penalty
                rows.append({
                'physician_id': physician.id,
                'physician': _physician_display_name(physician),
                **_contract_rule_identity(contract),
                'violation_type': 'MIN_CONSECUTIVE_DAYS',
                'period_type': 'SCHEDULE_BLOCK',
                'period_start': instances[0].schedule_block.start_date.isoformat()
                if instances else None,
                'period_end': instances[0].schedule_block.end_date.isoformat()
                if instances else None,
                'dates_involved': [day.isoformat() for day in streak_dates],
                'assignment_details': [_assignment_debug_payload(item) for item in involved_instances],
                'shift_instance_ids': [item.id for item in involved_instances],
                'configured_limit': minimum,
                'actual_value': actual,
                'units': 'DAYS',
                'penalty_weight': float(minimum_penalty),
                'penalty': float(penalty),
                'explanation': (
                    f'Work streak contains {actual} consecutive day(s); '
                    f'the configured minimum is {minimum}.'
                ),
            })
            if maximum is None or actual <= maximum:
                continue
            prior_violation = bool(
                streak_prior_dates
                and _streak_excess_score(
                    streak_prior_dates, maximum, Decimal('1'),
                )
            )
            if prior_violation:
                continue
            penalty = maximum_penalty
            rows.append({
                'physician_id': physician.id,
                'physician': _physician_display_name(physician),
                **_contract_rule_identity(contract),
                'violation_type': 'MAX_CONSECUTIVE_DAYS',
                'period_type': 'SCHEDULE_BLOCK',
                'period_start': instances[0].schedule_block.start_date.isoformat()
                if instances else None,
                'period_end': instances[0].schedule_block.end_date.isoformat()
                if instances else None,
                'dates_involved': [
                    assigned_date.isoformat() for assigned_date in streak_dates
                ],
                'assignment_details': [
                    _assignment_debug_payload(instance)
                    for instance in involved_instances
                ],
                'shift_instance_ids': [
                    instance.id for instance in involved_instances
                ],
                'configured_limit': maximum,
                'actual_value': actual,
                'units': 'DAYS',
                'penalty_weight': float(maximum_penalty),
                'penalty': float(penalty),
                'explanation': (
                    f'Physician worked {actual} consecutive days, exceeding '
                    f'the configured maximum of {maximum}.'
                ),
            })
    return rows


def _report_violation_row(violation, violation_type=None):
    row_type = violation_type or violation.get('violation_type')
    penalty_amount = violation.get('penalty_amount', violation.get('penalty', 0))
    return {
        'violation_type': row_type,
        'score_component': _violation_score_component(row_type),
        'dates_involved': violation.get('dates_involved', []),
        'night_block_dates': violation.get('night_block_dates', []),
        'prior_night_block_dates': violation.get('prior_night_block_dates', []),
        'next_night_block_dates': violation.get('next_night_block_dates', []),
        'night_block_assignments': violation.get('night_block_assignments', []),
        'prior_night_block_assignments': violation.get('prior_night_block_assignments', []),
        'next_night_block_assignments': violation.get('next_night_block_assignments', []),
        'assignment_details': violation.get('assignment_details', []),
        'shift_instance_ids': violation.get('shift_instance_ids', []),
        'facility': violation.get('facility'),
        'shift_template': violation.get('shift_template'),
        'previous_assignment': violation.get('previous_assignment'),
        'next_assignment': violation.get('next_assignment'),
        'period_type': violation.get('period_type'),
        'period_start': violation.get('period_start'),
        'period_end': violation.get('period_end'),
        'contract_id': violation.get('contract_id'),
        'contract_name': violation.get('contract_name'),
        'shift_rule_label': violation.get('shift_rule_label'),
        'rule_area': violation.get('rule_area'),
        'facility_id': violation.get('facility_id'),
        'units': violation.get('units'),
        'request_id': violation.get('request_id'),
        'request_type': violation.get('request_type'),
        'request_scope': violation.get('request_scope'),
        'request_weight': violation.get('request_weight'),
        'configured_limit': violation.get('configured_limit'),
        'actual_value': violation.get('actual_value'),
        'severity_shortfall': violation.get('severity_shortfall'),
        'penalty_weight': violation.get('penalty_weight'),
        'penalty_amount': penalty_amount,
        'explanation': (
            violation.get('explanation')
            or _violation_explanation(row_type)
        ),
    }


def _report_sort_key(row):
    first_date = row['dates_involved'][0] if row['dates_involved'] else ''
    return (-float(row['penalty_amount'] or 0), row['violation_type'] or '', first_date)


def _validated_night_report_for_current_assignments(
    night_report, version, assignments, boundary_context=None,
):
    """Drop stale rows while accepting verified immutable boundary references."""
    boundary_context = boundary_context or {}
    assigned_pairs = {
        (assignment.shift_instance_id, assignment.physician_id)
        for assignment in assignments
    }
    instances_by_id = {
        assignment.shift_instance_id: assignment.shift_instance
        for assignment in assignments
    }
    boundary_pairs = {
        (instance.id, physician_id)
        for physician_id, prior_instances in boundary_context.items()
        for instance in prior_instances
    }
    boundary_instances_by_id = {
        instance.id: instance
        for prior_instances in boundary_context.values()
        for instance in prior_instances
    }
    all_instances_by_id = {**boundary_instances_by_id, **instances_by_id}
    filtered_violations = []
    validation_errors = []
    dropped_count = 0

    def add_error(violation, message):
        return {
            'violation_type': violation.get('violation_type'),
            'physician_id': violation.get('physician_id'),
            'shift_instance_ids': violation.get('shift_instance_ids', []),
            'message': message,
        }

    for violation in night_report['night_violations']:
        physician_id = violation['physician_id']
        valid = True
        for instance_id in violation.get('shift_instance_ids', []):
            instance = all_instances_by_id.get(instance_id)
            if instance is None:
                validation_errors.append(add_error(violation, f'Shift instance {instance_id} is not currently assigned.'))
                valid = False
                break
            is_current_pair = (instance_id, physician_id) in assigned_pairs
            is_boundary_pair = (instance_id, physician_id) in boundary_pairs
            if not (is_current_pair or is_boundary_pair):
                validation_errors.append(add_error(violation, f'Shift instance {instance_id} is not assigned to this physician.'))
                valid = False
                break
            if is_current_pair and instance.schedule_version_id != version.id:
                validation_errors.append(add_error(violation, f'Shift instance {instance_id} belongs to a different Schedule Version.'))
                valid = False
                break
            if is_current_pair and not (
                version.schedule_block.start_date
                <= instance.date
                <= version.schedule_block.end_date
            ):
                validation_errors.append(add_error(violation, f'Shift instance {instance_id} is outside the Schedule Block date range.'))
                valid = False
                break

        if not valid:
            dropped_count += 1
            continue

        night_block_ids = {
            item.get('shift_instance_id')
            for item in violation.get('night_block_assignments', [])
        }
        for instance_id in night_block_ids:
            instance = all_instances_by_id.get(instance_id)
            if instance is None or not instance.shift_template.night_shift:
                validation_errors.append(add_error(violation, f'Night block shift instance {instance_id} is not night-designated.'))
                valid = False
                break

        previous_assignment = violation.get('previous_assignment')
        if valid and previous_assignment:
            instance = all_instances_by_id.get(previous_assignment.get('shift_instance_id'))
            if instance is None or instance.shift_template.night_shift:
                validation_errors.append(add_error(violation, 'Previous assignment boundary is missing or night-designated.'))
                valid = False

        next_assignment = violation.get('next_assignment')
        if valid and next_assignment:
            instance = all_instances_by_id.get(next_assignment.get('shift_instance_id'))
            if instance is None or instance.shift_template.night_shift:
                validation_errors.append(add_error(violation, 'Next assignment boundary is missing or night-designated.'))
                valid = False

        if valid:
            filtered_violations.append(violation)
        else:
            dropped_count += 1

    filtered_report = {
        **night_report,
        'night_violations': filtered_violations,
        'night_violations_count': len(filtered_violations),
        'stale_violation_rows_dropped': dropped_count,
        'violation_assignment_validation_errors': validation_errors,
    }
    return filtered_report


def _rule_summary_rows(users, score_breakdown, contracts=()):
    """Aggregate the report's exact penalties into schedule-block rule totals."""
    rows = {}
    component_details = {
        'workload_score': ('Workload', 'Workload range'),
        'circadian_score': ('Workload', 'Circadian rhythm'),
        'same_shift_score': ('Workload', 'Maximum same shifts in a row'),
        'shift_rule_score': ('Shifts', 'Shift-group limits'),
        'night_score': ('Night', 'Night rules'),
        'weekend_score': ('Weekend', 'Weekend rules'),
        'request_score': ('Requests', 'Request rules'),
        'coverage_score': ('Schedule validity', 'Required staffing coverage'),
        'rest_score': ('Schedule validity', 'Minimum time off'),
        'overlap_score': ('Schedule validity', 'Overlapping assignments'),
        'consecutive_days_score': ('Workload', 'Days in a row'),
        'underutilization_score': ('Schedule validity', 'Zero-shift underutilization'),
        'invalid_assignment_score': ('Schedule validity', 'Invalid assignments'),
    }

    def limit_text(value, units=None):
        if value is None or value == '':
            return None
        try:
            rendered = format(Decimal(str(value)).normalize(), 'f')
        except (InvalidOperation, TypeError, ValueError):
            rendered = str(value)
        return f"{rendered} {str(units).lower()}" if units else rendered

    def add_row(
        key, component, area, rule_name, penalty,
        contract_name=None, scope=None, configured=None, violation_count=0,
    ):
        if key not in rows:
            rows[key] = {
                'score_component': component,
                'area': area,
                'contract_name': contract_name,
                'rule_name': rule_name,
                'scope': scope,
                'configured': configured,
                'violation_count': 0,
                'total_penalty': 0.0,
            }
        rows[key]['violation_count'] += violation_count
        rows[key]['total_penalty'] += float(penalty or 0)

    # Seed every configured Shifts- and Night-tab scoring rule, including
    # rules with a zero penalty in the viewed schedule block.
    for contract in contracts:
        workload_settings = (
            contract.workload_settings
            if isinstance(contract.workload_settings, dict) else {}
        )
        if (
            workload_settings.get('circadian_enabled')
            and _configured_positive_penalty(
                workload_settings, 'circadian_penalty_weight', Decimal('0'),
            ) > 0
        ):
            configured = '1-hour backward start-time allowance'
            add_row(
                (
                    'circadian_score', contract.name, 'Circadian rhythm',
                    'SHIFT_TRANSITION', configured,
                ),
                'circadian_score', 'Workload', 'Circadian rhythm', 0,
                contract_name=contract.name,
                scope='SHIFT_TRANSITION', configured=configured,
            )
        shift_settings = contract.shift_settings if isinstance(contract.shift_settings, dict) else {}
        for group_index, group in enumerate(shift_settings.get('rules') or []):
            if not isinstance(group, dict):
                continue
            group_label = group.get('label') or f'Shift rule group {group_index + 1}'
            for rule in group.get('period_rules') or []:
                if not isinstance(rule, dict):
                    continue
                period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
                units = 'SHIFTS' if rule.get('units') == 'SHIFTS' else 'HOURS'
                for side in ('min', 'max'):
                    configured = limit_text(rule.get(f'{side}_value'), units)
                    if configured is None:
                        continue
                    add_row(
                        ('shift_rule_score', contract.name, group_label, period_type, configured),
                        'shift_rule_score', 'Shifts', group_label, 0,
                        contract_name=contract.name, scope=period_type,
                        configured=configured,
                    )

        facility_settings = (
            contract.facility_settings
            if isinstance(getattr(contract, 'facility_settings', None), dict)
            else {}
        )
        facility_groups = facility_settings.get('rules') or []
        facilities_relation = getattr(contract, 'facilities', None)
        facility_names = (
            {facility.id: facility.name for facility in facilities_relation.all()}
            if facility_groups and facilities_relation is not None else {}
        )
        for group in facility_groups:
            if not isinstance(group, dict):
                continue
            try:
                facility_id = int(group.get('facility_id') or 0)
            except (TypeError, ValueError):
                continue
            facility_name = facility_names.get(facility_id)
            if not facility_name:
                continue
            for rule in group.get('period_rules') or []:
                if not isinstance(rule, dict):
                    continue
                period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
                units = 'SHIFTS' if rule.get('units') == 'SHIFTS' else 'HOURS'
                for side in ('min', 'max'):
                    configured = limit_text(rule.get(f'{side}_value'), units)
                    if configured is None:
                        continue
                    add_row(
                        ('shift_rule_score', contract.name, 'Facilities', facility_name, period_type, configured),
                        'shift_rule_score', 'Facilities', facility_name, 0,
                        contract_name=contract.name, scope=period_type,
                        configured=configured,
                    )

        night_settings = contract.night_settings if isinstance(contract.night_settings, dict) else {}
        for rule in night_settings.get('period_rules') or []:
            if not isinstance(rule, dict):
                continue
            period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
            for side, rule_name in (
                ('min', 'Night Under Minimum'),
                ('max', 'Night Over Maximum'),
            ):
                configured = limit_text(rule.get(f'{side}_shifts'))
                if configured is None:
                    continue
                add_row(
                    ('night_score', contract.name, rule_name, period_type, configured),
                    'night_score', 'Night', rule_name, 0,
                    contract_name=contract.name, scope=period_type,
                    configured=configured,
                )
        for setting_key, rule_name in (
            ('min_consecutive_night_shifts', 'Min Consecutive Nights'),
            ('max_consecutive_night_shifts', 'Max Consecutive Nights'),
            ('days_off_after_night_block', 'Insufficient Days Off After Night Before Non Night'),
            ('days_off_before_next_night_shift', 'Insufficient Days Off After Night Before Next Night Block'),
        ):
            configured = limit_text(night_settings.get(setting_key))
            if configured is None:
                continue
            add_row(
                ('night_score', contract.name, rule_name, None, configured),
                'night_score', 'Night', rule_name, 0,
                contract_name=contract.name, configured=configured,
            )

        weekend_settings = contract.weekend_settings if isinstance(contract.weekend_settings, dict) else {}
        for rule in weekend_settings.get('period_rules') or []:
            if not isinstance(rule, dict):
                continue
            period_type = rule.get('period_type') or 'SCHEDULE_BLOCK'
            for side, rule_name in (
                ('min', 'Weekend Under Minimum'),
                ('max', 'Weekend Over Maximum'),
            ):
                configured = limit_text(rule.get(f'{side}_volume'))
                if configured is None:
                    continue
                add_row(
                    ('weekend_score', contract.name, rule_name, period_type, configured),
                    'weekend_score', 'Weekend', rule_name, 0,
                    contract_name=contract.name, scope=period_type,
                    configured=configured,
                )
        for setting_key, rule_name, scope in (
            ('min_consecutive_weekends', 'Min Consecutive Weekends', 'WEEKEND_STREAK'),
            ('max_consecutive_weekends', 'Max Consecutive Weekends', 'WEEKEND_STREAK'),
            ('min_consecutive_weekend_shifts', 'Min Consecutive Weekend Shifts', 'WEEKEND_BLOCK'),
            ('max_consecutive_weekend_shifts', 'Max Consecutive Weekend Shifts', 'WEEKEND_BLOCK'),
        ):
            configured = limit_text(weekend_settings.get(setting_key))
            if configured is None:
                continue
            add_row(
                ('weekend_score', contract.name, rule_name, scope, configured),
                'weekend_score', 'Weekend', rule_name, 0,
                contract_name=contract.name, scope=scope, configured=configured,
            )
        if weekend_settings.get('block_friday_night_before_weekend_off'):
            configured = 'No Friday night before weekend off'
            add_row(
                ('weekend_score', contract.name, 'Friday Night Before Weekend Off', 'WEEKEND', configured),
                'weekend_score', 'Weekend', 'Friday Night Before Weekend Off', 0,
                contract_name=contract.name, scope='WEEKEND', configured=configured,
            )

    for user in users.values():
        workload = user.get('workload_score') or {}
        contract_name = workload.get('contract_name')
        for rule in workload.get('rule_rows') or []:
            minimum = rule.get('raw_min_value')
            maximum = rule.get('raw_max_value')
            units = (rule.get('units') or '').lower()
            configured = (
                f"{minimum if minimum is not None else 'No minimum'} – "
                f"{maximum if maximum is not None else 'No maximum'} {units}"
            )
            key = (
                'workload_score', contract_name, rule.get('period_type'),
                rule.get('units'), minimum, maximum,
            )
            penalty = rule.get('score_contribution', 0)
            add_row(
                key, 'workload_score', 'Workload', 'Workload range', penalty,
                contract_name=contract_name,
                scope=rule.get('period_type'), configured=configured,
                violation_count=1 if penalty else 0,
            )

        for violation in user.get('violations') or []:
            violation_type = violation.get('violation_type') or 'UNSPECIFIED_RULE'
            component = _violation_score_component(violation_type)
            area, _fallback_name = component_details[component]
            area = violation.get('rule_area') or area
            rule_name = violation.get('shift_rule_label') or violation_type.replace('_', ' ').title()
            if violation_type == 'CIRCADIAN_BACKWARD_ROTATION':
                rule_name = 'Circadian rhythm'
            violation_contract_name = violation.get('contract_name') or contract_name
            configured_limit = violation.get('configured_limit')
            units = violation.get('units')
            configured = limit_text(configured_limit, units)
            key = (
                component, violation_contract_name, rule_name,
                violation.get('period_type'), configured,
            )
            add_row(
                key, component, area, rule_name,
                violation.get('penalty_amount', 0),
                contract_name=violation_contract_name,
                scope=violation.get('period_type'), configured=configured,
                violation_count=1,
            )

    detailed_components = {
        'workload_score', 'same_shift_score', 'shift_rule_score',
        'night_score', 'weekend_score', 'request_score',
        'consecutive_days_score', 'circadian_score', 'rest_score', 'overlap_score',
        'invalid_assignment_score',
    }
    for component, (area, rule_name) in component_details.items():
        expected = float(score_breakdown.get(component, 0) or 0)
        represented = sum(
            row['total_penalty']
            for row in rows.values()
            if row['score_component'] == component
        )
        difference = expected - represented
        if component not in detailed_components:
            add_row(
                (component, 'system'), component, area, rule_name, expected,
                violation_count=1 if expected else 0,
            )
        elif abs(difference) > 0.0001:
            add_row(
                (component, 'reconciliation'), component, area,
                f'Other {rule_name.lower()}', difference,
                violation_count=1 if difference else 0,
            )
        elif not any(
            row['score_component'] == component for row in rows.values()
        ):
            add_row((component, 'zero'), component, area, rule_name, 0)

    return sorted(
        rows.values(),
        key=lambda row: (
            row['area'], -row['total_penalty'],
            row['contract_name'] or '', row['rule_name'],
        ),
    )


def _score_audit(scoring, night_report, request_rows):
    warnings = []
    breakdown = scoring['breakdown']
    component_total = sum(
        value
        for key, value in breakdown.items()
        if key != 'total_score'
    )
    if abs(component_total - breakdown['total_score']) > Decimal('0.0001'):
        warnings.append('Score/report mismatch detected: total_score does not equal score breakdown sum.')

    night_rows_total = sum(
        Decimal(str(violation.get('penalty', 0)))
        for violation in night_report['night_violations']
    )
    if abs(night_rows_total - breakdown['night_score']) > Decimal('0.0001'):
        warnings.append('Score/report mismatch detected: night_score does not equal listed night penalty rows.')

    request_rows_total = sum(
        Decimal(str(row.get('penalty', 0)))
        for row in request_rows
    )
    if abs(request_rows_total - breakdown['request_score']) > Decimal('0.0001'):
        warnings.append('Score/report mismatch detected: request_score does not equal listed request scoring rows.')

    workload_rows_total = sum(
        Decimal(str(row.get('score_contribution_exact', row.get('score_contribution', 0))))
        for row in scoring.get('workload_score_rows', [])
    )
    if abs(workload_rows_total - breakdown['workload_score']) > Decimal('0.0001'):
        warnings.append('Score/report mismatch detected: workload_score does not equal listed workload scoring rows.')

    return {
        'warnings': warnings,
        'component_total': float(component_total),
        'total_score': float(breakdown['total_score']),
        'night_rows_total': float(night_rows_total),
        'night_score': float(breakdown['night_score']),
        'request_rows_total': float(request_rows_total),
        'request_score': float(breakdown['request_score']),
        'workload_rows_total': float(workload_rows_total),
        'workload_score': float(breakdown['workload_score']),
    }


def build_violation_report(schedule_version, optimizer_run=None):
    version = (
        ScheduleVersion.objects
        .select_related('schedule_block', 'domain')
        .get(id=schedule_version.id)
    )
    instances = list(
        _version_shift_instances_queryset(version)
        .select_related('facility', 'shift_template')
        .order_by('date', 'facility__name', 'start_datetime', 'id')
    )
    if optimizer_run is None:
        optimizer_run = version.optimizer_runs.filter(is_active=True).order_by('-run_number').first()
    assignments = list(
        assignments_for_viewed_run(version, optimizer_run)
        .select_related('shift_instance__facility', 'shift_instance__shift_template', 'physician__user')
    )
    active_contract_assignments = list(
        ContractUserAssignment.objects.filter(
            domain=version.domain,
            contract__active=True,
            physician__active=True,
        )
        .select_related('physician__user', 'contract')
        .prefetch_related('contract__facilities')
        .order_by('physician__display_name', 'physician__user__last_name', 'physician__user__first_name', 'physician_id')
    )
    active_contract_assignments = apply_block_user_plans(
        active_contract_assignments, version.schedule_block,
    )
    physicians = [assignment.physician for assignment in active_contract_assignments]
    contract_by_physician = {
        assignment.physician_id: assignment.contract
        for assignment in active_contract_assignments
    }
    manual_assignment_only_physician_ids = {
        physician_id
        for physician_id, contract in contract_by_physician.items()
        if contract.manual_assignment_only
    }
    scoring_physicians = [
        physician for physician in physicians
        if physician.id not in manual_assignment_only_physician_ids
    ]
    scoring_contract_by_physician = {
        physician_id: contract
        for physician_id, contract in contract_by_physician.items()
        if physician_id not in manual_assignment_only_physician_ids
    }
    _attach_published_boundary_context(
        version,
        instances,
        scoring_contract_by_physician,
    )
    minimum_rest_by_physician = {
        assignment.physician_id: _minimum_rest_hours(assignment.contract)
        for assignment in active_contract_assignments
    }
    eligible_facilities_by_physician = _eligibility_map(active_contract_assignments)
    state, _manual_pairs = _state_from_assignments(assignments)

    total_required_hours = sum(
        _shift_hours(instance) * instance.required_staffing
        for instance in instances
    )
    total_required_slots = sum(instance.required_staffing for instance in instances)
    default_hours_target = (
        total_required_hours / Decimal(len(physicians))
        if physicians
        else Decimal('0')
    )
    default_shift_target = (
        Decimal(total_required_slots) / Decimal(len(physicians))
        if physicians
        else Decimal('0')
    )
    targets = {
        physician.id: _version_contract_target(
            version, physician.id, contract_by_physician[physician.id],
            default_hours_target,
            default_shift_target,
        )
        for physician in physicians
    }
    for physician_id in manual_assignment_only_physician_ids:
        targets[physician_id] = {
            'units': 'HOURS', 'target': Decimal('0'), 'minimum': Decimal('0'),
            'maximum': Decimal('0'), 'rules': [],
        }
    requests_by_physician_date = defaultdict(list)
    block_user_plans = version.schedule_block.user_planning_settings or {}
    for schedule_request in (
        ScheduleRequest.objects.filter(
            schedule_block=version.schedule_block,
            date__gte=version.schedule_block.start_date,
            date__lte=version.schedule_block.end_date,
        )
        .prefetch_related('shift_templates')
    ):
        if schedule_request.date.isoformat() in set(
            block_user_plans.get(str(schedule_request.physician_id), {}).get(
                'unavailable_dates',
            ) or ()
        ):
            continue
        requests_by_physician_date[
            (schedule_request.physician_id, schedule_request.date)
        ].append(schedule_request)

    fixed_request_diagnostic = _fixed_shift_on_request_workload_floor(
        instances,
        physicians,
        targets,
        requests_by_physician_date,
        eligible_facilities_by_physician,
        state=state,
        manual_assignment_only_physician_ids=manual_assignment_only_physician_ids,
    )

    scoring = _score_schedule(
        instances,
        physicians,
        state,
        targets,
        contract_by_physician,
        requests_by_physician_date,
        eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    night_report = _night_violation_report(
        instances,
        scoring_physicians,
        state,
        scoring_contract_by_physician,
    )
    night_report = _validated_night_report_for_current_assignments(
        night_report,
        version,
        assignments,
        boundary_context=_published_boundary_context(instances),
    )
    request_rows = _request_scoring_rows(
        instances,
        scoring_physicians,
        state,
        scoring_contract_by_physician,
        requests_by_physician_date,
    )
    request_priority_summary = _request_priority_summary(
        instances,
        state,
        requests_by_physician_date,
    )
    score_audit = _score_audit(scoring, night_report, request_rows)

    users = {
        physician.id: {
            'user_id': physician.id,
            'display_name': _physician_display_name(physician),
            'contract_name': contract_by_physician[physician.id].name,
            'total_score': 0,
            'shifts': scoring['physician_shifts'][physician.id],
            'hours': float(scoring['physician_hours'][physician.id]),
            'night_shifts': scoring['physician_night_shifts'][physician.id],
            'violations': [],
            'workload_score': None,
        }
        for physician in physicians
    }
    assigned_instances_by_physician = defaultdict(list)
    physician_by_assignment_id = {}
    for assignment in assignments:
        physician_by_assignment_id[assignment.physician_id] = assignment.physician
    for instance in instances:
        for physician_id in state.get(instance.id, ()):
            assigned_instances_by_physician[physician_id].append(instance)
    for physician_id, physician_instances in assigned_instances_by_physician.items():
        if physician_id in users:
            continue
        physician = physician_by_assignment_id.get(physician_id)
        users[physician_id] = {
            'user_id': physician_id,
            'display_name': (
                _physician_display_name(physician)
                if physician is not None
                else f'Physician {physician_id}'
            ),
            'contract_name': None,
            'total_score': 0,
            'shifts': len(physician_instances),
            'hours': float(sum(
                (_shift_hours(instance) for instance in physician_instances),
                Decimal('0'),
            )),
            'night_shifts': sum(
                1
                for instance in physician_instances
                if instance.shift_template.night_shift
            ),
            'violations': [],
            'workload_score': None,
        }

    for row in scoring['workload_score_rows']:
        physician_id = row['physician_id']
        if physician_id not in users:
            continue
        floor_rows = [
            floor_row
            for floor_row in fixed_request_diagnostic['floor_rows']
            if floor_row['physician_id'] == physician_id
        ]
        users[physician_id]['workload_score'] = {
            **row,
            'fixed_request_floor_rows': floor_rows,
            'fixed_request_assessment_rows': [
                assessment
                for assessment in fixed_request_diagnostic['assessment_rows']
                if assessment['physician_id'] == physician_id
            ],
            'unavoidable_due_to_fixed_requests': bool(floor_rows),
        }
        users[physician_id]['total_score'] += row['score_contribution']

    for violation in scoring['same_shift_violations']:
        physician_id = violation['physician_id']
        if physician_id not in users:
            continue
        row = _report_violation_row(violation, violation_type='SAME_SHIFT_STREAK')
        users[physician_id]['violations'].append(row)
        users[physician_id]['total_score'] += row['penalty_amount'] or 0

    for violation in night_report['night_violations']:
        physician_id = violation['physician_id']
        if physician_id not in users:
            continue
        row = _report_violation_row(violation)
        users[physician_id]['violations'].append(row)
        users[physician_id]['total_score'] += row['penalty_amount'] or 0

    for violation in request_rows:
        physician_id = violation['physician_id']
        if physician_id not in users:
            continue
        row = _report_violation_row(violation)
        users[physician_id]['violations'].append(row)
        users[physician_id]['total_score'] += row['penalty_amount'] or 0

    weekend_report = _weekend_volume_report(
        instances, scoring_physicians, state, scoring_contract_by_physician, details=True,
    )
    for violation in weekend_report['violations']:
        row = _report_violation_row(violation)
        users[violation['physician_id']]['violations'].append(row)
        users[violation['physician_id']]['total_score'] += row['penalty_amount'] or 0
    weekend_rows_total = sum((Decimal(str(row['penalty'])) for row in weekend_report['violations']), Decimal('0'))
    score_audit['weekend_rows_total'] = float(weekend_rows_total)
    score_audit['weekend_score'] = float(scoring['breakdown']['weekend_score'])
    if abs(weekend_rows_total - scoring['breakdown']['weekend_score']) > Decimal('0.0001'):
        score_audit['warnings'].append('Score/report mismatch detected: weekend_score does not equal listed weekend penalty rows.')

    shift_rule_report = _shift_period_report(
        instances, scoring_physicians, state, scoring_contract_by_physician, details=True,
    )
    for violation in shift_rule_report['violations']:
        row = _report_violation_row(violation)
        users[violation['physician_id']]['violations'].append(row)
        users[violation['physician_id']]['total_score'] += row['penalty_amount'] or 0
    shift_rule_rows_total = sum(
        (Decimal(str(row['penalty'])) for row in shift_rule_report['violations']),
        Decimal('0'),
    )
    score_audit['shift_rule_rows_total'] = float(shift_rule_rows_total)
    score_audit['shift_rule_score'] = float(scoring['breakdown']['shift_rule_score'])
    if abs(shift_rule_rows_total - scoring['breakdown']['shift_rule_score']) > Decimal('0.0001'):
        score_audit['warnings'].append(
            'Score/report mismatch detected: shift_rule_score does not equal listed shift-rule penalty rows.'
        )

    consecutive_day_rows = _consecutive_day_violation_rows(
        instances,
        scoring_physicians,
        state,
        scoring_contract_by_physician,
    )
    for violation in consecutive_day_rows:
        row = _report_violation_row(violation)
        users[violation['physician_id']]['violations'].append(row)
        users[violation['physician_id']]['total_score'] += row['penalty_amount'] or 0
    consecutive_day_rows_total = sum(
        (Decimal(str(row['penalty'])) for row in consecutive_day_rows),
        Decimal('0'),
    )
    score_audit['consecutive_days_rows_total'] = float(
        consecutive_day_rows_total
    )
    score_audit['consecutive_days_score'] = float(
        scoring['breakdown']['consecutive_days_score']
    )
    if (
        abs(
            consecutive_day_rows_total
            - scoring['breakdown']['consecutive_days_score']
        )
        > Decimal('0.0001')
    ):
        score_audit['warnings'].append(
            'Score/report mismatch detected: consecutive_days_score does not '
            'equal listed consecutive-day penalty rows.'
        )

    circadian_report = _circadian_violation_report(
        instances,
        scoring_physicians,
        state,
        scoring_contract_by_physician,
        details=True,
    )
    for violation in circadian_report['violations']:
        physician_id = violation['physician_id']
        if physician_id not in users:
            continue
        row = _report_violation_row(violation)
        users[physician_id]['violations'].append(row)
        users[physician_id]['total_score'] += row['penalty_amount'] or 0
    score_audit['circadian_rows_total'] = float(circadian_report['score'])
    score_audit['circadian_score'] = float(
        scoring['breakdown']['circadian_score']
    )
    if (
        abs(circadian_report['score'] - scoring['breakdown']['circadian_score'])
        > Decimal('0.0001')
    ):
        score_audit['warnings'].append(
            'Score/report mismatch detected: circadian_score does not equal '
            'listed circadian penalty rows.'
        )

    validation_report = _validate_schedule(
        instances,
        physicians,
        state,
        eligible_facilities_by_physician,
        minimum_rest_by_physician,
        manual_assignment_only_physician_ids,
        details=True,
    )
    for violation in validation_report['violations']:
        physician_id = violation['physician_id']
        if physician_id not in users:
            continue
        row = _report_violation_row(violation)
        users[physician_id]['violations'].append(row)
        users[physician_id]['total_score'] += row['penalty_amount'] or 0

    validation_row_totals = defaultdict(lambda: Decimal('0'))
    for violation in validation_report['violations']:
        component = _violation_score_component(
            violation.get('violation_type')
        )
        validation_row_totals[component] += Decimal(str(
            violation.get('penalty', 0)
        ))
    for component in (
        'rest_score', 'overlap_score', 'invalid_assignment_score',
    ):
        rows_total = validation_row_totals[component]
        score_audit[f'{component.removesuffix("_score")}_rows_total'] = float(
            rows_total
        )
        score_audit[component] = float(scoring['breakdown'][component])
        if abs(rows_total - scoring['breakdown'][component]) > Decimal('0.0001'):
            score_audit['warnings'].append(
                f'Score/report mismatch detected: {component} does not equal '
                'listed physician penalty rows.'
            )

    for user in users.values():
        user['violations'] = sorted(user['violations'], key=_report_sort_key)

    rule_summary = _rule_summary_rows(
        users,
        scoring['breakdown'],
        contracts=sorted(
            {contract.id: contract for contract in scoring_contract_by_physician.values()}.values(),
            key=lambda contract: (contract.name.lower(), contract.id),
        ),
    )
    rule_summary_total = sum(
        (Decimal(str(row['total_penalty'])) for row in rule_summary),
        Decimal('0'),
    )
    score_audit['rule_summary_total'] = float(rule_summary_total)
    if abs(rule_summary_total - scoring['score']) > Decimal('0.0001'):
        score_audit['warnings'].append(
            'Score/report mismatch detected: rule summary does not equal total score.'
        )

    warnings = []
    if night_report['night_unresolved_reasons']:
        warnings.extend(night_report['night_unresolved_reasons'])
    if night_report['stale_violation_rows_dropped']:
        warnings.append('Dropped stale violation row.')
    warnings.extend(score_audit['warnings'])
    for row in fixed_request_diagnostic['floor_rows']:
        warnings.append(
            f"Unavoidable request-compliant workload penalty: {row['physician']} has "
            f"{row['fixed_request_required_value']:g} {row['units'].lower()} required by "
            f"Fixed Shift On requests for {row['period_start']} through {row['period_end']}, "
            f"above the configured maximum of {row['effective_max_value']:g}."
        )
    for row in fixed_request_diagnostic['assessment_rows']:
        if not row['potentially_avoidable_penalty']:
            continue
        warnings.append(
            f"Request check: Fixed Shift On requests require {row['fixed_request_required_value']:g} "
            f"{row['units'].lower()} for {row['physician']} during {row['period_start']} through "
            f"{row['period_end']}, within the configured maximum of {row['effective_max_value']:g}; "
            f"the viewed schedule assigns {row['actual_assigned_value']:g}. The resulting "
            f"{row['potentially_avoidable_penalty']:g}-point workload penalty is not forced by those requests."
        )
    if fixed_request_diagnostic['unresolved_request_count']:
        warnings.append(
            f"{fixed_request_diagnostic['unresolved_request_count']} Fixed Shift On request(s) "
            'could not be resolved to one schedule shift instance; they were excluded from the proven score floor.'
        )
    for violation in night_report['night_violations']:
        if violation['violation_type'] == 'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT':
            warnings.append(
                f"Configured {violation['configured_limit']} days off after night block before non-night work creates violations in this "
                f"{(version.schedule_block.end_date - version.schedule_block.start_date).days + 1}-day schedule block "
                f"with {night_report['total_night_shifts']} night shifts."
            )
            break

    return {
        'schedule_version': {
            'id': version.id,
            'schedule_block': version.schedule_block_id,
            'domain': version.domain_id,
            'domain_name': version.domain.name,
            'version_number': version.version_number,
            'name': version.name,
            'status': version.status,
        },
        'schedule_block': {
            'id': version.schedule_block_id,
            'name': version.schedule_block.generated_name,
            'start_date': version.schedule_block.start_date.isoformat(),
            'end_date': version.schedule_block.end_date.isoformat(),
        },
        'optimizer_run': (
            {
                'id': optimizer_run.id,
                'schedule_version': optimizer_run.schedule_version_id,
                'run_number': optimizer_run.run_number,
                'created_at': optimizer_run.created_at.isoformat(),
                'status': optimizer_run.status,
                'initial_score': float(optimizer_run.initial_score) if optimizer_run.initial_score is not None else None,
                'final_score': float(optimizer_run.final_score) if optimizer_run.final_score is not None else None,
                'is_active': optimizer_run.is_active,
                'score_is_stale': optimizer_run.score_is_stale,
            }
            if optimizer_run is not None
            else None
        ),
        'total_score': float(scoring['score']),
        'score_breakdown': {
            key: float(value)
            for key, value in scoring['breakdown'].items()
        },
        'request_priority_summary': request_priority_summary,
        'request_violations_summary': {
            'violations': len(request_rows),
            'rewards': 0,
        },
        'same_shift_violations_count': len(
            scoring['same_shift_violations']
        ),
        'night_violations_count': night_report['night_violations_count'],
        'proportionality': {
            'total': float(scoring['proportionality_score']),
            **{
                key: float(value)
                for key, value in scoring['proportionality_breakdown'].items()
            },
            'is_penalty': False,
            'unit': 'PERCENT',
        },
        'rule_summary': rule_summary,
        'workload_contract_adjustments': _workload_contract_adjustment_rows(
            scoring['workload_score_rows'],
        ),
        'warnings': list(dict.fromkeys(warnings)),
        'fixed_request_feasibility': fixed_request_diagnostic,
        'score_audit': score_audit,
        'debug': {
            'violations_recomputed_from_final_assignments': True,
            'stale_violation_rows_dropped': night_report['stale_violation_rows_dropped'],
            'violation_assignment_validation_errors': night_report['violation_assignment_validation_errors'],
            'contracts_used_by_physician': night_report['contracts_used_by_physician'],
            'night_rules_by_contract': night_report['night_rules_by_contract'],
            'physicians_without_contract': night_report['physicians_without_contract'],
            'night_block_candidates_by_physician': night_report['night_block_candidates_by_physician'],
            'night_blocks_assigned': _night_block_debug(
                instances,
                physicians,
                state,
                contract_by_physician,
            )['night_blocks_assigned'],
            'night_minimum_violations_by_contract': night_report['night_minimum_violations_by_contract'],
            'night_maximum_violations_by_contract': night_report['night_maximum_violations_by_contract'],
            'min_consecutive_night_violations': night_report['min_consecutive_night_violations'],
            'max_consecutive_night_violations': night_report['max_consecutive_night_violations'],
            'post_night_to_non_night_recovery_violations': night_report['post_night_to_non_night_recovery_violations'],
            'post_night_to_next_night_block_recovery_violations': night_report['post_night_to_next_night_block_recovery_violations'],
            'night_minimum_rules_applied': night_report['night_minimum_rules_applied'],
            'night_minimum_rules_suppressed_as_duplicates': night_report['night_minimum_rules_suppressed_as_duplicates'],
            'night_minimum_violations_count': sum(
                1
                for violation in night_report['night_violations']
                if violation['violation_type'] == 'NIGHT_UNDER_MINIMUM'
            ),
            'workload_score_total': float(scoring['breakdown']['workload_score']),
            'workload_score_rows': scoring['workload_score_rows'],
            'fixed_request_feasibility': fixed_request_diagnostic,
            'night_block_assignment_ids_by_physician': {
                str(item['physician_id']): [
                    block['shift_instance_ids']
                    for block in item['blocks']
                ]
                for item in _night_block_debug(
                    instances,
                    physicians,
                    state,
                    contract_by_physician,
                )['night_blocks_by_physician']
            },
        },
        'users': sorted(
            users.values(),
            key=lambda user: user['display_name'].lower(),
        ),
    }


def _has_hard_invalids(scoring):
    validation = scoring['validation']
    return any(
        validation.get(key, 0)
        for key in (
            'final_overlap_violations',
            'final_duplicate_violations',
            'final_overstaffed_violations',
            'final_inactive_physician_violations',
            'final_facility_ineligible_violations',
        )
    )


def _should_preserve_timeout_result(
    *, timed_out, initial_score, final_score, final_scoring, unfilled_shift_count,
    coverage_improved_to_complete=False,
):
    """Keep an anytime result only when it is complete, valid, and better."""
    return bool(
        timed_out
        and unfilled_shift_count == 0
        and not _has_hard_invalids(final_scoring)
        and (final_score < initial_score or coverage_improved_to_complete)
    )


def _result_priority(scoring, unfilled_shift_count):
    """Rank validity, official score, Spread fairness, then proportionality."""
    complete_valid = unfilled_shift_count == 0 and not _has_hard_invalids(scoring)
    return (
        0 if complete_valid else 1,
        scoring.get('fixed_request_on_unmet', 0),
        scoring['score'],
        _spread_priority_value(scoring),
        _proportionality_priority_value(scoring),
    )


def _optimization_priority(scoring):
    """Lexicographic objective for complete candidate schedules."""
    return (
        scoring.get('fixed_request_on_unmet', 0),
        scoring['score'],
        _spread_priority_value(scoring),
        _proportionality_priority_value(scoring),
    )


def _state_result_priority(instances, state, scoring):
    """Rank a concrete state without allowing a cheaper incomplete state to win."""
    return _result_priority(scoring, _unfilled_slot_count(instances, state))


def _repair_direct_coverage(
    *, instances, physicians, state, manual_pairs, targets, contract_by_physician,
    requests_by_physician_date, eligible_facilities_by_physician,
    minimum_rest_by_physician, should_stop, candidate_limit=600,
    on_improvement=None,
):
    """Greedily fill directly feasible open slots using the official score as a tie-breaker."""
    del manual_pairs  # Additions cannot alter or remove preserved assignments.
    instances_by_id = {instance.id: instance for instance in instances}
    scoring_args = (
        targets, contract_by_physician, requests_by_physician_date,
        eligible_facilities_by_physician, minimum_rest_by_physician,
    )
    scoring = _score_schedule(instances, physicians, state, *scoring_args)
    attempts = 0
    legal_candidates = 0
    scored_candidates = 0
    accepts = []

    while attempts < candidate_limit and not should_stop():
        accepted = False
        for instance in instances:
            if should_stop() or attempts >= candidate_limit:
                break
            if instance.is_locked_open or len(state[instance.id]) >= instance.required_staffing:
                continue

            candidates = []
            for physician in physicians:
                if should_stop() or attempts >= candidate_limit:
                    break
                if physician.id in state[instance.id]:
                    continue
                attempts += 1
                if not _can_assign_in_state(
                    state, instances_by_id, instance, physician.id,
                    eligible_facilities_by_physician, minimum_rest_by_physician,
                ):
                    continue
                legal_candidates += 1
                trial = _copy_state(state)
                _add_to_state(trial, instance.id, physician.id)
                verified = _score_schedule(
                    instances, physicians, trial, *scoring_args,
                )
                scored_candidates += 1
                if _has_hard_invalids(verified):
                    continue
                candidates.append((
                    _state_result_priority(instances, trial, verified),
                    physician.id,
                    trial,
                    verified,
                ))

            if not candidates:
                continue
            _priority, physician_id, state, scoring = min(
                candidates, key=lambda row: (row[0], row[1]),
            )
            accepts.append({
                'shift_instance_id': instance.id,
                'physician_id': physician_id,
                'unfilled_after': _unfilled_slot_count(instances, state),
                'score_after': float(scoring['score']),
            })
            if on_improvement is not None:
                on_improvement(state, scoring)
            accepted = True
            break

        if not accepted:
            break

    if should_stop():
        reason = 'time_budget'
    elif attempts >= candidate_limit:
        reason = 'candidate_budget'
    elif _unfilled_slot_count(instances, state) == 0:
        reason = 'coverage_complete'
    else:
        reason = 'no_directly_feasible_assignment'
    return state, scoring, {
        'attempts': attempts,
        'legal_candidates': legal_candidates,
        'scored_candidates': scored_candidates,
        'accepts': accepts,
        'stopped_reason': reason,
    }


def evaluate_plateau_pairwise_swap(
    *, instances, physicians, state, instances_by_id, manual_pairs,
    locked_open_instance_ids, targets, contract_by_physician,
    requests_by_physician_date, eligible_facilities_by_physician,
    minimum_rest_by_physician, current_score, left_instance_id,
    left_physician_id, right_instance_id, right_physician_id,
    allow_proportional_tiebreak=False, allow_spread_tiebreak=False,
    current_scoring=None, legality_only=False,
):
    """Evaluate one plateau swap with the official persisted score objective."""
    if left_instance_id == right_instance_id or left_physician_id == right_physician_id:
        return {'legal': False, 'reason': 'duplicate_or_noop_swap'}
    if left_instance_id in locked_open_instance_ids or right_instance_id in locked_open_instance_ids:
        return {'legal': False, 'reason': 'locked_open'}
    if (
        (left_instance_id, left_physician_id) in manual_pairs
        or (right_instance_id, right_physician_id) in manual_pairs
    ):
        return {'legal': False, 'reason': 'locked_assignment'}
    if (
        right_physician_id in state[left_instance_id]
        or left_physician_id in state[right_instance_id]
    ):
        return {'legal': False, 'reason': 'duplicate_assignment'}

    left_instance = instances_by_id[left_instance_id]
    right_instance = instances_by_id[right_instance_id]
    trial_state = _copy_state(state)
    _replace_in_state(
        trial_state, left_instance_id, left_physician_id, right_physician_id,
    )
    _replace_in_state(
        trial_state, right_instance_id, right_physician_id, left_physician_id,
    )
    for side, instance, physician_id, exclude_id in (
        ('left', left_instance, right_physician_id, left_instance_id),
        ('right', right_instance, left_physician_id, right_instance_id),
    ):
        if not _is_instance_eligible(instance, physician_id, eligible_facilities_by_physician):
            return {'legal': False, 'reason': 'not_facility_eligible', 'invalid_side': side}
        intervals = _intervals_for_physician(
            trial_state,
            instances_by_id,
            physician_id,
            exclude_instance_id=exclude_id,
            minimum_rest_hours=minimum_rest_by_physician[physician_id],
        )
        if _overlaps(instance, intervals):
            return {'legal': False, 'reason': 'overlap', 'invalid_side': side}
    if legality_only:
        return {
            'legal': True,
            'reason': None,
            'state': trial_state,
            'scoring': None,
        }
    incremental_delta = _selected_physician_score_delta(
        instances,
        physicians,
        state,
        trial_state,
        {left_physician_id, right_physician_id},
        targets,
        contract_by_physician,
        requests_by_physician_date,
        eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    if incremental_delta > 0 or (
        incremental_delta == 0 and not allow_proportional_tiebreak
    ):
        return {
            'legal': True,
            'improving': False,
            'score_delta': incremental_delta,
            'incremental_score_delta': incremental_delta,
            'incremental_rejection': True,
            'scoring': None,
            'state': trial_state,
        }
    trial_scoring = _score_schedule(
        instances, physicians, trial_state, targets, contract_by_physician,
        requests_by_physician_date, eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    delta = trial_scoring['score'] - current_score
    spread_priority_delta = None
    proportionality_delta = None
    secondary_improved = False
    if allow_proportional_tiebreak and delta == 0:
        if current_scoring is None:
            current_scoring = _score_schedule(
                instances, physicians, state, targets, contract_by_physician,
                requests_by_physician_date, eligible_facilities_by_physician,
                minimum_rest_by_physician,
            )
        current_proportionality = _proportionality_priority_value(
            current_scoring,
        )
        trial_proportionality = _proportionality_priority_value(trial_scoring)
        proportionality_delta = trial_proportionality - current_proportionality
        if allow_spread_tiebreak:
            current_spread = _spread_priority_value(current_scoring)
            trial_spread = _spread_priority_value(trial_scoring)
            spread_priority_delta = trial_spread - current_spread
            secondary_improved = (
                trial_spread, trial_proportionality,
            ) < (
                current_spread, current_proportionality,
            )
        else:
            secondary_improved = trial_proportionality < current_proportionality
    return {
        'legal': True,
        'improving': delta < 0 or secondary_improved,
        'score_delta': delta,
        'spread_priority_delta': spread_priority_delta,
        'proportionality_delta': proportionality_delta,
        'incremental_score_delta': incremental_delta,
        'incremental_rejection': False,
        'scoring': trial_scoring,
        'state': trial_state,
    }


def evaluate_plateau_reassignment(
    *, instances, physicians, state, instances_by_id, manual_pairs,
    locked_open_instance_ids, targets, contract_by_physician,
    requests_by_physician_date, eligible_facilities_by_physician,
    minimum_rest_by_physician, current_score, instance_id,
    old_physician_id, new_physician_id, current_scoring=None,
    allow_proportional_tiebreak=False, allow_spread_tiebreak=False,
    legality_only=False,
):
    """Evaluate one V1-style reassignment with authoritative safeguards."""
    if old_physician_id == new_physician_id:
        return {'legal': False, 'reason': 'noop_reassignment'}
    if instance_id in locked_open_instance_ids:
        return {'legal': False, 'reason': 'locked_open'}
    if (instance_id, old_physician_id) in manual_pairs:
        return {'legal': False, 'reason': 'locked_assignment'}
    if old_physician_id not in state.get(instance_id, ()):
        return {'legal': False, 'reason': 'missing_assignment'}
    if new_physician_id in state.get(instance_id, ()):
        return {'legal': False, 'reason': 'duplicate_assignment'}
    instance = instances_by_id[instance_id]
    if not _is_instance_eligible(
        instance, new_physician_id, eligible_facilities_by_physician,
    ):
        return {'legal': False, 'reason': 'not_facility_eligible'}

    trial_state = _copy_state(state)
    _replace_in_state(
        trial_state, instance_id, old_physician_id, new_physician_id,
    )
    intervals = _intervals_for_physician(
        trial_state,
        instances_by_id,
        new_physician_id,
        exclude_instance_id=instance_id,
        minimum_rest_hours=minimum_rest_by_physician[new_physician_id],
    )
    if _overlaps(instance, intervals):
        return {'legal': False, 'reason': 'overlap'}
    if legality_only:
        return {
            'legal': True,
            'reason': None,
            'state': trial_state,
            'scoring': None,
        }

    incremental_delta = _selected_physician_score_delta(
        instances,
        physicians,
        state,
        trial_state,
        {old_physician_id, new_physician_id},
        targets,
        contract_by_physician,
        requests_by_physician_date,
        eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    if incremental_delta > 0 or (
        incremental_delta == 0 and not allow_proportional_tiebreak
    ):
        return {
            'legal': True,
            'improving': False,
            'score_delta': incremental_delta,
            'incremental_score_delta': incremental_delta,
            'incremental_rejection': True,
            'scoring': None,
            'state': trial_state,
        }
    trial_scoring = _score_schedule(
        instances,
        physicians,
        trial_state,
        targets,
        contract_by_physician,
        requests_by_physician_date,
        eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    delta = trial_scoring['score'] - current_score
    spread_priority_delta = None
    proportionality_delta = None
    secondary_improved = False
    if allow_proportional_tiebreak and delta == 0:
        if current_scoring is None:
            current_scoring = _score_schedule(
                instances,
                physicians,
                state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
            )
        current_proportionality = _proportionality_priority_value(
            current_scoring,
        )
        trial_proportionality = _proportionality_priority_value(trial_scoring)
        proportionality_delta = trial_proportionality - current_proportionality
        if allow_spread_tiebreak:
            current_spread = _spread_priority_value(current_scoring)
            trial_spread = _spread_priority_value(trial_scoring)
            spread_priority_delta = trial_spread - current_spread
            secondary_improved = (
                trial_spread, trial_proportionality,
            ) < (
                current_spread, current_proportionality,
            )
        else:
            secondary_improved = trial_proportionality < current_proportionality
    return {
        'legal': True,
        'improving': delta < 0 or secondary_improved,
        'score_delta': delta,
        'spread_priority_delta': spread_priority_delta,
        'proportionality_delta': proportionality_delta,
        'incremental_score_delta': incremental_delta,
        'incremental_rejection': False,
        'scoring': trial_scoring,
        'state': trial_state,
    }


def evaluate_plateau_three_way_rotation(
    *, instances, physicians, state, instances_by_id, manual_pairs,
    locked_open_instance_ids, targets, contract_by_physician,
    requests_by_physician_date, eligible_facilities_by_physician,
    minimum_rest_by_physician, current_score, assignment_pairs,
    new_physician_ids,
):
    """Evaluate a bounded three-person rotation with the official objective."""
    if len(assignment_pairs) != 3 or len(new_physician_ids) != 3:
        return {'legal': False, 'reason': 'rotation_requires_three_assignments'}
    instance_ids = [pair[0] for pair in assignment_pairs]
    old_physician_ids = [pair[1] for pair in assignment_pairs]
    if len(set(instance_ids)) != 3 or len(set(old_physician_ids)) != 3:
        return {'legal': False, 'reason': 'duplicate_rotation_member'}
    if len(set(new_physician_ids)) != 3 or set(new_physician_ids) != set(old_physician_ids):
        return {'legal': False, 'reason': 'rotation_must_preserve_physicians'}
    if any(
        instance_id in locked_open_instance_ids
        or (instance_id, physician_id) in manual_pairs
        or physician_id not in state.get(instance_id, ())
        for instance_id, physician_id in assignment_pairs
    ):
        return {'legal': False, 'reason': 'locked_or_missing_assignment'}
    if all(
        old_physician_id == new_physician_id
        for old_physician_id, new_physician_id in zip(
            old_physician_ids, new_physician_ids,
        )
    ):
        return {'legal': False, 'reason': 'noop_rotation'}
    for instance_id, old_physician_id, new_physician_id in zip(
        instance_ids, old_physician_ids, new_physician_ids,
    ):
        if (
            new_physician_id != old_physician_id
            and new_physician_id in state.get(instance_id, ())
        ):
            return {'legal': False, 'reason': 'duplicate_assignment'}

    trial_state = _copy_state(state)
    for instance_id, old_physician_id, new_physician_id in zip(
        instance_ids, old_physician_ids, new_physician_ids,
    ):
        _replace_in_state(
            trial_state, instance_id, old_physician_id, new_physician_id,
        )
    for instance_id, new_physician_id in zip(instance_ids, new_physician_ids):
        instance = instances_by_id[instance_id]
        if not _is_instance_eligible(
            instance, new_physician_id, eligible_facilities_by_physician,
        ):
            return {'legal': False, 'reason': 'not_facility_eligible'}
        intervals = _intervals_for_physician(
            trial_state, instances_by_id, new_physician_id,
            exclude_instance_id=instance_id,
            minimum_rest_hours=minimum_rest_by_physician[new_physician_id],
        )
        if _overlaps(instance, intervals):
            return {'legal': False, 'reason': 'overlap'}

    incremental_delta = _selected_physician_score_delta(
        instances, physicians, state, trial_state, set(old_physician_ids),
        targets, contract_by_physician, requests_by_physician_date,
        eligible_facilities_by_physician, minimum_rest_by_physician,
    )
    if incremental_delta >= 0:
        return {
            'legal': True,
            'improving': False,
            'score_delta': incremental_delta,
            'incremental_score_delta': incremental_delta,
            'incremental_rejection': True,
            'scoring': None,
            'state': trial_state,
        }
    trial_scoring = _score_schedule(
        instances, physicians, trial_state, targets, contract_by_physician,
        requests_by_physician_date, eligible_facilities_by_physician,
        minimum_rest_by_physician,
    )
    delta = trial_scoring['score'] - current_score
    return {
        'legal': True,
        'improving': delta < 0,
        'score_delta': delta,
        'incremental_score_delta': incremental_delta,
        'incremental_rejection': False,
        'scoring': trial_scoring,
        'state': trial_state,
    }


def recalculate_schedule_version_score(schedule_version, optimizer_run=None):
    """Refresh persisted scoring for the current assignments without optimizing."""
    report = build_violation_report(schedule_version, optimizer_run=optimizer_run)
    workload_summary = []
    for user in report['users']:
        workload = user.get('workload_score') or {}
        primary_rule = next(iter(workload.get('rule_rows') or []), None)
        workload_summary.append({
            'physician_id': user['user_id'],
            'physician_name': user['display_name'],
            'contract_name': workload.get('contract_name'),
            'contract_id': workload.get('contract_id'),
            'assigned_hours': user['hours'],
            'assigned_shifts': user['shifts'],
            'night_shifts': user['night_shifts'],
            'target_units': workload.get('target_units'),
            'target': workload.get('expected_target'),
            'raw_workload_rule': primary_rule,
            'effective_workload_range': _workload_range_from_rule(primary_rule),
            'deviation': workload.get('deviation'),
            'deviation_direction': workload.get('deviation_direction'),
            'score_contribution': workload.get('score_contribution', 0),
        })

    run = optimizer_run
    existing = dict((run.optimizer_summary if run else schedule_version.optimizer_summary) or {})
    debug = dict(existing.get('debug') or {})
    debug.update(report['debug'])
    debug['score_audit'] = report['score_audit']
    debug['score_recalculated_from_current_assignments'] = True
    breakdown = report['score_breakdown']
    scoring_revision = configured_scoring_revision()
    summary = {
        **existing,
        'total_score': report['total_score'],
        'final_score': report['total_score'],
        'score_breakdown': breakdown,
        'proportionality': report['proportionality'],
        'request_violations_summary': report[
            'request_violations_summary'
        ],
        'same_shift_violations_count': report[
            'same_shift_violations_count'
        ],
        'night_violations_count': report['night_violations_count'],
        'unfilled_shift_count': int(breakdown.get('coverage_score', 0) / COVERAGE_PENALTY),
        'workload_summary': workload_summary,
        'scoring_revision': scoring_revision,
        'debug': debug,
    }

    with transaction.atomic():
        version = ScheduleVersion.objects.select_for_update().get(id=schedule_version.id)
        locked_run = None
        if run is not None:
            locked_run = OptimizerRun.objects.select_for_update().get(id=run.id)
        if locked_run is None or locked_run.is_active:
            version.optimizer_summary = summary
            version.score_is_stale = False
            version.save(update_fields=['optimizer_summary', 'score_is_stale', 'updated_at'])
        if locked_run is not None:
            locked_run.final_score = report['total_score']
            locked_run.score_breakdown = breakdown
            locked_run.optimizer_summary = summary
            locked_run.optimizer_debug = debug
            locked_run.scoring_revision = scoring_revision
            locked_run.score_is_stale = False
            locked_run.save(update_fields=[
                'final_score', 'score_breakdown', 'optimizer_summary',
                'optimizer_debug', 'scoring_revision', 'score_is_stale',
            ])
    return summary, report


def optimize_schedule_version(
    schedule_version,
    created_by=None,
    optimizer_run=None,
    seed=None,
    start_mode=OptimizerRun.StartMode.FRESH_FILL,
    source_run=None,
    run_kind='OPTIMIZER',
    allow_preview_benchmark=False,
    adaptive_runtime=False,
    stop_requested=None,
    max_runtime_seconds=None,
    optimization_focus=OptimizerRun.OptimizationFocus.STANDARD,
    progress_callback=None,
    isolated_run=False,
    finalize_run=True,
    construction_only=False,
):
    _FULL_SCORE_EVALUATIONS.set(0)
    _SCORE_CACHE.set(OrderedDict())
    _SCORE_CACHE_HITS.set(0)
    _SCORE_CACHE_MISSES.set(0)
    _SCORE_CACHE_EVICTIONS.set(0)
    invocation_started_at = monotonic()
    runtime_limit_seconds = int(
        MAX_RUNTIME_SECONDS if max_runtime_seconds is None else max_runtime_seconds
    )
    if not 0 <= runtime_limit_seconds <= 4 * 60 * 60:
        raise ValueError('Maximum optimizer runtime cannot exceed 240 minutes.')
    if optimization_focus not in OptimizerRun.OptimizationFocus.values:
        raise ValueError('Invalid optimizer focus.')
    if construction_only and start_mode not in (
        OptimizerRun.StartMode.FRESH_FILL,
        OptimizerRun.StartMode.CURRENT_SCHEDULE,
    ):
        raise ValueError(
            'Construction-only mode requires a Fresh Fill or current-schedule start.'
        )
    if construction_only and finalize_run:
        raise ValueError(
            'Construction-only mode must leave the optimizer run open.'
        )
    if schedule_version.status != ScheduleVersion.Status.BUILD:
        raise ValueError('Optimizer can only run on a BUILD Schedule Version.')
    allowed_schedule_block_statuses = (ScheduleBlock.BuildStatus.BUILD,)
    if allow_preview_benchmark:
        if run_kind != 'BENCHMARK':
            raise ValueError('PREVIEW optimizer access is reserved for BENCHMARK runs.')
        allowed_schedule_block_statuses = (
            ScheduleBlock.BuildStatus.BUILD,
            ScheduleBlock.BuildStatus.PREVIEW,
        )
    if schedule_version.schedule_block.build_status not in allowed_schedule_block_statuses:
        allowed_labels = ' or '.join(allowed_schedule_block_statuses)
        raise ValueError(
            f'Optimizer can only run while the Schedule Block is in {allowed_labels}.'
        )

    with transaction.atomic():
        prepared_run = prepare_optimizer_run(
            schedule_version,
            created_by=created_by,
            optimizer_run=optimizer_run,
            seed=seed,
            start_mode=start_mode,
            source_run=source_run,
            run_kind=run_kind,
            isolated_run=isolated_run,
            runtime_limit_seconds=runtime_limit_seconds,
            max_runtime_seconds=max_runtime_seconds,
            optimization_focus=optimization_focus,
        )
        version = prepared_run.version
        source_run = prepared_run.source_run
        optimizer_run = prepared_run.optimizer_run
        source_locked_open_ids = prepared_run.source_locked_open_ids
        source_suppressed_ids = prepared_run.source_suppressed_ids
        runtime_limit_seconds = prepared_run.runtime_limit_seconds
        optimization_focus = prepared_run.optimization_focus
        seed = prepared_run.seed
        rng = random.Random(seed)

        def random_tie_sorted(items, key):
            decorated = [
                (key(item), rng.random(), index, item)
                for index, item in enumerate(items)
            ]
            decorated.sort(key=lambda row: (row[0], row[1], row[2]))
            return [item for _key, _tie, _index, item in decorated]

        def shuffle(items):
            values = list(items)
            rng.shuffle(values)
            return values

        prepared_assignments = prepare_assignment_snapshot(
            version,
            source_run=source_run,
            optimizer_run=optimizer_run,
            start_mode=start_mode,
            source_locked_open_ids=source_locked_open_ids,
            source_suppressed_ids=source_suppressed_ids,
            isolated_run=isolated_run,
            created_by=created_by,
        )
        assignment_rows_before = prepared_assignments.assignment_rows_before
        optimizer_assignments_deleted = (
            prepared_assignments.optimizer_assignments_deleted
        )
        instances = prepared_assignments.instances
        source_assignments = prepared_assignments.source_assignments
        source_assignment_normalization = (
            prepared_assignments.source_assignment_normalization
        )
        manual_assignment_only_physician_ids = (
            prepared_assignments.manual_assignment_only_physician_ids
        )
        manual_only_optimizer_source_rows_dropped = (
            prepared_assignments.manual_only_optimizer_source_rows_dropped
        )
        source_assignment_count_raw = (
            prepared_assignments.source_assignment_count_raw
        )
        source_assignment_count = prepared_assignments.source_assignment_count
        assignments = prepared_assignments.assignments
        manual_assignments_preserved = (
            prepared_assignments.manual_assignments_preserved
        )
        duplicate_shift_instances = (
            prepared_assignments.duplicate_shift_instances
        )
        state = prepared_assignments.state
        manual_pairs = prepared_assignments.manual_pairs
        runless_manual_overlay_pairs = (
            prepared_assignments.runless_manual_overlay_pairs
        )
        source_visible_assignment_pairs = (
            prepared_assignments.source_visible_assignment_pairs
        )
        loaded_start_assignment_pairs = (
            prepared_assignments.loaded_start_assignment_pairs
        )
        assignments_same_at_start = (
            prepared_assignments.assignments_same_at_start
        )
        source_pairs_missing_at_start = (
            prepared_assignments.source_pairs_missing_at_start
        )
        source_pairs_extra_at_start = (
            prepared_assignments.source_pairs_extra_at_start
        )
        instances_by_id = prepared_assignments.instances_by_id

        active_contract_assignments = list(
            ContractUserAssignment.objects.filter(
                domain=version.domain,
                contract__active=True,
                physician__active=True,
            )
            .select_related('physician__user', 'contract')
            .prefetch_related('contract__facilities')
            .order_by('physician__user__last_name', 'physician__user__first_name', 'physician_id')
        )
        active_contract_assignments = apply_block_user_plans(
            active_contract_assignments, version.schedule_block,
        )
        physicians = [assignment.physician for assignment in active_contract_assignments]
        physicians_by_id = {physician.id: physician for physician in physicians}
        contract_by_physician = {
            assignment.physician_id: assignment.contract
            for assignment in active_contract_assignments
        }
        scoring_physicians = [
            physician
            for physician in physicians
            if physician.id not in manual_assignment_only_physician_ids
        ]
        scoring_contract_by_physician = {
            physician_id: contract
            for physician_id, contract in contract_by_physician.items()
            if physician_id not in manual_assignment_only_physician_ids
        }
        published_boundary_context = _attach_published_boundary_context(
            version,
            instances,
            scoring_contract_by_physician,
        )
        minimum_rest_by_physician = {
            assignment.physician_id: _minimum_rest_hours(assignment.contract)
            for assignment in active_contract_assignments
        }
        eligible_facilities_by_physician = _eligibility_map(active_contract_assignments)
        for physician_id in manual_assignment_only_physician_ids:
            eligible_facilities_by_physician[physician_id] = set()

        prepared_requests = prepare_authoritative_requests(
            version,
            instances=instances,
            state=state,
            manual_pairs=manual_pairs,
            assignments=assignments,
            manual_assignment_only_physician_ids=(
                manual_assignment_only_physician_ids
            ),
            optimizer_run=optimizer_run,
            created_by=created_by,
        )
        requests_by_physician_date = (
            prepared_requests.requests_by_physician_date
        )
        manual_only_request_assignment_rows = (
            prepared_requests.manual_only_request_assignment_rows
        )
        manual_only_request_assignments_seeded = (
            prepared_requests.manual_only_request_assignments_seeded
        )
        manual_only_request_assignments_already_present = (
            prepared_requests.manual_only_request_assignments_already_present
        )
        manual_only_request_optimizer_owners_displaced = (
            prepared_requests.manual_only_request_optimizer_owners_displaced
        )
        manual_only_request_conflicts = (
            prepared_requests.manual_only_request_conflicts
        )

        total_required_hours = sum(
            _shift_hours(instance) * instance.required_staffing
            for instance in instances
        )
        total_required_slots = sum(
            instance.required_staffing
            for instance in instances
        )
        default_hours_target = (
            total_required_hours / Decimal(len(physicians))
            if physicians
            else Decimal('0')
        )
        default_shift_target = (
            Decimal(total_required_slots) / Decimal(len(physicians))
            if physicians
            else Decimal('0')
        )
        targets = {
            physician.id: _version_contract_target(
                version, physician.id, contract_by_physician[physician.id],
                default_hours_target,
                default_shift_target,
            )
            for physician in physicians
        }
        for physician_id in manual_assignment_only_physician_ids:
            targets[physician_id] = {
                'units': 'HOURS',
                'target': Decimal('0'),
                'minimum': Decimal('0'),
                'maximum': Decimal('0'),
                'rules': [],
            }
        workload_ranges_by_physician = {}
        workload_totals_by_physician = {}
        night_ranges_by_physician = {}
        night_totals_by_physician = {}
        for physician in physicians:
            range_rows = []
            values = defaultdict(lambda: Decimal('0'))
            for rule in targets[physician.id].get('rules') or []:
                for window_start, window_end in _period_windows(instances, rule['period_type']):
                    effective_rule = _effective_workload_rule(rule, window_start, window_end)
                    range_rows.append({
                        **effective_rule,
                        'window_start': window_start,
                        'window_end': window_end,
                    })
            for instance in instances:
                if physician.id not in state[instance.id]:
                    continue
                for row in range_rows:
                    if row['window_start'] <= instance.date <= row['window_end']:
                        key = (row['window_start'], row['window_end'], row['units'])
                        values[key] += Decimal('1') if row['units'] == 'SHIFTS' else _shift_hours(instance)
            workload_ranges_by_physician[physician.id] = range_rows
            workload_totals_by_physician[physician.id] = values

            night_range_rows = []
            night_values = defaultdict(lambda: Decimal('0'))
            for rule in _unique_night_period_rules(_night_settings(contract_by_physician[physician.id])):
                min_shifts = _decimal_or_none(rule.get('min_shifts'))
                max_shifts = _decimal_or_none(rule.get('max_shifts'))
                if min_shifts is None and max_shifts is None:
                    continue
                for window_start, window_end in _period_windows(instances, rule.get('period_type') or 'SCHEDULE_BLOCK'):
                    night_range_rows.append({
                        'window_start': window_start,
                        'window_end': window_end,
                        'min_shifts': min_shifts,
                        'max_shifts': max_shifts,
                        'min_penalty_weight': _configured_positive_penalty(
                            rule, 'min_penalty_weight', DEFAULT_NIGHT_BALANCE_PENALTY,
                        ),
                        'max_penalty_weight': _configured_positive_penalty(
                            rule, 'max_penalty_weight', DEFAULT_NIGHT_BALANCE_PENALTY,
                        ),
                    })
            for assigned_instance in instances:
                if (
                    physician.id not in state[assigned_instance.id]
                    or not assigned_instance.shift_template.night_shift
                ):
                    continue
                for row in night_range_rows:
                    if row['window_start'] <= assigned_instance.date <= row['window_end']:
                        night_values[(row['window_start'], row['window_end'])] += Decimal('1')
            night_ranges_by_physician[physician.id] = night_range_rows
            night_totals_by_physician[physician.id] = night_values

        fixed_request_diagnostic = _fixed_shift_on_request_workload_floor(
            instances,
            physicians,
            targets,
            requests_by_physician_date,
            eligible_facilities_by_physician,
            manual_assignment_only_physician_ids=manual_assignment_only_physician_ids,
        )
        proven_score_floor = Decimal(fixed_request_diagnostic['score_floor_exact'])

        source_state_scoring = _score_schedule(
            instances,
            physicians,
            state,
            targets,
            contract_by_physician,
            requests_by_physician_date,
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
            include_internal_night_heuristics=True,
        )
        source_state_score_before_pre_score_changes = source_state_scoring['score']
        source_state_reported_scoring = _score_schedule(
            instances,
            physicians,
            state,
            targets,
            contract_by_physician,
            requests_by_physician_date,
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
            include_internal_night_heuristics=False,
        )
        source_state_reported_score_before_pre_score_changes = (
            source_state_reported_scoring['score']
        )
        source_state_snapshot = _copy_state(state)
        source_state_restored_as_best = False
        assignment_pairs_before_pre_score_changes = set(loaded_start_assignment_pairs)

        assignments_made = 0
        rest_violations_blocked = 0
        night_block_assignment_attempts = 0
        night_block_assignment_successes = 0
        night_block_builder_candidates_created = 0
        night_block_builder_rejections_by_reason = defaultdict(int)
        night_block_builder_assigned_blocks = []
        night_block_builder_lengths_assigned = []
        night_block_builder_score_before = None
        night_block_builder_score_after = None
        physicians_below_night_min_before_night_build = []
        physicians_below_night_min_after_night_build = []
        night_recovery_conflicts_after_night_build = 0
        night_distribution_by_physician_after_build = []
        nonnight_assignments_blocked_by_recovery = 0
        nonnight_assignments_allowed_despite_recovery = 0
        open_slots_available = _unfilled_slot_count(instances, state)
        optimizer_search_started_at = monotonic()
        progress_ready = False
        construction_complete = False

        def effective_stop_requested():
            return bool(
                (construction_only and construction_complete)
                or (stop_requested is not None and stop_requested())
            )

        search_budget_kwargs = dict(
            # The advertised maximum applies to the entire optimizer
            # invocation, including setup. Starting the absolute budget only
            # after setup could consume the worker's finalization margin and
            # cause a valid best state to be rolled back by the safety alarm.
            started_at=invocation_started_at,
            score_floor=proven_score_floor,
            stop_requested=effective_stop_requested,
        )
        # Keep the constructor's default overridable by benchmark/test budget
        # hooks for direct calls. API-selected and queued-run limits are
        # explicit and therefore authoritative.
        if max_runtime_seconds is not None:
            search_budget_kwargs['total_seconds'] = runtime_limit_seconds
        search_budget = SearchBudget(**search_budget_kwargs)
        adaptive_best_state = _copy_state(source_state_snapshot)
        adaptive_best_scoring = source_state_reported_scoring
        progress_marker = None
        adaptive_debug = {'enabled': adaptive_runtime, 'cycles': 0, 'improvements': 0,
                          'attempts': 0, 'stall_seconds': search_budget.stall_seconds,
                          'overall_seconds': search_budget.total_seconds,
                          'proven_score_floor': float(proven_score_floor),
                          'optimization_focus': optimization_focus,
                          'primary_improvements': 0,
                          'proportionality_improvements': 0}
        # Once construction has produced a complete valid schedule, reserve
        # most of the remaining runtime for the adaptive portfolio and bounded
        # reconstruction neighborhoods.  Without this handoff, a large fresh
        # fill can consume the entire budget in single-move polishing.
        adaptive_handoff_seconds = min(
            600.0,
            max(30.0, float(search_budget.total_seconds) * 0.40),
        )
        adaptive_continuation_started = False
        adaptive_debug['primary_phase_budget_seconds'] = adaptive_handoff_seconds

        def observe_best(candidate_state, candidate_scoring):
            nonlocal adaptive_best_state, adaptive_best_scoring
            nonlocal construction_complete
            candidate_priority = _state_result_priority(
                instances, candidate_state, candidate_scoring,
            )
            hard_valid = (
                candidate_priority[0] == 0
                and all(
                    physician_id in candidate_state[instance_id]
                    for instance_id, physician_id in manual_pairs
                )
            )
            # Construction-only mode supplies V2 with its first complete,
            # hard-legal schedule. FIXED requests are intentionally very
            # high-priority preferences rather than hard constraints, so the
            # constructor must not delay that handoff while trying to satisfy
            # every FIXED request. The main optimizer continues from this
            # state with the full request scoring model intact.
            valid = (
                hard_valid
                and (
                    construction_only
                    or candidate_scoring.get('fixed_request_on_unmet', 0) == 0
                )
            )
            search_budget.observe(candidate_scoring['score'], valid=valid)
            if valid:
                construction_complete = True
            if (
                valid
                and progress_callback is not None
                and search_budget.best_score is not None
            ):
                progress_callback(search_budget.best_score)
            if (
                valid
                and candidate_priority
                < _state_result_priority(
                    instances, adaptive_best_state, adaptive_best_scoring,
                )
            ):
                adaptive_best_state = _copy_state(candidate_state)
                adaptive_best_scoring = candidate_scoring
                return True
            return False

        # A run must search only from the starting point selected by the
        # scheduler.  Historical runs remain available as explicit starting
        # choices, but they must not silently replace a fresh-fill or another
        # run's independent result.
        historical_elite_enabled = False
        if adaptive_runtime:
            observe_best(state, source_state_reported_scoring)
            adaptive_debug['elite_archive'] = {
                'enabled': False,
                'reason': 'Runs retain independent results; historical runs are explicit starting points.',
            }
        if adaptive_runtime and historical_elite_enabled:
            observe_best(state, source_state_reported_scoring)
            # Preserve a small, diverse elite archive across runs. A fresh
            # fill is still constructed and searched independently, but it
            # must not forget a substantially better basin that remains valid
            # under the current instances, contracts, requests, manual locks,
            # and fixed Request On assignments. Historical scores are never
            # trusted: every candidate is normalized and fully rescored now.
            elite_debug = {
                'candidates_considered': 0,
                'valid_candidates': 0,
                'selected_run_id': None,
                'selected_run_number': None,
                'selected_score': None,
                'rejections': defaultdict(int),
                'candidate_details': [],
            }
            prior_runs = OptimizerRun.objects.filter(
                schedule_version=version,
                status=OptimizerRun.Status.COMPLETED,
                run_kind='OPTIMIZER',
            ).exclude(id=optimizer_run.id)
            lowest_score_runs = list(prior_runs.order_by(
                'final_score', '-created_at', 'id',
            )[:12])
            recent_runs = list(prior_runs.order_by('-created_at', '-id')[:4])
            elite_runs = []
            seen_elite_run_ids = set()
            for prior_run in [*lowest_score_runs, *recent_runs]:
                if prior_run.id in seen_elite_run_ids:
                    continue
                seen_elite_run_ids.add(prior_run.id)
                elite_runs.append(prior_run)

            for prior_run in elite_runs:
                elite_debug['candidates_considered'] += 1
                detail = {
                    'run_id': prior_run.id,
                    'run_number': prior_run.run_number,
                    'stored_score': float(prior_run.final_score or 0),
                }
                if set(prior_run.locked_open_shift_instance_ids or ()) != set(
                    source_locked_open_ids
                ):
                    elite_debug['rejections']['locked_open_mismatch'] += 1
                    detail['rejected_reason'] = 'locked_open_mismatch'
                    elite_debug['candidate_details'].append(detail)
                    continue
                historical_rows = list(
                    assignments_for_viewed_run(version, prior_run)
                    .select_related('shift_instance', 'physician__user')
                )
                normalized_rows, normalization = canonical_assignment_snapshot(
                    historical_rows,
                    instances,
                    selected_run=prior_run,
                    preserve_physician_ids=manual_assignment_only_physician_ids,
                )
                normalized_rows = [
                    row for row in normalized_rows
                    if not (
                        row.physician_id in manual_assignment_only_physician_ids
                        and row.assignment_source
                        == ScheduleShiftAssignment.AssignmentSource.OPTIMIZER
                    )
                ]
                candidate_state, _candidate_manual_pairs = _state_from_assignments(
                    normalized_rows
                )
                if not all(
                    physician_id in candidate_state[instance_id]
                    for instance_id, physician_id in manual_pairs
                ):
                    elite_debug['rejections']['manual_assignment_mismatch'] += 1
                    detail['rejected_reason'] = 'manual_assignment_mismatch'
                    elite_debug['candidate_details'].append(detail)
                    continue
                candidate_scoring = _score_schedule(
                    instances,
                    physicians,
                    candidate_state,
                    targets,
                    contract_by_physician,
                    requests_by_physician_date,
                    eligible_facilities_by_physician,
                    minimum_rest_by_physician,
                    include_internal_night_heuristics=False,
                )
                candidate_priority = _state_result_priority(
                    instances, candidate_state, candidate_scoring,
                )
                detail.update({
                    'current_score': float(candidate_scoring['score']),
                    'unfilled_shift_count': _unfilled_slot_count(
                        instances, candidate_state,
                    ),
                    'fixed_request_on_unmet': int(
                        candidate_scoring.get('fixed_request_on_unmet', 0)
                    ),
                    'normalization': normalization,
                })
                if candidate_priority[0] != 0:
                    elite_debug['rejections']['incomplete_or_invalid'] += 1
                    detail['rejected_reason'] = 'incomplete_or_invalid'
                elif candidate_scoring.get('fixed_request_on_unmet', 0):
                    elite_debug['rejections']['fixed_request_on_unmet'] += 1
                    detail['rejected_reason'] = 'fixed_request_on_unmet'
                else:
                    elite_debug['valid_candidates'] += 1
                    selected = observe_best(candidate_state, candidate_scoring)
                    detail['selected'] = selected
                    if selected:
                        elite_debug['selected_run_id'] = prior_run.id
                        elite_debug['selected_run_number'] = prior_run.run_number
                        elite_debug['selected_score'] = float(
                            candidate_scoring['score']
                        )
                elite_debug['candidate_details'].append(detail)
            elite_debug['rejections'] = dict(elite_debug['rejections'])
            adaptive_debug['elite_archive'] = elite_debug
            search_budget.observe_coverage(0)
        timed_out = False
        phase_running_when_stopped = None
        candidates_considered_before_timeout = 0
        initial_fill_workload_guard_candidates_above_max = 0
        initial_fill_workload_guard_candidates_deprioritized = 0
        initial_fill_workload_guard_examples = []

        night_instances = [
            instance for instance in instances
            if instance.shift_template.night_shift
        ]
        non_night_instances = [
            instance for instance in instances
            if not instance.shift_template.night_shift
        ]

        def night_recovery_conflict_count(report):
            return sum(
                1
                for violation in report['night_violations']
                if violation['violation_type'] in (
                    'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT',
                    'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK',
                )
            )

        def night_distribution_rows(report):
            return [
                {
                    'physician_id': row['physician_id'],
                    'physician': row['physician'],
                    'night_shifts': row['night_shifts'],
                }
                for row in report['night_shifts_by_physician']
            ]

        def runtime_seconds_elapsed():
            return monotonic() - optimizer_search_started_at

        def runtime_exceeded():
            nonlocal progress_marker
            if adaptive_runtime:
                if (
                    progress_callback is not None
                    and search_budget.best_score is not None
                ):
                    progress_callback(search_budget.best_score)
                if not progress_ready:
                    # During construction, accepted assignments are progress
                    # even though no complete schedule can yet be scored.
                    search_budget.observe_coverage(assignments_made)
                    return search_budget.reason() is not None
                if progress_ready and final_score != progress_marker:
                    progress_marker = final_score
                    observe_best(state, _score_schedule(
                        instances, physicians, state, targets, contract_by_physician,
                        requests_by_physician_date, eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                    ))
                if search_budget.reason() is not None:
                    return True
                if (
                    progress_ready
                    and not adaptive_continuation_started
                    and runtime_seconds_elapsed() >= adaptive_handoff_seconds
                ):
                    adaptive_debug['primary_phase_handoff'] = True
                    return True
                return False
            return runtime_seconds_elapsed() >= runtime_limit_seconds

        def mark_timeout(phase):
            nonlocal timed_out
            nonlocal stopped_reason
            nonlocal phase_running_when_stopped
            timed_out = True
            stopped_reason = 'runtime_limit'
            if phase_running_when_stopped is None:
                phase_running_when_stopped = phase
            return True

        def night_rule_window_deficit(status_rows):
            return sum(
                max(row['minimum'] - row['actual'], 0)
                for row in status_rows
            )

        def block_candidate_lengths(physician_id, available_instances):
            contract = contract_by_physician.get(physician_id)
            settings = _night_settings(contract) if contract is not None else {}
            min_consecutive = _configured_positive_int(
                settings,
                'min_consecutive_night_shifts',
            ) or 1
            max_consecutive = (
                _configured_positive_int(
                    settings,
                    'max_consecutive_night_shifts',
                )
                or len(available_instances)
            )
            max_feasible = min(max_consecutive, len(available_instances))
            preferred = [
                length
                for length in range(max_feasible, 0, -1)
                if min_consecutive <= length <= max_consecutive
            ]
            fallback = [
                length
                for length in range(max_feasible, 0, -1)
                if length < min_consecutive
            ]
            return preferred + fallback

        def consecutive_night_windows(ordered_night_instances):
            windows = []
            ordered = sorted(
                ordered_night_instances,
                key=lambda item: (item.date, item.facility.name, item.start_datetime, item.id),
            )
            for start_index, start_instance in enumerate(ordered):
                current = [start_instance]
                windows.append(list(current))
                previous = start_instance
                for next_instance in ordered[start_index + 1:]:
                    if next_instance.date != previous.date + timedelta(days=1):
                        break
                    current.append(next_instance)
                    windows.append(list(current))
                    previous = next_instance
            return windows

        initial_fill_hours = defaultdict(lambda: Decimal('0'))
        initial_fill_shifts = defaultdict(int)
        initial_fill_template_indexes = defaultdict(list)
        initial_fill_intervals = defaultdict(_AssignmentIntervalIndex)
        initial_fill_night_dates = defaultdict(set)
        initial_fill_night_instances = defaultdict(list)
        initial_fill_weekend_dates = defaultdict(set)
        initial_fill_weekend_weeks = defaultdict(set)
        initial_fill_assigned_dates = defaultdict(set)
        initial_fill_template_positions = _template_occurrence_positions(instances)
        initial_fill_open_capacity = defaultdict(lambda: defaultdict(lambda: Decimal('0')))
        initial_fill_opportunity_windows = set()
        if start_mode == OptimizerRun.StartMode.FRESH_FILL:
            # Aggregate open capacity by facility and configured period. This
            # stays proportional to facilities and rule windows, not the much
            # larger physician-by-shift cross product of a long schedule.
            initial_fill_opportunity_windows = {
                (row['window_start'], row['window_end'], row['units'])
                for rows in workload_ranges_by_physician.values()
                for row in rows if row['min_value'] is not None
            }
            for open_instance in instances:
                open_slots = max(open_instance.required_staffing - len(state[open_instance.id]), 0)
                if not open_slots:
                    continue
                for window_start, window_end, units in initial_fill_opportunity_windows:
                    if window_start <= open_instance.date <= window_end:
                        key = (window_start, window_end, units)
                        slot_units = Decimal('1') if units == 'SHIFTS' else _shift_hours(open_instance)
                        initial_fill_open_capacity[open_instance.facility_id][key] += slot_units * open_slots

        def sync_initial_fill_counters():
            initial_fill_hours.clear()
            initial_fill_shifts.clear()
            initial_fill_template_indexes.clear()
            initial_fill_intervals.clear()
            initial_fill_night_dates.clear()
            initial_fill_night_instances.clear()
            initial_fill_weekend_dates.clear()
            initial_fill_weekend_weeks.clear()
            initial_fill_assigned_dates.clear()
            for physician_id, prior_instances in published_boundary_context.items():
                for prior_instance in prior_instances:
                    initial_fill_intervals[physician_id].append((
                        prior_instance.start_datetime,
                        prior_instance.end_datetime,
                    ))
                    initial_fill_assigned_dates[physician_id].add(prior_instance.date)
                    if prior_instance.shift_template.night_shift:
                        initial_fill_night_dates[physician_id].add(prior_instance.date)
                    if _is_weekend_designated(prior_instance):
                        initial_fill_weekend_dates[physician_id].add(prior_instance.date)
                        initial_fill_weekend_weeks[physician_id].add(
                            _weekend_anchor(prior_instance.date)
                        )
            for assigned_instance in instances:
                position = initial_fill_template_positions.get(assigned_instance.id)
                for physician_id in state[assigned_instance.id]:
                    initial_fill_intervals[physician_id].append((
                        assigned_instance.start_datetime, assigned_instance.end_datetime,
                    ))
                    initial_fill_hours[physician_id] += _shift_hours(assigned_instance)
                    initial_fill_shifts[physician_id] += 1
                    initial_fill_assigned_dates[physician_id].add(assigned_instance.date)
                    if assigned_instance.shift_template.night_shift:
                        initial_fill_night_dates[physician_id].add(assigned_instance.date)
                        initial_fill_night_instances[physician_id].append(
                            assigned_instance
                        )
                    if _is_weekend_designated(assigned_instance):
                        initial_fill_weekend_dates[physician_id].add(assigned_instance.date)
                        initial_fill_weekend_weeks[physician_id].add(
                            _weekend_anchor(assigned_instance.date)
                        )
                    if position is not None:
                        template_id, occurrence_index = position
                        initial_fill_template_indexes[(physician_id, template_id)].append(occurrence_index)

        if NIGHT_BLOCK_BUILDER_ENABLED:
            night_block_diagnostics = {
                'assignments_made': assignments_made,
                'rest_violations_blocked': rest_violations_blocked,
                'night_block_assignment_attempts': (
                    night_block_assignment_attempts
                ),
                'night_block_assignment_successes': (
                    night_block_assignment_successes
                ),
                'night_block_builder_candidates_created': (
                    night_block_builder_candidates_created
                ),
                'night_block_builder_score_before': (
                    night_block_builder_score_before
                ),
                'night_block_builder_score_after': (
                    night_block_builder_score_after
                ),
                'physicians_below_night_min_before_night_build': (
                    physicians_below_night_min_before_night_build
                ),
                'physicians_below_night_min_after_night_build': (
                    physicians_below_night_min_after_night_build
                ),
                'night_recovery_conflicts_after_night_build': (
                    night_recovery_conflicts_after_night_build
                ),
                'night_distribution_by_physician_after_build': (
                    night_distribution_by_physician_after_build
                ),
                'night_block_builder_rejections_by_reason': (
                    night_block_builder_rejections_by_reason
                ),
                'night_block_builder_lengths_assigned': (
                    night_block_builder_lengths_assigned
                ),
                'night_block_builder_assigned_blocks': (
                    night_block_builder_assigned_blocks
                ),
            }
            build_night_blocks_v1({
                'state': state,
                'diagnostics': night_block_diagnostics,
                'instances': instances,
                'physicians': physicians,
                'targets': targets,
                'contract_by_physician': contract_by_physician,
                'requests_by_physician_date': requests_by_physician_date,
                'eligible_facilities_by_physician': (
                    eligible_facilities_by_physician
                ),
                'minimum_rest_by_physician': minimum_rest_by_physician,
                'night_instances': night_instances,
                'instances_by_id': instances_by_id,
                'runtime_exceeded': runtime_exceeded,
                'mark_timeout': mark_timeout,
                'night_rule_window_deficit': night_rule_window_deficit,
                'consecutive_night_windows': consecutive_night_windows,
                'shuffle': shuffle,
                'block_candidate_lengths': block_candidate_lengths,
                'night_recovery_conflict_count': (
                    night_recovery_conflict_count
                ),
                'night_distribution_rows': night_distribution_rows,
                'rng': rng,
            })
            assignments_made = night_block_diagnostics[
                'assignments_made'
            ]
            rest_violations_blocked = night_block_diagnostics[
                'rest_violations_blocked'
            ]
            night_block_assignment_attempts = night_block_diagnostics[
                'night_block_assignment_attempts'
            ]
            night_block_assignment_successes = night_block_diagnostics[
                'night_block_assignment_successes'
            ]
            night_block_builder_candidates_created = night_block_diagnostics[
                'night_block_builder_candidates_created'
            ]
            night_block_builder_score_before = night_block_diagnostics[
                'night_block_builder_score_before'
            ]
            night_block_builder_score_after = night_block_diagnostics[
                'night_block_builder_score_after'
            ]
            physicians_below_night_min_before_night_build = (
                night_block_diagnostics[
                    'physicians_below_night_min_before_night_build'
                ]
            )
            physicians_below_night_min_after_night_build = (
                night_block_diagnostics[
                    'physicians_below_night_min_after_night_build'
                ]
            )
            night_recovery_conflicts_after_night_build = (
                night_block_diagnostics[
                    'night_recovery_conflicts_after_night_build'
                ]
            )
            night_distribution_by_physician_after_build = (
                night_block_diagnostics[
                    'night_distribution_by_physician_after_build'
                ]
            )
        sync_initial_fill_counters()
        # Chronological construction is essential for the extension bonus to
        # see yesterday's assignment when choosing today's physician.  Keep
        # random tie-breaking among simultaneous slots so fresh fills remain
        # meaningfully diversified across seeds.
        night_instances = random_tie_sorted(
            night_instances,
            key=lambda item: (item.date, item.start_datetime),
        )
        # Weekend-block construction also needs yesterday's assignment to be
        # visible when evaluating today. Randomize only simultaneous slots;
        # shuffling the entire phase destroys that local structure.
        non_night_instances = random_tie_sorted(
            non_night_instances,
            key=lambda item: (item.date, item.start_datetime),
        )
        placement_diagnostics = {
            'assignments_made': assignments_made,
            'rest_violations_blocked': rest_violations_blocked,
            'night_block_assignment_attempts': night_block_assignment_attempts,
            'night_block_assignment_successes': night_block_assignment_successes,
            'nonnight_assignments_blocked_by_recovery': (
                nonnight_assignments_blocked_by_recovery
            ),
            'nonnight_assignments_allowed_despite_recovery': (
                nonnight_assignments_allowed_despite_recovery
            ),
            'candidates_considered_before_timeout': (
                candidates_considered_before_timeout
            ),
            'initial_fill_workload_guard_candidates_above_max': (
                initial_fill_workload_guard_candidates_above_max
            ),
            'initial_fill_workload_guard_candidates_deprioritized': (
                initial_fill_workload_guard_candidates_deprioritized
            ),
            'initial_fill_workload_guard_examples': (
                initial_fill_workload_guard_examples
            ),
        }
        placement_context = {
            'state': state,
            'diagnostics': placement_diagnostics,
            'runtime_exceeded': runtime_exceeded,
            'mark_timeout': mark_timeout,
            'is_timed_out': lambda: timed_out,
            'shuffle': shuffle,
            'rng': rng,
            'physicians': physicians,
            'instances': instances,
            'instances_by_id': instances_by_id,
            'targets': targets,
            'contract_by_physician': contract_by_physician,
            'requests_by_physician_date': requests_by_physician_date,
            'eligible_facilities_by_physician': (
                eligible_facilities_by_physician
            ),
            'minimum_rest_by_physician': minimum_rest_by_physician,
            'workload_ranges_by_physician': workload_ranges_by_physician,
            'workload_totals_by_physician': workload_totals_by_physician,
            'night_ranges_by_physician': night_ranges_by_physician,
            'night_totals_by_physician': night_totals_by_physician,
            'initial_fill_hours': initial_fill_hours,
            'initial_fill_shifts': initial_fill_shifts,
            'initial_fill_template_indexes': initial_fill_template_indexes,
            'initial_fill_intervals': initial_fill_intervals,
            'initial_fill_night_dates': initial_fill_night_dates,
            'initial_fill_night_instances': initial_fill_night_instances,
            'initial_fill_weekend_dates': initial_fill_weekend_dates,
            'initial_fill_weekend_weeks': initial_fill_weekend_weeks,
            'initial_fill_assigned_dates': initial_fill_assigned_dates,
            'initial_fill_template_positions': initial_fill_template_positions,
            'initial_fill_open_capacity': initial_fill_open_capacity,
            'initial_fill_opportunity_windows': initial_fill_opportunity_windows,
            'start_mode': start_mode,
        }
        if not timed_out:
            fill_open_instances_v1(
                placement_context, night_instances, 'night',
            )
            assignments_made = placement_diagnostics['assignments_made']
        if not timed_out:
            fill_open_instances_v1(
                placement_context, non_night_instances, 'non_night',
            )
        assignments_made = placement_diagnostics['assignments_made']
        rest_violations_blocked = placement_diagnostics[
            'rest_violations_blocked'
        ]
        night_block_assignment_attempts = placement_diagnostics[
            'night_block_assignment_attempts'
        ]
        night_block_assignment_successes = placement_diagnostics[
            'night_block_assignment_successes'
        ]
        nonnight_assignments_blocked_by_recovery = placement_diagnostics[
            'nonnight_assignments_blocked_by_recovery'
        ]
        nonnight_assignments_allowed_despite_recovery = placement_diagnostics[
            'nonnight_assignments_allowed_despite_recovery'
        ]
        candidates_considered_before_timeout = placement_diagnostics[
            'candidates_considered_before_timeout'
        ]
        initial_fill_workload_guard_candidates_above_max = (
            placement_diagnostics[
                'initial_fill_workload_guard_candidates_above_max'
            ]
        )
        initial_fill_workload_guard_candidates_deprioritized = (
            placement_diagnostics[
                'initial_fill_workload_guard_candidates_deprioritized'
            ]
        )

        assignment_pairs_at_first_score = {
            (instance_id, physician_id)
            for instance_id, physician_ids in state.items()
            for physician_id in physician_ids
        }
        assignment_pairs_added_before_first_score = (
            assignment_pairs_at_first_score - assignment_pairs_before_pre_score_changes
        )
        assignment_pairs_removed_before_first_score = (
            assignment_pairs_before_pre_score_changes - assignment_pairs_at_first_score
        )

        initial_scoring = _score_schedule(
            instances,
            physicians,
            state,
            targets,
            contract_by_physician,
            requests_by_physician_date,
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
            include_internal_night_heuristics=True,
        )
        search_initial_score = initial_scoring['score']
        # A source Run contributes assignments, never its historical score.
        # Current requests and effective Contracts may have changed, so the
        # authoritative score of the copied state is this Run's true baseline.
        reported_initial_score = search_initial_score
        same_shift_violations_initial = len(initial_scoring['same_shift_violations'])
        initial_night_report = _night_violation_report(
            instances,
            physicians,
            state,
            contract_by_physician,
        )
        initial_night_block_debug = _night_block_debug(
            instances,
            physicians,
            state,
            contract_by_physician,
        )
        initial_workload_range_counts = _workload_range_counts(initial_scoring)
        final_score = search_initial_score
        progress_ready = True
        if construction_only:
            # Publish/persist the first complete hard-legal construction
            # before entering the legacy request-repair search. On large
            # blocks that search can evaluate thousands of full schedules and
            # previously prevented Fresh Fill from producing any visible
            # starting result for several minutes.
            observe_best(state, initial_scoring)
        improvement_count = 0
        iterations_run = 0
        max_passes = (
            MAX_PHASE_PASSES
            if NIGHT_BLOCK_BUILDER_ENABLED
            else SAFE_BASELINE_PHASE_PASSES
        )
        max_candidates_per_repair = (
            MAX_CANDIDATES_PER_REPAIR
            if NIGHT_BLOCK_BUILDER_ENABLED
            else SAFE_BASELINE_CANDIDATES_PER_REPAIR
        )
        max_swap_attempts_per_pass = (
            MAX_GENERAL_SWAPS
            if NIGHT_BLOCK_BUILDER_ENABLED
            else SAFE_BASELINE_GENERAL_SWAPS
        )
        physician_ids = [physician.id for physician in physicians]
        phase_order = [
            'request_on_preflight',
            'workload_revisit',
            'night_spacing_revisit',
            'request_repair',
            'night_minimum_repair',
            'post_night_recovery_repair',
            'workload_range_repair',
            'workload_minimum_repair',
            'same_shift_repair',
            'consecutive_day_repair',
            'general_hill_climb_swaps',
            'final_plateau_repair',
        ]
        phase_attempts = defaultdict(int)
        phase_runtime_seconds = defaultdict(float)
        phase_improvements = defaultdict(int)
        phase_passes_run = 0
        stopped_reason = 'no_improvement'
        request_repair_attempts = 0
        request_repair_improvements = 0
        post_night_recovery_repair_attempts = 0
        post_night_recovery_repair_improvements = 0
        workload_repair_attempts = 0
        workload_repair_improvements = 0
        workload_candidate_moves_considered = 0
        reassignment_candidates_rejected_incrementally = 0
        reassignment_candidates_full_score_verified = 0
        workload_candidate_swaps_considered = 0
        workload_moves_accepted = 0
        workload_swaps_accepted = 0
        workload_minimum_repair_physicians_considered = 0
        workload_minimum_repair_candidates_considered = 0
        workload_minimum_repair_accepts = 0
        workload_minimum_repair_best_delta = None
        workload_minimum_repair_rejected_reasons = defaultdict(int)
        workload_minimum_repair_turner_summary = {
            'physicians': [],
            'candidates_considered': 0,
            'accepts': [],
            'rejected_reasons': defaultdict(int),
        }
        general_swap_attempts = 0
        general_swap_improvements = 0
        workload_transfer_attempts = 0
        workload_transfer_improvements = 0
        same_shift_break_attempts = 0
        same_shift_break_improvements = 0
        same_shift_fix_valid_alternatives = 0
        night_fix_attempts = 0
        night_fix_valid_alternatives = 0
        night_fix_improvements = 0
        night_minimum_fix_attempts = 0
        night_minimum_fix_valid_alternatives = 0
        night_minimum_fix_improvements = 0
        night_minimum_direct_reassignment_attempts = 0
        night_minimum_direct_reassignment_successes = 0
        night_minimum_swap_attempts = 0
        night_minimum_swap_successes = 0
        night_minimum_repair_debug = []
        consecutive_day_break_attempts = 0
        consecutive_day_break_improvements = 0
        swap_attempts = 0
        swap_improvements = 0
        final_plateau_repair_attempts = 0
        final_plateau_repair_accepts = 0
        workload_micro_repairs_attempted = 0
        workload_micro_repairs_accepted = 0
        workload_micro_repair_best_delta = None
        workload_micro_repair_best_rejected_reason = None
        workload_micro_repair_accepted_details = []
        over_max_physicians_considered = []
        night_recovery_repairs_attempted = 0
        night_recovery_repairs_accepted = 0
        pairwise_swaps_attempted = 0
        pairwise_swaps_accepted = 0
        best_pairwise_swap_delta = None
        accepted_pairwise_swap_details = []
        pairwise_rescan_rounds = 0
        pairwise_candidates_considered = 0
        pairwise_candidates_skipped_by_cap = 0
        pairwise_best_missed_candidate_if_any = None
        pairwise_accepts_after_rescan = 0
        weekend_repairs_attempted = 0
        weekend_repairs_accepted = 0
        weekend_repair_rescan_rounds = 0
        score_before_final_plateau_repair = None
        score_after_final_plateau_repair = None
        final_plateau_repair_reason = 'not_run'

        def score_is_zero():
            current = _score_schedule(
                instances,
                physicians,
                state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            )
            return all(
                value <= Decimal('0')
                for key, value in current['breakdown'].items()
                if key != 'total_score'
            )

        def is_optimization_improvement(candidate_scoring):
            current_priority = (
                _fixed_request_on_unmet_count(
                    instances, state, requests_by_physician_date,
                ),
                final_score,
            )
            return _optimization_priority(candidate_scoring) < current_priority

        def try_reassign(instance_id, from_physician_id, to_physician_id):
            if to_physician_id == from_physician_id:
                return None
            if to_physician_id in state[instance_id]:
                return None
            instance = instances_by_id[instance_id]
            trial_state = _copy_state(state)
            _replace_in_state(
                trial_state,
                instance_id,
                from_physician_id,
                to_physician_id,
            )
            if not _can_assign_in_state(
                trial_state,
                instances_by_id,
                instance,
                to_physician_id,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                exclude_instance_id=instance_id,
            ):
                return None
            return _score_schedule(
                instances,
                physicians,
                trial_state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            ), trial_state

        def has_hard_invalids(scoring):
            validation = scoring['validation']
            return any(
                validation.get(key, 0)
                for key in (
                    'final_overlap_violations',
                    'final_duplicate_violations',
                    'final_overstaffed_violations',
                    'final_inactive_physician_violations',
                    'final_facility_ineligible_violations',
                )
            )

        def try_swap(left_instance_id, left_physician_id, right_instance_id, right_physician_id):
            if left_instance_id == right_instance_id:
                return None
            if left_physician_id == right_physician_id:
                return None
            if right_physician_id in state[left_instance_id]:
                return None
            if left_physician_id in state[right_instance_id]:
                return None
            left_instance = instances_by_id[left_instance_id]
            right_instance = instances_by_id[right_instance_id]
            trial_state = _copy_state(state)
            _replace_in_state(
                trial_state,
                left_instance_id,
                left_physician_id,
                right_physician_id,
            )
            _replace_in_state(
                trial_state,
                right_instance_id,
                right_physician_id,
                left_physician_id,
            )
            if not _can_assign_in_state(
                trial_state,
                instances_by_id,
                left_instance,
                right_physician_id,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                exclude_instance_id=left_instance_id,
            ):
                return None
            if not _can_assign_in_state(
                trial_state,
                instances_by_id,
                right_instance,
                left_physician_id,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                exclude_instance_id=right_instance_id,
            ):
                return None
            return _score_schedule(
                instances,
                physicians,
                trial_state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            ), trial_state

        def try_three_cycle(
            requested_instance_id,
            current_owner_id,
            requested_physician_id,
            requester_instance_id,
            third_instance_id,
            third_physician_id,
        ):
            if len({current_owner_id, requested_physician_id, third_physician_id}) != 3:
                return None
            if len({requested_instance_id, requester_instance_id, third_instance_id}) != 3:
                return None
            requested_instance = instances_by_id[requested_instance_id]
            requester_instance = instances_by_id[requester_instance_id]
            third_instance = instances_by_id[third_instance_id]
            trial_state = _copy_state(state)
            _replace_in_state(
                trial_state, requested_instance_id,
                current_owner_id, requested_physician_id,
            )
            _replace_in_state(
                trial_state, requester_instance_id,
                requested_physician_id, third_physician_id,
            )
            _replace_in_state(
                trial_state, third_instance_id,
                third_physician_id, current_owner_id,
            )
            checks = (
                (requested_instance, requested_physician_id, requested_instance_id),
                (requester_instance, third_physician_id, requester_instance_id),
                (third_instance, current_owner_id, third_instance_id),
            )
            if any(
                not _can_assign_in_state(
                    trial_state,
                    instances_by_id,
                    candidate_instance,
                    candidate_physician_id,
                    eligible_facilities_by_physician,
                    minimum_rest_by_physician,
                    exclude_instance_id=exclude_instance_id,
                )
                for candidate_instance, candidate_physician_id, exclude_instance_id in checks
            ):
                return None
            return _score_schedule(
                instances,
                physicians,
                trial_state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            ), trial_state

        def try_request_centered_rebuild(
            requested_instance_id,
            current_owner_id,
            requested_physician_id,
            *,
            max_depth=5,
            node_budget=3000,
        ):
            """Find a bounded assignment cycle that satisfies a request-on."""
            requested_instance = instances_by_id[requested_instance_id]
            initial_state = _copy_state(state)
            _replace_in_state(
                initial_state,
                requested_instance_id,
                current_owner_id,
                requested_physician_id,
            )
            nodes = 0

            def ordered_outgoing(trial_state, giver_id, used_instance_ids):
                candidate_ids = [
                    candidate_id
                    for candidate_id, physician_ids in trial_state.items()
                    if giver_id in physician_ids
                    and candidate_id not in used_instance_ids
                    and (candidate_id, giver_id) not in manual_pairs
                ]
                candidate_ids.sort(
                    key=lambda candidate_id: (
                        instances_by_id[candidate_id].shift_template.night_shift
                        != requested_instance.shift_template.night_shift,
                        abs(
                            _shift_hours(instances_by_id[candidate_id])
                            - _shift_hours(requested_instance)
                        ),
                        abs(
                            (instances_by_id[candidate_id].date - requested_instance.date).days
                        ),
                        candidate_id,
                    )
                )
                return candidate_ids[:16]

            def completed_result(trial_state):
                scoring = _score_schedule(
                    instances,
                    physicians,
                    trial_state,
                    targets,
                    contract_by_physician,
                    requests_by_physician_date,
                    eligible_facilities_by_physician,
                    minimum_rest_by_physician,
                    include_internal_night_heuristics=True,
                )
                if has_hard_invalids(scoring) or not is_optimization_improvement(scoring):
                    return None
                return scoring, trial_state

            def search(trial_state, giver_id, used_physician_ids, used_instance_ids, depth):
                nonlocal nodes
                if nodes >= node_budget:
                    return None
                for outgoing_id in ordered_outgoing(trial_state, giver_id, used_instance_ids):
                    if nodes >= node_budget:
                        break
                    outgoing = instances_by_id[outgoing_id]

                    # Closing the cycle restores the original owner's workload.
                    if current_owner_id not in trial_state[outgoing_id]:
                        nodes += 1
                        closed_state = _copy_state(trial_state)
                        _replace_in_state(
                            closed_state,
                            outgoing_id,
                            giver_id,
                            current_owner_id,
                        )
                        result = completed_result(closed_state)
                        if result is not None:
                            return result

                    if depth >= max_depth:
                        continue
                    recipient_ids = [
                        physician.id
                        for physician in physicians
                        if physician.id not in used_physician_ids
                        and physician.id != current_owner_id
                        and _is_instance_eligible(
                            outgoing, physician.id, eligible_facilities_by_physician,
                        )
                        and physician.id not in trial_state[outgoing_id]
                    ]
                    recipient_ids.sort(
                        key=lambda physician_id: (
                            abs(
                                sum(
                                    _shift_hours(instances_by_id[candidate_id])
                                    for candidate_id, physician_ids in trial_state.items()
                                    if physician_id in physician_ids
                                )
                                - sum(
                                    _shift_hours(instances_by_id[candidate_id])
                                    for candidate_id, physician_ids in trial_state.items()
                                    if giver_id in physician_ids
                                )
                            ),
                            physician_id,
                        )
                    )
                    for recipient_id in recipient_ids[:12]:
                        if nodes >= node_budget:
                            break
                        nodes += 1
                        next_state = _copy_state(trial_state)
                        _replace_in_state(
                            next_state,
                            outgoing_id,
                            giver_id,
                            recipient_id,
                        )
                        result = search(
                            next_state,
                            recipient_id,
                            {*used_physician_ids, recipient_id},
                            {*used_instance_ids, outgoing_id},
                            depth + 1,
                        )
                        if result is not None:
                            return result
                return None

            result = search(
                initial_state,
                requested_physician_id,
                {requested_physician_id},
                {requested_instance_id},
                1,
            )
            return result, nodes

        def repair_requested_shifts_on(candidate_budget):
            """Exhaust improving directed request-on moves before general search."""
            nonlocal state, final_score, improvement_count
            nonlocal request_repair_attempts, request_repair_improvements
            nonlocal candidates_considered_before_timeout, iterations_run

            accepted = 0
            attempts = 0
            while attempts < candidate_budget and runtime_seconds_elapsed() < runtime_limit_seconds:
                directed_candidates = _request_on_repair_candidates(
                    instances,
                    state,
                    manual_pairs,
                    contract_by_physician,
                    requests_by_physician_date,
                )
                if not directed_candidates:
                    break
                improved_request = False
                for requested_physician_id, from_physician_id, instance_id in directed_candidates:
                    if attempts >= candidate_budget or runtime_seconds_elapsed() >= runtime_limit_seconds:
                        break
                    attempts += 1
                    candidates_considered_before_timeout += 1
                    iterations_run += 1
                    request_repair_attempts += 1
                    phase_attempts['request_on_preflight'] += 1
                    result = try_reassign(
                        instance_id,
                        from_physician_id,
                        requested_physician_id,
                    )
                    if result is not None and is_optimization_improvement(result[0]):
                        final_score, state = result[0]['score'], result[1]
                        improvement_count += 1
                        request_repair_improvements += 1
                        phase_improvements['request_on_preflight'] += 1
                        accepted += 1
                        improved_request = True
                        break

                    requested_instance = instances_by_id[instance_id]
                    owned_swap_candidates = [
                        owned_instance_id
                        for owned_instance_id, physician_ids in state.items()
                        if requested_physician_id in physician_ids
                        and owned_instance_id != instance_id
                        and (owned_instance_id, requested_physician_id) not in manual_pairs
                    ]
                    owned_swap_candidates.sort(
                        key=lambda owned_instance_id: (
                            instances_by_id[owned_instance_id].date != requested_instance.date,
                            instances_by_id[owned_instance_id].shift_template.night_shift
                            != requested_instance.shift_template.night_shift,
                            abs(
                                _shift_hours(instances_by_id[owned_instance_id])
                                - _shift_hours(requested_instance)
                            ),
                            abs(
                                (
                                    instances_by_id[owned_instance_id].date
                                    - requested_instance.date
                                ).days
                            ),
                            owned_instance_id,
                        )
                    )
                    for owned_instance_id in owned_swap_candidates:
                        if attempts >= candidate_budget:
                            break
                        attempts += 1
                        candidates_considered_before_timeout += 1
                        iterations_run += 1
                        request_repair_attempts += 1
                        phase_attempts['request_on_preflight'] += 1
                        result = try_swap(
                            instance_id,
                            from_physician_id,
                            owned_instance_id,
                            requested_physician_id,
                        )
                        if result is None or not is_optimization_improvement(result[0]):
                            continue
                        final_score, state = result[0]['score'], result[1]
                        improvement_count += 1
                        request_repair_improvements += 1
                        phase_improvements['request_on_preflight'] += 1
                        accepted += 1
                        improved_request = True
                        break
                    if improved_request:
                        break

                    remaining_budget = candidate_budget - attempts
                    if remaining_budget > 0:
                        result, rebuild_nodes = try_request_centered_rebuild(
                            instance_id,
                            from_physician_id,
                            requested_physician_id,
                            node_budget=min(3000, remaining_budget),
                        )
                        attempts += rebuild_nodes
                        candidates_considered_before_timeout += rebuild_nodes
                        iterations_run += rebuild_nodes
                        request_repair_attempts += rebuild_nodes
                        phase_attempts['request_on_preflight'] += rebuild_nodes
                        if result is not None:
                            final_score, state = result[0]['score'], result[1]
                            improvement_count += 1
                            request_repair_improvements += 1
                            phase_improvements['request_on_preflight'] += 1
                            accepted += 1
                            improved_request = True
                            break

                    # If a two-person exchange cannot preserve both workloads,
                    # try a bounded three-person rotation with comparable shifts.
                    for requester_instance_id in owned_swap_candidates:
                        if attempts >= candidate_budget:
                            break
                        requester_instance = instances_by_id[requester_instance_id]
                        third_pairs = [
                            (third_instance_id, third_physician_id)
                            for third_instance_id, physician_ids in state.items()
                            for third_physician_id in physician_ids
                            if third_physician_id not in {
                                from_physician_id,
                                requested_physician_id,
                            }
                            and third_instance_id != requester_instance_id
                            and (third_instance_id, third_physician_id) not in manual_pairs
                            and instances_by_id[third_instance_id].shift_template.night_shift
                            == requested_instance.shift_template.night_shift
                        ]
                        third_pairs.sort(
                            key=lambda pair: (
                                abs(
                                    _shift_hours(instances_by_id[pair[0]])
                                    - _shift_hours(requested_instance)
                                ),
                                abs(
                                    (instances_by_id[pair[0]].date - requested_instance.date).days
                                ),
                                pair[0],
                                pair[1],
                            )
                        )
                        for third_instance_id, third_physician_id in third_pairs:
                            if attempts >= candidate_budget:
                                break
                            attempts += 1
                            candidates_considered_before_timeout += 1
                            iterations_run += 1
                            request_repair_attempts += 1
                            phase_attempts['request_on_preflight'] += 1
                            result = try_three_cycle(
                                instance_id,
                                from_physician_id,
                                requested_physician_id,
                                requester_instance_id,
                                third_instance_id,
                                third_physician_id,
                            )
                            if result is None or not is_optimization_improvement(result[0]):
                                continue
                            final_score, state = result[0]['score'], result[1]
                            improvement_count += 1
                            request_repair_improvements += 1
                            phase_improvements['request_on_preflight'] += 1
                            accepted += 1
                            improved_request = True
                            break
                        if improved_request:
                            break
                    if improved_request:
                        break
                if not improved_request:
                    break
            return accepted

        def repair_requested_shift_blocks(max_neighborhoods=4):
            """Repair coupled request-on blocks before single-move search."""
            nonlocal state, final_score, improvement_count
            nonlocal request_repair_attempts, request_repair_improvements
            nonlocal candidates_considered_before_timeout, iterations_run

            accepted = 0
            attempted_cluster_keys = set()
            if not instances:
                return accepted
            schedule_start = min(instance.date for instance in instances)
            schedule_end = max(instance.date for instance in instances)
            boundary_padding = _constraint_boundary_padding_days(
                contract_by_physician,
            )

            while accepted < max_neighborhoods and not runtime_exceeded():
                directed = _request_on_repair_candidates(
                    instances,
                    state,
                    manual_pairs,
                    contract_by_physician,
                    requests_by_physician_date,
                )
                if not directed:
                    break

                instances_by_requester = defaultdict(list)
                for requested_physician_id, _owner_id, instance_id in directed:
                    requested_instance = instances_by_id[instance_id]
                    matching_requests = [
                        request
                        for request in requests_by_physician_date.get(
                            (requested_physician_id, requested_instance.date), ()
                        )
                        if request.request_type in {
                            ScheduleRequest.RequestType.DAY_ON,
                            ScheduleRequest.RequestType.SHIFT_ON,
                        }
                        and (
                            request.request_type == ScheduleRequest.RequestType.DAY_ON
                            or requested_instance.shift_template_id in {
                                template.id for template in request.shift_templates.all()
                            }
                        )
                    ]
                    is_fixed = any(
                        request.weight == ScheduleRequest.Weight.FIXED
                        for request in matching_requests
                    )
                    instances_by_requester[
                        requested_physician_id, is_fixed
                    ].append(requested_instance)

                clusters = []
                for (physician_id, is_fixed), requested_instances in instances_by_requester.items():
                    ordered = sorted(
                        {item.id: item for item in requested_instances}.values(),
                        key=lambda item: (item.date, item.id),
                    )
                    current = []
                    for requested_instance in ordered:
                        if (
                            current
                            and requested_instance.date
                            > current[-1].date + timedelta(days=1)
                        ):
                            clusters.append((physician_id, is_fixed, current))
                            current = []
                        current.append(requested_instance)
                    if current:
                        clusters.append((physician_id, is_fixed, current))

                def cluster_penalty(item):
                    physician_id, _is_fixed, requested_instances = item
                    contract = contract_by_physician[physician_id]
                    return sum(
                        max(
                            (
                                _request_weight(contract, request.weight)
                                for request in requests_by_physician_date.get(
                                    (physician_id, requested_instance.date), ()
                                )
                                if request.request_type in {
                                    ScheduleRequest.RequestType.DAY_ON,
                                    ScheduleRequest.RequestType.SHIFT_ON,
                                }
                            ),
                            default=Decimal('0'),
                        )
                        for requested_instance in requested_instances
                    )

                clusters.sort(key=lambda item: (
                    not item[1],
                    -cluster_penalty(item),
                    item[2][0].date,
                    item[0],
                ))

                improved_cluster = False
                for physician_id, is_fixed, cluster in clusters:
                    cluster_key = (
                        physician_id,
                        tuple(instance.id for instance in cluster),
                    )
                    if cluster_key in attempted_cluster_keys:
                        continue
                    attempted_cluster_keys.add(cluster_key)
                    cluster_ids = {instance.id for instance in cluster}
                    focus_start = max(
                        schedule_start,
                        cluster[0].date - timedelta(days=boundary_padding),
                    )
                    focus_end = min(
                        schedule_end,
                        cluster[-1].date + timedelta(days=boundary_padding),
                    )
                    current_scoring = _score_schedule(
                        instances, physicians, state, targets,
                        contract_by_physician, requests_by_physician_date,
                        eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                        include_internal_night_heuristics=True,
                    )

                    # First try the common corrected-request case directly:
                    # exchange every requested shift in the compact block with
                    # the requester's existing shift on that date. Evaluating
                    # the whole block at once avoids transient rest conflicts
                    # between the old day series and the new night series.
                    direct_state = _copy_state(state)
                    used_outgoing_ids = set()
                    direct_possible = True
                    for requested_instance in cluster:
                        current_owners = [
                            owner_id for owner_id in direct_state[requested_instance.id]
                            if owner_id != physician_id
                            and (requested_instance.id, owner_id) not in manual_pairs
                        ]
                        if not current_owners:
                            direct_possible = False
                            break
                        current_owner_id = current_owners[0]
                        outgoing_candidates = [
                            candidate
                            for candidate in instances
                            if candidate.date == requested_instance.date
                            and candidate.id != requested_instance.id
                            and candidate.id not in used_outgoing_ids
                            and physician_id in direct_state[candidate.id]
                            and (candidate.id, physician_id) not in manual_pairs
                            and current_owner_id not in direct_state[candidate.id]
                        ]
                        outgoing_candidates.sort(key=lambda candidate: (
                            candidate.facility_id != requested_instance.facility_id,
                            abs(
                                _shift_hours(candidate)
                                - _shift_hours(requested_instance)
                            ),
                            candidate.id,
                        ))
                        _replace_in_state(
                            direct_state,
                            requested_instance.id,
                            current_owner_id,
                            physician_id,
                        )
                        if outgoing_candidates:
                            outgoing = outgoing_candidates[0]
                            used_outgoing_ids.add(outgoing.id)
                            _replace_in_state(
                                direct_state,
                                outgoing.id,
                                physician_id,
                                current_owner_id,
                            )

                    if direct_possible:
                        direct_scoring = _score_schedule(
                            instances, physicians, direct_state, targets,
                            contract_by_physician, requests_by_physician_date,
                            eligible_facilities_by_physician,
                            minimum_rest_by_physician,
                            include_internal_night_heuristics=True,
                        )
                        request_repair_attempts += 1
                        phase_attempts['request_on_preflight'] += 1
                        candidates_considered_before_timeout += 1
                        iterations_run += 1
                        if (
                            not has_hard_invalids(direct_scoring)
                            and is_optimization_improvement(direct_scoring)
                        ):
                            state = direct_state
                            final_score = direct_scoring['score']
                            improvement_count += 1
                            request_repair_improvements += 1
                            phase_improvements['request_on_preflight'] += 1
                            accepted += 1
                            improved_cluster = True
                            break

                    if not is_fixed:
                        continue

                    request_padding = min(boundary_padding, 1)
                    focus_start = max(
                        schedule_start,
                        cluster[0].date - timedelta(days=request_padding),
                    )
                    focus_end = min(
                        schedule_end,
                        cluster[-1].date + timedelta(days=request_padding),
                    )
                    trial_state, trial_scoring, neighborhood_debug = (
                        _solve_bounded_multi_physician_neighborhood(
                            instances=instances,
                            physicians=physicians,
                            state=state,
                            scoring=current_scoring,
                            manual_pairs=manual_pairs,
                            targets=targets,
                            contract_by_physician=contract_by_physician,
                            requests_by_physician_date=requests_by_physician_date,
                            eligible_facilities_by_physician=(
                                eligible_facilities_by_physician
                            ),
                            minimum_rest_by_physician=minimum_rest_by_physician,
                            rng=rng,
                            focus_physician_ids={physician_id},
                            focus_instance_ids=cluster_ids,
                            focus_start=focus_start,
                            focus_end=focus_end,
                            cohort_size=min(max(len(cluster_ids) + 3, 8), 16),
                            time_limit_seconds=4,
                            should_stop=lambda: search_budget.reason() is not None,
                        )
                    )
                    request_repair_attempts += 1
                    phase_attempts['request_on_preflight'] += 1
                    candidates_considered_before_timeout += 1
                    iterations_run += 1
                    if not neighborhood_debug.get('accepted'):
                        continue
                    if not is_optimization_improvement(trial_scoring):
                        continue
                    state = trial_state
                    final_score = trial_scoring['score']
                    improvement_count += 1
                    request_repair_improvements += 1
                    phase_improvements['request_on_preflight'] += 1
                    accepted += 1
                    improved_cluster = True
                    break
                if not improved_cluster:
                    break
            return accepted

        if not (construction_only and construction_complete):
            request_preflight_started = runtime_seconds_elapsed()
            repair_requested_shift_blocks()
            repair_requested_shifts_on(
                max(5000, max_candidates_per_repair * max(max_passes, 1))
            )
            phase_runtime_seconds['request_on_preflight'] += (
                runtime_seconds_elapsed() - request_preflight_started
            )

        minimum_status = (
            _night_minimum_status(
                instances,
                physicians,
                state,
                contract_by_physician,
            )
            if NIGHT_BLOCK_BUILDER_ENABLED
            else {
                'physicians_under_night_minimum': [],
                'physicians_over_night_minimum': [],
            }
        )
        under_minimum_ids = {
            row['physician_id']
            for row in minimum_status['physicians_under_night_minimum']
        }
        over_minimum_ids = {
            row['physician_id']
            for row in minimum_status['physicians_over_night_minimum']
        }
        for to_physician_id in shuffle(sorted(under_minimum_ids)):
            if runtime_exceeded():
                mark_timeout('night_minimum_pre_repair')
                break
            improved_minimum = False
            night_sources = [
                (instance_id, from_physician_id)
                for instance_id, from_physician_id in _optimizer_pairs(state, manual_pairs)
                if from_physician_id in over_minimum_ids
                and instances_by_id[instance_id].shift_template.night_shift
            ]
            night_sources = shuffle(night_sources)
            for instance_id, from_physician_id in night_sources:
                candidates_considered_before_timeout += 1
                if runtime_exceeded():
                    mark_timeout('night_minimum_pre_repair')
                    break
                night_minimum_fix_attempts += 1
                result = try_reassign(instance_id, from_physician_id, to_physician_id)
                if result is None:
                    continue
                night_minimum_fix_valid_alternatives += 1
                trial_scoring, trial_state = result
                if is_optimization_improvement(trial_scoring):
                    state = trial_state
                    final_score = trial_scoring['score']
                    improvement_count += 1
                    night_minimum_fix_improvements += 1
                    improved_minimum = True
                    minimum_status = _night_minimum_status(
                        instances,
                        physicians,
                        state,
                        contract_by_physician,
                    )
                    under_minimum_ids = {
                        row['physician_id']
                        for row in minimum_status['physicians_under_night_minimum']
                    }
                    over_minimum_ids = {
                        row['physician_id']
                        for row in minimum_status['physicians_over_night_minimum']
                    }
                    break
            if improved_minimum:
                continue

            non_night_pairs = [
                (instance_id, physician_id)
                for instance_id, physician_id in _optimizer_pairs(state, manual_pairs)
                if physician_id == to_physician_id
                and not instances_by_id[instance_id].shift_template.night_shift
            ]
            donor_night_pairs = [
                (instance_id, physician_id)
                for instance_id, physician_id in _optimizer_pairs(state, manual_pairs)
                if physician_id in over_minimum_ids
                and instances_by_id[instance_id].shift_template.night_shift
            ]
            non_night_pairs = shuffle(non_night_pairs)
            donor_night_pairs = shuffle(donor_night_pairs)
            for non_night_instance_id, under_physician_id in non_night_pairs:
                if runtime_exceeded():
                    mark_timeout('night_minimum_pre_repair')
                    break
                if improved_minimum:
                    break
                for night_instance_id, donor_physician_id in donor_night_pairs:
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('night_minimum_pre_repair')
                        break
                    night_minimum_fix_attempts += 1
                    trial_state = _copy_state(state)
                    _replace_in_state(
                        trial_state,
                        night_instance_id,
                        donor_physician_id,
                        under_physician_id,
                    )
                    _replace_in_state(
                        trial_state,
                        non_night_instance_id,
                        under_physician_id,
                        donor_physician_id,
                    )
                    night_instance = instances_by_id[night_instance_id]
                    non_night_instance = instances_by_id[non_night_instance_id]
                    if not _can_assign_in_state(
                        trial_state,
                        instances_by_id,
                        night_instance,
                        under_physician_id,
                        eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                        exclude_instance_id=night_instance_id,
                    ):
                        continue
                    if not _can_assign_in_state(
                        trial_state,
                        instances_by_id,
                        non_night_instance,
                        donor_physician_id,
                        eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                        exclude_instance_id=non_night_instance_id,
                    ):
                        continue
                    night_minimum_fix_valid_alternatives += 1
                    trial_scoring = _score_schedule(
                        instances,
                        physicians,
                        trial_state,
                        targets,
                        contract_by_physician,
                        requests_by_physician_date,
                        eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                        include_internal_night_heuristics=True,
                    )
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        night_minimum_fix_improvements += 1
                        improved_minimum = True
                        minimum_status = _night_minimum_status(
                            instances,
                            physicians,
                            state,
                            contract_by_physician,
                        )
                        under_minimum_ids = {
                            row['physician_id']
                            for row in minimum_status['physicians_under_night_minimum']
                        }
                        over_minimum_ids = {
                            row['physician_id']
                            for row in minimum_status['physicians_over_night_minimum']
                        }
                        break

        workload_revisit_debug = {'attempts': 0, 'accepts': [], 'stopped_reason': 'not_run'}
        if max_passes > 0 and not runtime_exceeded() and start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE:
            # Reserve at least half the configured budget for the other repair phases.
            workload_deadline = min(runtime_limit_seconds / 2, runtime_seconds_elapsed() + 20)
            state, _workload_scoring, workload_revisit_debug = _run_productive_repair_rounds(
                _repair_workload_transfers, elapsed=runtime_seconds_elapsed,
                deadline=workload_deadline, candidate_limit=2000,
                on_improvement=observe_best if adaptive_runtime else None,
                stop_requested=search_budget.reason if adaptive_runtime else None,
                instances=instances, physicians=physicians, state=state,
                manual_pairs=manual_pairs, targets=targets,
                contract_by_physician=contract_by_physician,
                requests_by_physician_date=requests_by_physician_date,
                eligible_facilities_by_physician=eligible_facilities_by_physician,
                minimum_rest_by_physician=minimum_rest_by_physician,
            )
            improvement_count += len(workload_revisit_debug['accepts'])
            workload_moves_accepted += len(workload_revisit_debug['accepts'])
            workload_candidate_moves_considered += workload_revisit_debug['attempts']
            candidates_considered_before_timeout += workload_revisit_debug['attempts']
            phase_attempts['workload_revisit'] += workload_revisit_debug['attempts']
            phase_improvements['workload_revisit'] += len(workload_revisit_debug['accepts'])
            final_score = _score_schedule(
                instances, physicians, state, targets, contract_by_physician,
                requests_by_physician_date, eligible_facilities_by_physician,
                minimum_rest_by_physician, include_internal_night_heuristics=True,
            )['score']

        night_spacing_debug = {'attempts': 0, 'accepts': [], 'stopped_reason': 'not_run'}
        if max_passes > 0 and not runtime_exceeded() and start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE:
            spacing_deadline = min(runtime_limit_seconds * 0.75, runtime_seconds_elapsed() + 20)
            maximum_started = runtime_seconds_elapsed()
            maximum_deadline = min(spacing_deadline, runtime_seconds_elapsed() + 8)
            state, _, maximum_debug = _repair_night_spacing_swaps(
                instances=instances, physicians=physicians, state=state,
                manual_pairs=manual_pairs, targets=targets,
                contract_by_physician=contract_by_physician,
                requests_by_physician_date=requests_by_physician_date,
                eligible_facilities_by_physician=eligible_facilities_by_physician,
                minimum_rest_by_physician=minimum_rest_by_physician,
                should_stop=lambda: runtime_seconds_elapsed() >= maximum_deadline or (adaptive_runtime and search_budget.reason() is not None),
                candidate_limit=600, maximum_only=True,
                on_improvement=observe_best if adaptive_runtime else None,
            )
            maximum_debug['runtime_seconds'] = runtime_seconds_elapsed() - maximum_started
            recovery_started = runtime_seconds_elapsed()
            recovery_deadline = min(spacing_deadline, recovery_started + 8)
            state, _, recovery_debug = _repair_recovery_day_swaps(
                instances=instances, physicians=physicians, state=state,
                manual_pairs=manual_pairs, targets=targets,
                contract_by_physician=contract_by_physician,
                requests_by_physician_date=requests_by_physician_date,
                eligible_facilities_by_physician=eligible_facilities_by_physician,
                minimum_rest_by_physician=minimum_rest_by_physician,
                should_stop=lambda: runtime_seconds_elapsed() >= recovery_deadline or (adaptive_runtime and search_budget.reason() is not None),
                candidate_limit=600,
                on_improvement=observe_best if adaptive_runtime else None,
            )
            recovery_debug['runtime_seconds'] = runtime_seconds_elapsed() - recovery_started
            state, _, night_spacing_debug = _run_productive_repair_rounds(
                _repair_night_spacing_swaps, elapsed=runtime_seconds_elapsed,
                deadline=spacing_deadline, candidate_limit=2000 - maximum_debug['attempts'] - recovery_debug['attempts'],
                on_improvement=observe_best if adaptive_runtime else None,
                stop_requested=search_budget.reason if adaptive_runtime else None,
                instances=instances, physicians=physicians, state=state,
                manual_pairs=manual_pairs, targets=targets,
                contract_by_physician=contract_by_physician,
                requests_by_physician_date=requests_by_physician_date,
                eligible_facilities_by_physician=eligible_facilities_by_physician,
                minimum_rest_by_physician=minimum_rest_by_physician,
            )
            night_spacing_debug['night_maximum'] = maximum_debug
            night_spacing_debug['recovery_day'] = recovery_debug
            night_spacing_debug['runtime_seconds'] = night_spacing_debug.get('runtime_seconds', 0) + recovery_debug['runtime_seconds']
            night_spacing_debug['attempts'] += recovery_debug['attempts']
            night_spacing_debug['accepts'] = recovery_debug['accepts'] + night_spacing_debug['accepts']
            night_spacing_debug['runtime_seconds'] = night_spacing_debug.get('runtime_seconds', 0) + maximum_debug['runtime_seconds']
            night_spacing_debug['attempts'] += maximum_debug['attempts']
            night_spacing_debug['accepts'] = maximum_debug['accepts'] + night_spacing_debug['accepts']
            improvement_count += len(night_spacing_debug['accepts'])
            candidates_considered_before_timeout += night_spacing_debug['attempts']
            phase_attempts['night_spacing_revisit'] += night_spacing_debug['attempts']
            phase_improvements['night_spacing_revisit'] += len(night_spacing_debug['accepts'])
            final_score = _score_schedule(
                instances, physicians, state, targets, contract_by_physician,
                requests_by_physician_date, eligible_facilities_by_physician,
                minimum_rest_by_physician, include_internal_night_heuristics=True,
            )['score']

        for _pass_number in range(max_passes):
            phase_passes_run += 1
            if runtime_exceeded():
                mark_timeout('phase_pass')
                break
            if score_is_zero():
                stopped_reason = 'score_zero'
                break
            pass_improved = False
            improved = False

            # A request-on repair has a specific intended recipient. Try that
            # assignment directly; when the requester already owns another
            # shift on the same date, evaluate the exchange as one atomic swap.
            directed_request_candidates = _request_on_repair_candidates(
                instances,
                state,
                manual_pairs,
                contract_by_physician,
                requests_by_physician_date,
            )
            for requested_physician_id, from_physician_id, instance_id in directed_request_candidates[:max_candidates_per_repair]:
                if improved:
                    break
                if runtime_exceeded():
                    mark_timeout('request_on_repair')
                    break
                candidates_considered_before_timeout += 1
                iterations_run += 1
                request_repair_attempts += 1
                phase_attempts['request_repair'] += 1
                result = try_reassign(
                    instance_id,
                    from_physician_id,
                    requested_physician_id,
                )
                if result is not None:
                    trial_scoring, trial_state = result
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        request_repair_improvements += 1
                        phase_improvements['request_repair'] += 1
                        pass_improved = True
                        improved = True
                        break

                requested_instance = instances_by_id[instance_id]
                owned_swap_candidates = [
                    owned_instance_id
                    for owned_instance_id, physician_ids in state.items()
                    if requested_physician_id in physician_ids
                    and owned_instance_id != instance_id
                    and (owned_instance_id, requested_physician_id) not in manual_pairs
                ]
                owned_swap_candidates.sort(
                    key=lambda owned_instance_id: (
                        instances_by_id[owned_instance_id].date != requested_instance.date,
                        instances_by_id[owned_instance_id].shift_template.night_shift
                        != requested_instance.shift_template.night_shift,
                        abs(
                            _shift_hours(instances_by_id[owned_instance_id])
                            - _shift_hours(requested_instance)
                        ),
                        abs(
                            (
                                instances_by_id[owned_instance_id].date
                                - requested_instance.date
                            ).days
                        ),
                        owned_instance_id,
                    )
                )
                for owned_instance_id in owned_swap_candidates:
                    candidates_considered_before_timeout += 1
                    iterations_run += 1
                    request_repair_attempts += 1
                    phase_attempts['request_repair'] += 1
                    result = try_swap(
                        instance_id,
                        from_physician_id,
                        owned_instance_id,
                        requested_physician_id,
                    )
                    if result is None:
                        continue
                    trial_scoring, trial_state = result
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        request_repair_improvements += 1
                        phase_improvements['request_repair'] += 1
                        pass_improved = True
                        improved = True
                        break

            request_candidates = _request_repair_candidates(
                instances,
                physicians,
                state,
                manual_pairs,
                contract_by_physician,
                requests_by_physician_date,
            )
            # Candidates are already ordered by descending request penalty so
            # FIXED requests are evaluated before lower-priority requests.
            for from_physician_id, instance_id in request_candidates[:max_candidates_per_repair]:
                if improved:
                    break
                if runtime_exceeded():
                    mark_timeout('request_repair')
                    break
                instance = instances_by_id[instance_id]
                current_for_request = _score_schedule(
                    instances,
                    physicians,
                    state,
                    targets,
                    contract_by_physician,
                    requests_by_physician_date,
                    eligible_facilities_by_physician,
                    minimum_rest_by_physician,
                    include_internal_night_heuristics=True,
                )
                ordered_recipients = random_tie_sorted(
                    physicians,
                    key=lambda physician: (
                        not bool(_requests_for_shift(requests_by_physician_date, physician.id, instance)),
                        _workload_rule_delta_for_candidate(
                            instances,
                            state,
                            instances_by_id,
                            physician.id,
                            instance,
                            targets[physician.id],
                        ),
                        _workload_candidate_score(
                            targets[physician.id],
                            current_for_request['physician_hours'][physician.id] + _shift_hours(instance),
                            current_for_request['physician_shifts'][physician.id] + 1,
                        ),
                    ),
                )
                for physician in ordered_recipients[:max_candidates_per_repair]:
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('request_repair')
                        break
                    if physician.id == from_physician_id:
                        continue
                    iterations_run += 1
                    request_repair_attempts += 1
                    phase_attempts['request_repair'] += 1
                    result = try_reassign(instance_id, from_physician_id, physician.id)
                    if result is None:
                        continue
                    trial_scoring, trial_state = result
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        request_repair_improvements += 1
                        phase_improvements['request_repair'] += 1
                        pass_improved = True
                        improved = True
                        break

            improved = False
            workload_search_improved = True
            workload_candidate_budget = max_candidates_per_repair
            while workload_search_improved and workload_candidate_budget > 0:
                if runtime_exceeded():
                    mark_timeout('workload_range_repair')
                    break
                workload_search_improved = False
                current_scoring = _score_schedule(
                    instances,
                    physicians,
                    state,
                    targets,
                    contract_by_physician,
                    requests_by_physician_date,
                    eligible_facilities_by_physician,
                    minimum_rest_by_physician,
                    include_internal_night_heuristics=True,
                )
                workload_candidates = _workload_repair_candidates(
                    instances,
                    state,
                    manual_pairs,
                    current_scoring,
                )
                workload_candidates = shuffle(workload_candidates)
                for high_physician_id, low_physician_id, instance_id in workload_candidates[:workload_candidate_budget]:
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('workload_range_repair')
                        break
                    if low_physician_id in state[instance_id]:
                        continue
                    iterations_run += 1
                    workload_candidate_budget -= 1
                    workload_candidate_moves_considered += 1
                    workload_transfer_attempts += 1
                    workload_repair_attempts += 1
                    phase_attempts['workload_range_repair'] += 1
                    result = try_reassign(instance_id, high_physician_id, low_physician_id)
                    if result is None:
                        continue
                    trial_scoring, trial_state = result
                    if has_hard_invalids(trial_scoring):
                        continue
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        workload_transfer_improvements += 1
                        workload_repair_improvements += 1
                        workload_moves_accepted += 1
                        phase_improvements['workload_range_repair'] += 1
                        pass_improved = True
                        improved = True
                        workload_search_improved = True
                        break
                if stopped_reason == 'runtime_limit' or workload_search_improved:
                    continue

                current_scoring = _score_schedule(
                    instances,
                    physicians,
                    state,
                    targets,
                    contract_by_physician,
                    requests_by_physician_date,
                    eligible_facilities_by_physician,
                    minimum_rest_by_physician,
                    include_internal_night_heuristics=True,
                )
                workload_swap_candidates = _workload_repair_swap_candidates(
                    instances,
                    state,
                    manual_pairs,
                    current_scoring,
                )
                workload_swap_candidates = shuffle(workload_swap_candidates)
                for high_physician_id, low_physician_id, high_instance_id, low_instance_id in workload_swap_candidates[:workload_candidate_budget]:
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('workload_range_repair')
                        break
                    iterations_run += 1
                    workload_candidate_budget -= 1
                    workload_candidate_swaps_considered += 1
                    workload_repair_attempts += 1
                    phase_attempts['workload_range_repair'] += 1
                    result = try_swap(
                        high_instance_id,
                        high_physician_id,
                        low_instance_id,
                        low_physician_id,
                    )
                    if result is None:
                        continue
                    trial_scoring, trial_state = result
                    if has_hard_invalids(trial_scoring):
                        continue
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        workload_repair_improvements += 1
                        workload_swaps_accepted += 1
                        phase_improvements['workload_range_repair'] += 1
                        pass_improved = True
                        improved = True
                        workload_search_improved = True
                        break

            improved = False

            if NIGHT_BLOCK_BUILDER_ENABLED:
                night_sources, night_counts = _night_fix_sources(
                    instances_by_id,
                    physicians,
                    state,
                    manual_pairs,
                    contract_by_physician,
                )
            else:
                night_sources, night_counts = [], {}
            low_night_physicians = [
                physician.id
                for physician in random_tie_sorted(
                    physicians,
                    key=lambda item: (
                        night_counts.get(item.id, 0),
                    ),
                )
            ]
            night_sources = shuffle(night_sources)
            for from_physician_id, instance_id in night_sources:
                if improved:
                    break
                if runtime_exceeded():
                    mark_timeout('night_minimum_repair')
                    break
                night_instance = instances_by_id[instance_id]
                ordered_night_recipients = random_tie_sorted(
                    low_night_physicians,
                    key=lambda physician_id: (
                        not _can_extend_night_block(
                            instances_by_id,
                            state,
                            contract_by_physician,
                            physician_id,
                            night_instance,
                        ),
                        night_counts.get(physician_id, 0),
                    ),
                )
                for to_physician_id in ordered_night_recipients:
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('night_minimum_repair')
                        break
                    iterations_run += 1
                    night_fix_attempts += 1
                    phase_attempts['night_minimum_repair'] += 1
                    result = try_reassign(instance_id, from_physician_id, to_physician_id)
                    if result is None:
                        continue
                    night_fix_valid_alternatives += 1
                    trial_scoring, trial_state = result
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        night_fix_improvements += 1
                        phase_improvements['night_minimum_repair'] += 1
                        pass_improved = True
                        improved = True
                        break

            if not improved and night_sources:
                non_night_pairs = [
                    (instance_id, physician_id)
                    for instance_id, physician_id in _optimizer_pairs(state, manual_pairs)
                    if not instances_by_id[instance_id].shift_template.night_shift
                ]
                non_night_pairs = shuffle(non_night_pairs)
                for from_physician_id, night_instance_id in night_sources:
                    if improved:
                        break
                    if runtime_exceeded():
                        mark_timeout('night_minimum_repair')
                        break
                    for non_night_instance_id, low_physician_id in non_night_pairs:
                        candidates_considered_before_timeout += 1
                        if runtime_exceeded():
                            mark_timeout('night_minimum_repair')
                            break
                        if low_physician_id == from_physician_id:
                            continue
                        if night_counts.get(low_physician_id, 0) >= night_counts.get(from_physician_id, 0):
                            continue
                        iterations_run += 1
                        night_fix_attempts += 1
                        phase_attempts['night_minimum_repair'] += 1
                        night_instance = instances_by_id[night_instance_id]
                        non_night_instance = instances_by_id[non_night_instance_id]
                        trial_state = _copy_state(state)
                        _replace_in_state(
                            trial_state,
                            night_instance_id,
                            from_physician_id,
                            low_physician_id,
                        )
                        _replace_in_state(
                            trial_state,
                            non_night_instance_id,
                            low_physician_id,
                            from_physician_id,
                        )
                        if not _can_assign_in_state(
                            trial_state,
                            instances_by_id,
                            night_instance,
                            low_physician_id,
                            eligible_facilities_by_physician,
                            minimum_rest_by_physician,
                            exclude_instance_id=night_instance_id,
                        ):
                            continue
                        if not _can_assign_in_state(
                            trial_state,
                            instances_by_id,
                            non_night_instance,
                            from_physician_id,
                            eligible_facilities_by_physician,
                            minimum_rest_by_physician,
                            exclude_instance_id=non_night_instance_id,
                        ):
                            continue
                        night_fix_valid_alternatives += 1
                        trial_scoring = _score_schedule(
                            instances,
                            physicians,
                            trial_state,
                            targets,
                            contract_by_physician,
                            requests_by_physician_date,
                            eligible_facilities_by_physician,
                            minimum_rest_by_physician,
                            include_internal_night_heuristics=True,
                        )
                        if is_optimization_improvement(trial_scoring):
                            state = trial_state
                            final_score = trial_scoring['score']
                            improvement_count += 1
                            night_fix_improvements += 1
                            phase_improvements['night_minimum_repair'] += 1
                            pass_improved = True
                            improved = True
                            break

            improved = False

            current_scoring = _score_schedule(
                instances,
                physicians,
                state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            )
            low_workload_physicians = [
                physician_id
                for _delta, physician_id in random_tie_sorted(
                    _physician_workload_rows(physician_ids, current_scoring, targets),
                    key=lambda row: row[0],
                )
            ]
            recovery_conflict_pairs = (
                shuffle(_night_recovery_conflict_pairs(
                    instances,
                    physicians,
                    state,
                    manual_pairs,
                    contract_by_physician,
                ))
                if NIGHT_BLOCK_BUILDER_ENABLED
                else []
            )
            for from_physician_id, instance_id in recovery_conflict_pairs:
                if improved:
                    break
                if runtime_exceeded():
                    mark_timeout('post_night_recovery_repair')
                    break
                for to_physician_id in low_workload_physicians:
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('post_night_recovery_repair')
                        break
                    iterations_run += 1
                    night_fix_attempts += 1
                    post_night_recovery_repair_attempts += 1
                    phase_attempts['post_night_recovery_repair'] += 1
                    result = try_reassign(instance_id, from_physician_id, to_physician_id)
                    if result is None:
                        continue
                    night_fix_valid_alternatives += 1
                    trial_scoring, trial_state = result
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        night_fix_improvements += 1
                        post_night_recovery_repair_improvements += 1
                        phase_improvements['post_night_recovery_repair'] += 1
                        pass_improved = True
                        improved = True
                        break

            improved = False

            current_scoring = _score_schedule(
                instances,
                physicians,
                state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            )
            low_workload_physicians = [
                physician_id
                for _delta, physician_id in random_tie_sorted(
                    _physician_workload_rows(physician_ids, current_scoring, targets),
                    key=lambda row: row[0],
                )
            ]
            same_shift_candidates = shuffle(_same_shift_break_candidates(
                instances,
                physicians,
                state,
                manual_pairs,
                contract_by_physician,
            ))
            same_shift_started = runtime_seconds_elapsed()
            same_shift_deadline = (same_shift_started + 3 if start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE
                                   else runtime_limit_seconds)
            for from_physician_id, instance_id in same_shift_candidates:
                if improved or runtime_seconds_elapsed() >= same_shift_deadline:
                    break
                if runtime_exceeded():
                    mark_timeout('same_shift_repair')
                    break
                for to_physician_id in low_workload_physicians:
                    if runtime_seconds_elapsed() >= same_shift_deadline:
                        break
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('same_shift_repair')
                        break
                    iterations_run += 1
                    same_shift_break_attempts += 1
                    phase_attempts['same_shift_repair'] += 1
                    result = try_reassign(instance_id, from_physician_id, to_physician_id)
                    if result is None:
                        continue
                    same_shift_fix_valid_alternatives += 1
                    trial_scoring, trial_state = result
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        same_shift_break_improvements += 1
                        phase_improvements['same_shift_repair'] += 1
                        pass_improved = True
                        improved = True
                        break

            phase_runtime_seconds['same_shift_repair'] += runtime_seconds_elapsed() - same_shift_started
            improved = False

            current_scoring = _score_schedule(
                instances,
                physicians,
                state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            )
            low_workload_physicians = [
                physician_id
                for _delta, physician_id in random_tie_sorted(
                    _physician_workload_rows(physician_ids, current_scoring, targets),
                    key=lambda row: row[0],
                )
            ]
            consecutive_day_candidates = shuffle(_consecutive_day_break_candidates(
                state,
                instances_by_id,
                manual_pairs,
                contract_by_physician,
            ))
            consecutive_started = runtime_seconds_elapsed()
            consecutive_deadline = (consecutive_started + 3 if start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE
                                    else runtime_limit_seconds)
            for from_physician_id, instance_id in consecutive_day_candidates:
                if improved or runtime_seconds_elapsed() >= consecutive_deadline:
                    break
                if runtime_exceeded():
                    mark_timeout('consecutive_day_repair')
                    break
                for to_physician_id in low_workload_physicians:
                    if runtime_seconds_elapsed() >= consecutive_deadline:
                        break
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('consecutive_day_repair')
                        break
                    iterations_run += 1
                    consecutive_day_break_attempts += 1
                    phase_attempts['consecutive_day_repair'] += 1
                    result = try_reassign(instance_id, from_physician_id, to_physician_id)
                    if result is None:
                        continue
                    trial_scoring, trial_state = result
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        consecutive_day_break_improvements += 1
                        phase_improvements['consecutive_day_repair'] += 1
                        pass_improved = True
                        improved = True
                        break

            improved = False

            phase_runtime_seconds['consecutive_day_repair'] += runtime_seconds_elapsed() - consecutive_started
            pairs = _optimizer_pairs(state, manual_pairs)
            pairs = shuffle(pairs)
            swap_attempts_this_pass = 0
            for left_index, (left_instance_id, left_physician_id) in enumerate(pairs):
                if runtime_exceeded():
                    mark_timeout('general_hill_climb_swaps')
                    break
                if swap_attempts_this_pass >= max_swap_attempts_per_pass:
                    break
                for right_instance_id, right_physician_id in pairs[left_index + 1:]:
                    candidates_considered_before_timeout += 1
                    if runtime_exceeded():
                        mark_timeout('general_hill_climb_swaps')
                        break
                    if swap_attempts_this_pass >= max_swap_attempts_per_pass:
                        break
                    if left_instance_id == right_instance_id:
                        continue
                    if left_physician_id == right_physician_id:
                        continue
                    iterations_run += 1
                    swap_attempts_this_pass += 1
                    swap_attempts += 1
                    general_swap_attempts += 1
                    phase_attempts['general_hill_climb_swaps'] += 1
                    left_instance = instances_by_id[left_instance_id]
                    right_instance = instances_by_id[right_instance_id]
                    trial_state = _copy_state(state)
                    _replace_in_state(
                        trial_state,
                        left_instance_id,
                        left_physician_id,
                        right_physician_id,
                    )
                    _replace_in_state(
                        trial_state,
                        right_instance_id,
                        right_physician_id,
                        left_physician_id,
                    )
                    if not _can_assign_in_state(
                        trial_state,
                        instances_by_id,
                        left_instance,
                        right_physician_id,
                        eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                        exclude_instance_id=left_instance_id,
                    ):
                        continue
                    if not _can_assign_in_state(
                        trial_state,
                        instances_by_id,
                        right_instance,
                        left_physician_id,
                        eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                        exclude_instance_id=right_instance_id,
                    ):
                        continue
                    trial_scoring = _score_schedule(
                        instances,
                        physicians,
                        trial_state,
                        targets,
                        contract_by_physician,
                        requests_by_physician_date,
                        eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                        include_internal_night_heuristics=True,
                    )
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        swap_improvements += 1
                        general_swap_improvements += 1
                        phase_improvements['general_hill_climb_swaps'] += 1
                        pass_improved = True
                        improved = True
                        break
                if improved:
                    break
            if stopped_reason == 'runtime_limit':
                break

            if not pass_improved and not improved:
                stopped_reason = 'no_improvement'
                break

        if phase_passes_run >= max_passes and stopped_reason == 'no_improvement' and final_score > Decimal('0'):
            stopped_reason = 'max_phase_passes'

        current_scoring = _score_schedule(
            instances,
            physicians,
            state,
            targets,
            contract_by_physician,
            requests_by_physician_date,
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
            include_internal_night_heuristics=True,
        )
        final_score = current_scoring['score']

        def repair_rejection_state(physician_id):
            return {
                'physician_id': physician_id,
                'physician': _physician_display_name(physicians_by_id[physician_id]),
                'candidate_nights_considered': 0,
                'valid_candidates_found': 0,
                'best_rejected_move_score_delta': None,
                'rejection_categories': {
                    'facility_ineligible': 0,
                    'overlap': 0,
                    'rest': 0,
                    'recovery': 0,
                    'max_consecutive_nights': 0,
                    'same_shift': 0,
                    'worsened_total_score': 0,
                },
            }

        def add_rejection(debug_row, category, delta=None):
            debug_row['rejection_categories'][category] += 1
            if delta is not None:
                current_best = debug_row['best_rejected_move_score_delta']
                if current_best is None or delta < current_best:
                    debug_row['best_rejected_move_score_delta'] = float(delta)

        def assignment_rejection_category(trial_state, instance, physician_id, exclude_instance_id):
            if not _is_instance_eligible(instance, physician_id, eligible_facilities_by_physician):
                return 'facility_ineligible'
            intervals = _intervals_for_physician(
                trial_state,
                instances_by_id,
                physician_id,
                exclude_instance_id=exclude_instance_id,
                minimum_rest_hours=minimum_rest_by_physician[physician_id],
            )
            if _overlaps(instance, intervals):
                return 'overlap'
            return None

        def night_rule_rejection_category(trial_state, physician_ids_to_check):
            trial_report = _night_violation_report(
                instances,
                physicians,
                trial_state,
                contract_by_physician,
            )
            for violation in trial_report['night_violations']:
                if violation['physician_id'] not in physician_ids_to_check:
                    continue
                if violation['violation_type'] == 'MAX_CONSECUTIVE_NIGHTS':
                    return 'max_consecutive_nights'
            return None

        def score_repair_trial(trial_state, checked_physician_ids, current_same_shift_score, debug_row):
            category = night_rule_rejection_category(trial_state, checked_physician_ids)
            if category is not None:
                add_rejection(debug_row, category)
                return None
            trial_scoring = _score_schedule(
                instances,
                physicians,
                trial_state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            )
            validation = trial_scoring['validation']
            if validation['final_overlap_violations']:
                add_rejection(debug_row, 'overlap')
                return None
            if trial_scoring['breakdown']['same_shift_score'] > current_same_shift_score:
                add_rejection(debug_row, 'same_shift')
                return None
            debug_row['valid_candidates_found'] += 1
            delta = trial_scoring['score'] - final_score
            if delta >= 0:
                add_rejection(debug_row, 'worsened_total_score', delta=delta)
                return None
            return trial_scoring, trial_state

        if NIGHT_BLOCK_BUILDER_ENABLED:
            repair_status = _night_minimum_status(
                instances,
                physicians,
                state,
                contract_by_physician,
            )
            under_rows = shuffle(repair_status['physicians_under_night_minimum'])
        else:
            under_rows = []
        for under_row in under_rows:
            if runtime_exceeded():
                mark_timeout('night_minimum_repair_debug')
                break
            to_physician_id = under_row['physician_id']
            debug_row = repair_rejection_state(to_physician_id)
            current_scoring = _score_schedule(
                instances,
                physicians,
                state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                include_internal_night_heuristics=True,
            )
            current_same_shift_score = current_scoring['breakdown']['same_shift_score']
            current_minimum_status = _night_minimum_status(
                instances,
                physicians,
                state,
                contract_by_physician,
            )
            current_under_ids = {
                row['physician_id']
                for row in current_minimum_status['physicians_under_night_minimum']
            }
            night_counts = {
                item['physician_id']: item['night_shifts']
                for item in _night_violation_report(
                    instances,
                    physicians,
                    state,
                    contract_by_physician,
                )['night_shifts_by_physician']
            }
            donor_night_pairs = [
                (night_counts.get(physician_id, 0), instance_id, physician_id)
                for instance_id, physician_id in _optimizer_pairs(state, manual_pairs)
                if physician_id != to_physician_id
                and physician_id not in current_under_ids
                and instances_by_id[instance_id].shift_template.night_shift
                and night_counts.get(physician_id, 0) > night_counts.get(to_physician_id, 0)
            ]
            donor_night_pairs = random_tie_sorted(
                donor_night_pairs,
                key=lambda item: (-item[0], item[1]),
            )

            repaired = False
            for _night_count, night_instance_id, donor_physician_id in donor_night_pairs:
                candidates_considered_before_timeout += 1
                if runtime_exceeded():
                    mark_timeout('night_minimum_repair_debug')
                    break
                night_minimum_fix_attempts += 1
                night_minimum_direct_reassignment_attempts += 1
                phase_attempts['night_minimum_repair'] += 1
                debug_row['candidate_nights_considered'] += 1
                trial_state = _copy_state(state)
                _replace_in_state(
                    trial_state,
                    night_instance_id,
                    donor_physician_id,
                    to_physician_id,
                )
                night_instance = instances_by_id[night_instance_id]
                category = assignment_rejection_category(
                    trial_state,
                    night_instance,
                    to_physician_id,
                    night_instance_id,
                )
                if category is not None:
                    add_rejection(debug_row, category)
                    continue
                result = score_repair_trial(
                    trial_state,
                    {to_physician_id, donor_physician_id},
                    current_same_shift_score,
                    debug_row,
                )
                if result is None:
                    continue
                night_minimum_fix_valid_alternatives += 1
                trial_scoring, trial_state = result
                state = trial_state
                final_score = trial_scoring['score']
                improvement_count += 1
                night_minimum_fix_improvements += 1
                night_minimum_direct_reassignment_successes += 1
                phase_improvements['night_minimum_repair'] += 1
                repaired = True
                break

            if not repaired:
                non_night_pairs = [
                    (instance_id, physician_id)
                    for instance_id, physician_id in _optimizer_pairs(state, manual_pairs)
                    if physician_id == to_physician_id
                    and not instances_by_id[instance_id].shift_template.night_shift
                ]
                non_night_pairs = shuffle(non_night_pairs)
                for non_night_instance_id, under_physician_id in non_night_pairs:
                    if repaired:
                        break
                    if runtime_exceeded():
                        mark_timeout('night_minimum_repair_debug')
                        break
                    for _night_count, night_instance_id, donor_physician_id in donor_night_pairs:
                        candidates_considered_before_timeout += 1
                        if runtime_exceeded():
                            mark_timeout('night_minimum_repair_debug')
                            break
                        night_minimum_fix_attempts += 1
                        night_minimum_swap_attempts += 1
                        phase_attempts['night_minimum_repair'] += 1
                        debug_row['candidate_nights_considered'] += 1
                        trial_state = _copy_state(state)
                        _replace_in_state(
                            trial_state,
                            night_instance_id,
                            donor_physician_id,
                            under_physician_id,
                        )
                        _replace_in_state(
                            trial_state,
                            non_night_instance_id,
                            under_physician_id,
                            donor_physician_id,
                        )
                        night_instance = instances_by_id[night_instance_id]
                        non_night_instance = instances_by_id[non_night_instance_id]
                        category = assignment_rejection_category(
                            trial_state,
                            night_instance,
                            under_physician_id,
                            night_instance_id,
                        )
                        if category is not None:
                            add_rejection(debug_row, category)
                            continue
                        category = assignment_rejection_category(
                            trial_state,
                            non_night_instance,
                            donor_physician_id,
                            non_night_instance_id,
                        )
                        if category is not None:
                            add_rejection(debug_row, category)
                            continue
                        result = score_repair_trial(
                            trial_state,
                            {under_physician_id, donor_physician_id},
                            current_same_shift_score,
                            debug_row,
                        )
                        if result is None:
                            continue
                        night_minimum_fix_valid_alternatives += 1
                        trial_scoring, trial_state = result
                        state = trial_state
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        night_minimum_fix_improvements += 1
                        night_minimum_swap_successes += 1
                        phase_improvements['night_minimum_repair'] += 1
                        repaired = True
                        break

            if not repaired:
                debug_row['reason'] = (
                    'No legal improving direct reassignment or swap was found for this physician.'
                )
                night_minimum_repair_debug.append(debug_row)

        plateau_scoring = _score_schedule(
            instances,
            physicians,
            state,
            targets,
            contract_by_physician,
            requests_by_physician_date,
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
        )
        final_score = plateau_scoring['score']
        score_before_final_plateau_repair = float(final_score)

        def try_final_plateau_reassign(
            instance_id, from_physician_id, to_physician_id, *, require_diagnostics=False,
        ):
            nonlocal reassignment_candidates_rejected_incrementally
            nonlocal reassignment_candidates_full_score_verified
            if (
                to_physician_id == from_physician_id
                or (instance_id, from_physician_id) in manual_pairs
                or to_physician_id in state[instance_id]
            ):
                return None
            instance = instances_by_id[instance_id]
            trial_state = _copy_state(state)
            _replace_in_state(
                trial_state, instance_id, from_physician_id, to_physician_id,
            )
            if not _can_assign_in_state(
                trial_state,
                instances_by_id,
                instance,
                to_physician_id,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
                exclude_instance_id=instance_id,
            ):
                return None
            incremental_delta = _selected_physician_score_delta(
                instances,
                physicians,
                state,
                trial_state,
                {from_physician_id, to_physician_id},
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
            )
            if incremental_delta >= 0 and not require_diagnostics:
                reassignment_candidates_rejected_incrementally += 1
                return None
            reassignment_candidates_full_score_verified += 1
            trial_scoring = _score_schedule(
                instances,
                physicians,
                trial_state,
                targets,
                contract_by_physician,
                requests_by_physician_date,
                eligible_facilities_by_physician,
                minimum_rest_by_physician,
            )
            if has_hard_invalids(trial_scoring):
                return None
            return trial_scoring, trial_state

        plateau_candidate_limit = max_candidates_per_repair * 2
        plateau_improved = False
        violating_workload_ids = set()
        targeted_pairs = []

        # The ordinary workload repair starts with physicians above maximum.  A
        # reduced-contract schedule can instead have a large below-minimum
        # penalty while every current owner is inside range.  Mirror the
        # lightweight feasibility diagnostic's individual-shift neighborhood:
        # inspect legal unlocked transfers for the worst under-minimum physician
        # first, but use the complete official score as the acceptance rule.
        minimum_repair_attempt_limit = min(
            2000, max(500, plateau_candidate_limit * 10),
        )

        def workload_row_by_physician(scoring):
            return {
                row['physician_id']: row
                for row in scoring.get('workload_score_rows', [])
            }

        def workload_contribution(row):
            if row is None:
                return Decimal('0')
            return Decimal(str(
                row.get('score_contribution_exact', row.get('score_contribution', 0))
            ))

        def night_maximum_penalty(scoring, physician_id):
            return sum(
                Decimal(str(row.get('penalty', 0)))
                for row in scoring.get('night_violations', [])
                if row.get('physician_id') == physician_id
                and row.get('violation_type') == 'NIGHT_OVER_MAXIMUM'
            )

        def record_minimum_rejection(reason, physician_name):
            workload_minimum_repair_rejected_reasons[reason] += 1
            if 'turner' in (physician_name or '').lower():
                workload_minimum_repair_turner_summary['rejected_reasons'][reason] += 1

        minimum_repair_exhausted = False
        while (
            not runtime_exceeded()
            and workload_minimum_repair_candidates_considered < minimum_repair_attempt_limit
        ):
            current_rows = workload_row_by_physician(plateau_scoring)
            under_rows = sorted(
                [
                    row for row in current_rows.values()
                    if row.get('deviation_direction') == 'below_minimum'
                ],
                key=lambda row: (
                    -workload_contribution(row),
                    -Decimal(str(row.get('deviation', 0))),
                    row['physician_id'],
                ),
            )
            if not under_rows or final_score <= 0:
                break
            accepted_in_round = False
            for under_row in under_rows:
                if runtime_exceeded():
                    break
                to_physician_id = under_row['physician_id']
                physician = next(
                    item for item in physicians if item.id == to_physician_id
                )
                physician_name = _physician_display_name(physician)
                workload_minimum_repair_physicians_considered += 1
                if 'turner' in physician_name.lower():
                    workload_minimum_repair_turner_summary['physicians'].append({
                        'physician_id': to_physician_id,
                        'physician': physician_name,
                        'assigned_hours': under_row.get('assigned_hours'),
                        'allowed_min': under_row.get('allowed_min'),
                        'allowed_max': under_row.get('allowed_max'),
                        'workload_score_contribution': float(workload_contribution(under_row)),
                    })
                deficit = Decimal(str(under_row.get('deviation', 0)))
                ordered_instances = sorted(
                    instances,
                    key=lambda item: (
                        abs(_shift_hours(item) - deficit),
                        item.date,
                        item.start_datetime,
                        item.id,
                    ),
                )
                for instance in ordered_instances:
                    if (
                        runtime_exceeded()
                        or workload_minimum_repair_candidates_considered
                        >= minimum_repair_attempt_limit
                    ):
                        break
                    if to_physician_id in state[instance.id]:
                        record_minimum_rejection('already_assigned', physician_name)
                        continue
                    if instance.id in source_locked_open_ids:
                        record_minimum_rejection('locked_assignment', physician_name)
                        continue
                    if not _is_instance_eligible(
                        instance, to_physician_id, eligible_facilities_by_physician,
                    ):
                        record_minimum_rejection('facility_ineligible', physician_name)
                        continue
                    matching_requests = _requests_for_shift(
                        requests_by_physician_date, to_physician_id, instance,
                    )
                    if any(
                        request.request_type in {
                            ScheduleRequest.RequestType.DAY_OFF,
                            ScheduleRequest.RequestType.SHIFT_OFF,
                        }
                        for request in matching_requests
                    ):
                        record_minimum_rejection('request_conflict', physician_name)
                        continue

                    movable_owners = [
                        owner_id for owner_id in state[instance.id]
                        if (instance.id, owner_id) not in manual_pairs
                    ]
                    if not movable_owners:
                        record_minimum_rejection('locked_assignment', physician_name)
                        continue
                    # Prefer an owner whose current workload penalty can absorb
                    # the transfer, while still allowing full-score evaluation
                    # to make the final decision.
                    movable_owners.sort(key=lambda owner_id: (
                        0 if current_rows.get(owner_id, {}).get('deviation_direction') == 'above_maximum' else 1,
                        -workload_contribution(current_rows.get(owner_id)),
                        owner_id,
                    ))
                    for from_physician_id in movable_owners:
                        if (
                            runtime_exceeded()
                            or workload_minimum_repair_candidates_considered
                            >= minimum_repair_attempt_limit
                        ):
                            break
                        workload_minimum_repair_candidates_considered += 1
                        workload_candidate_moves_considered += 1
                        phase_attempts['workload_minimum_repair'] += 1
                        if 'turner' in physician_name.lower():
                            workload_minimum_repair_turner_summary['candidates_considered'] += 1
                        result = try_final_plateau_reassign(
                            instance.id, from_physician_id, to_physician_id,
                            require_diagnostics=True,
                        )
                        if result is None:
                            # Facility was checked above, so the remaining shared
                            # assignment guard is overlap/rest (or an invalid
                            # source state). Keep the diagnostic reason explicit.
                            trial_intervals = [
                                (
                                    instances_by_id[assigned_id].start_datetime,
                                    instances_by_id[assigned_id].end_datetime,
                                    _required_rest_hours_after(
                                        minimum_rest_by_physician[to_physician_id],
                                        instances_by_id[assigned_id],
                                    ),
                                )
                                for assigned_id, assigned_physician_ids in state.items()
                                for assigned_physician_id in assigned_physician_ids
                                if assigned_physician_id == to_physician_id
                                and assigned_id != instance.id
                            ]
                            reason = (
                                'overlap' if _overlaps(instance, trial_intervals)
                                else 'illegal_or_locked_move'
                            )
                            record_minimum_rejection(reason, physician_name)
                            continue
                        trial_scoring, trial_state = result
                        trial_rows = workload_row_by_physician(trial_scoring)
                        trial_receiver = trial_rows.get(to_physician_id)
                        if trial_receiver and trial_receiver.get('deviation_direction') == 'above_maximum':
                            record_minimum_rejection('would_exceed_max_workload', physician_name)
                            continue
                        if (
                            instance.shift_template.night_shift
                            and night_maximum_penalty(trial_scoring, to_physician_id)
                            > night_maximum_penalty(plateau_scoring, to_physician_id)
                        ):
                            record_minimum_rejection('night_maximum', physician_name)
                            continue

                        recipient_gain = (
                            workload_contribution(current_rows.get(to_physician_id))
                            - workload_contribution(trial_rows.get(to_physician_id))
                        )
                        donor_loss = (
                            workload_contribution(trial_rows.get(from_physician_id))
                            - workload_contribution(current_rows.get(from_physician_id))
                        )
                        donor_remains_in_range = (
                            trial_rows.get(from_physician_id, {}).get('deviation_direction')
                            == 'inside_range'
                        )
                        if not donor_remains_in_range and donor_loss >= recipient_gain:
                            record_minimum_rejection('donor_workload_tradeoff', physician_name)
                            continue
                        delta = trial_scoring['score'] - final_score
                        if (
                            workload_minimum_repair_best_delta is None
                            or delta < workload_minimum_repair_best_delta
                        ):
                            workload_minimum_repair_best_delta = delta
                        if delta >= 0:
                            record_minimum_rejection('would_not_lower_total_score', physician_name)
                            continue

                        score_before_move = final_score
                        state = trial_state
                        plateau_scoring = trial_scoring
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        workload_minimum_repair_accepts += 1
                        workload_moves_accepted += 1
                        phase_improvements['workload_minimum_repair'] += 1
                        plateau_improved = True
                        accepted_in_round = True
                        if 'turner' in physician_name.lower():
                            workload_minimum_repair_turner_summary['accepts'].append({
                                'shift_instance_id': instance.id,
                                'from_physician_id': from_physician_id,
                                'to_physician_id': to_physician_id,
                                'hours': float(_shift_hours(instance)),
                                'score_before': float(score_before_move),
                                'score_after': float(final_score),
                                'score_delta': float(delta),
                            })
                        break
                    if accepted_in_round:
                        break
                if accepted_in_round:
                    break
            if not accepted_in_round:
                minimum_repair_exhausted = True
                break

        weekend_had_targets = False
        if not runtime_exceeded():
            final_plateau_repair_reason = 'no_improving_candidate'
            workload_rows = plateau_scoring.get('workload_score_rows', [])
            over_max_physicians_considered = [
                {
                    'physician_id': row['physician_id'],
                    'physician': row.get('physician'),
                    'assigned_hours': row.get('assigned_hours'),
                    'assigned_shifts': row.get('assigned_shifts'),
                    'allowed_max': row.get('allowed_max'),
                    'allowed_units': row.get('allowed_units'),
                    'deviation': row.get('deviation'),
                }
                for row in workload_rows
                if row.get('deviation_direction') == 'above_maximum'
            ]
            violating_workload_ids = {
                row['physician_id']
                for row in workload_rows
                if row.get('deviation_direction') in {'above_maximum', 'below_minimum'}
            }
            workload_candidates = [
                (instance_id, from_physician_id, to_physician_id)
                for from_physician_id, to_physician_id, instance_id
                in _workload_repair_candidates(
                    instances, state, manual_pairs, plateau_scoring,
                )
            ]
            below_minimum_ids = {
                row['physician_id'] for row in workload_rows
                if row.get('deviation_direction') == 'below_minimum'
            }
            for instance_id, from_physician_id in _optimizer_pairs(state, manual_pairs):
                for to_physician_id in below_minimum_ids:
                    workload_candidates.append(
                        (instance_id, from_physician_id, to_physician_id)
                    )
            workload_candidates = list(dict.fromkeys(workload_candidates))
            for instance_id, from_physician_id, to_physician_id in workload_candidates[:plateau_candidate_limit]:
                if runtime_exceeded():
                    mark_timeout('final_plateau_repair')
                    final_plateau_repair_reason = 'runtime_limit'
                    break
                final_plateau_repair_attempts += 1
                workload_micro_repairs_attempted += 1
                workload_candidate_moves_considered += 1
                phase_attempts['final_plateau_repair'] += 1
                result = try_final_plateau_reassign(
                    instance_id, from_physician_id, to_physician_id,
                )
                if result is None:
                    workload_micro_repair_best_rejected_reason = (
                        workload_micro_repair_best_rejected_reason or 'illegal_or_locked_move'
                    )
                    continue
                trial_scoring, trial_state = result
                delta = trial_scoring['score'] - final_score
                if workload_micro_repair_best_delta is None or delta < workload_micro_repair_best_delta:
                    workload_micro_repair_best_delta = delta
                if delta < 0:
                    score_before_move = final_score
                    workload_before_move = plateau_scoring['breakdown']['workload_score']
                    state = trial_state
                    plateau_scoring = trial_scoring
                    final_score = trial_scoring['score']
                    improvement_count += 1
                    final_plateau_repair_accepts += 1
                    workload_micro_repairs_accepted += 1
                    phase_improvements['final_plateau_repair'] += 1
                    plateau_improved = True
                    final_plateau_repair_reason = 'improved'
                    workload_micro_repair_accepted_details.append({
                        'action': 'move',
                        'shift_instance_id': instance_id,
                        'from_physician_id': from_physician_id,
                        'to_physician_id': to_physician_id,
                        'score_before': float(score_before_move),
                        'score_after': float(final_score),
                        'score_delta': float(delta),
                        'workload_score_delta': float(
                            trial_scoring['breakdown']['workload_score'] - workload_before_move
                        ),
                    })
                else:
                    workload_micro_repair_best_rejected_reason = 'would_not_lower_total_score'

            workload_swap_limit = plateau_candidate_limit * 10
            for (
                over_physician_id, receiver_physician_id,
                over_instance_id, receiver_instance_id,
            ) in _workload_repair_swap_candidates(
                instances, state, manual_pairs, plateau_scoring,
            )[:workload_swap_limit]:
                if runtime_exceeded():
                    mark_timeout('final_plateau_repair')
                    final_plateau_repair_reason = 'runtime_limit'
                    break
                workload_candidate_swaps_considered += 1
                workload_micro_repairs_attempted += 1
                pairwise_swaps_attempted += 1
                final_plateau_repair_attempts += 1
                phase_attempts['final_plateau_repair'] += 1
                result = evaluate_plateau_pairwise_swap(
                    instances=instances, physicians=physicians, state=state,
                    instances_by_id=instances_by_id, manual_pairs=manual_pairs,
                    locked_open_instance_ids=set(source_locked_open_ids), targets=targets,
                    contract_by_physician=contract_by_physician,
                    requests_by_physician_date=requests_by_physician_date,
                    eligible_facilities_by_physician=eligible_facilities_by_physician,
                    minimum_rest_by_physician=minimum_rest_by_physician,
                    current_score=final_score, left_instance_id=over_instance_id,
                    left_physician_id=over_physician_id,
                    right_instance_id=receiver_instance_id,
                    right_physician_id=receiver_physician_id,
                )
                if not result['legal']:
                    workload_micro_repair_best_rejected_reason = result['reason']
                    continue
                delta = result['score_delta']
                if best_pairwise_swap_delta is None or delta < best_pairwise_swap_delta:
                    best_pairwise_swap_delta = delta
                if workload_micro_repair_best_delta is None or delta < workload_micro_repair_best_delta:
                    workload_micro_repair_best_delta = delta
                if not result['improving']:
                    workload_micro_repair_best_rejected_reason = (
                        'would_worsen_total_score' if delta > 0 else 'would_not_lower_total_score'
                    )
                    continue
                score_before_swap = final_score
                workload_before_swap = plateau_scoring['breakdown']['workload_score']
                state = result['state']
                plateau_scoring = result['scoring']
                final_score = result['scoring']['score']
                improvement_count += 1
                final_plateau_repair_accepts += 1
                workload_micro_repairs_accepted += 1
                pairwise_swaps_accepted += 1
                phase_improvements['final_plateau_repair'] += 1
                plateau_improved = True
                final_plateau_repair_reason = 'improved'
                detail = {
                    'action': 'swap',
                    'left_shift_instance_id': over_instance_id,
                    'left_physician_id': over_physician_id,
                    'right_shift_instance_id': receiver_instance_id,
                    'right_physician_id': receiver_physician_id,
                    'score_before': float(score_before_swap),
                    'score_after': float(final_score),
                    'score_delta': float(delta),
                    'workload_score_delta': float(
                        result['scoring']['breakdown']['workload_score'] - workload_before_swap
                    ),
                }
                workload_micro_repair_accepted_details.append(detail)
                accepted_pairwise_swap_details.append(detail)
                break

        # Weekend-only plateaus previously fell through this phase because its
        # target set contained only workload and night violations.  Search the
        # assignments named by the authoritative weekend report and rescan
        # after every accepted swap.  Candidate ordering favors moves that join
        # another configured weekend-designated assignment, but the complete
        # official score remains the acceptance rule.  No weekday is assumed
        # to be a weekend here; Shift Builder's per-template selections decide.
        if not runtime_exceeded():
            weekend_attempt_limit = min(
                12000, max(4000, plateau_candidate_limit * 60),
            )
            weekend_round_limit = 12

            weekend_date_counts_by_physician = {}

            def assigned_weekend_dates(physician_id, exclude_instance_id=None):
                date_counts = weekend_date_counts_by_physician.get(
                    physician_id, Counter(),
                )
                excluded_date = None
                if exclude_instance_id is not None:
                    excluded_instance = instances_by_id[exclude_instance_id]
                    if (
                        physician_id in state.get(exclude_instance_id, ())
                        and _is_weekend_designated(excluded_instance)
                    ):
                        excluded_date = excluded_instance.date
                return {
                    day
                    for day, count in date_counts.items()
                    if count - int(day == excluded_date) > 0
                }

            def joins_configured_weekend(day, existing_days):
                if any(abs((day - other_day).days) == 1 for other_day in existing_days):
                    return True
                day_week = _weekend_anchor(day)
                return any(
                    abs((day_week - (
                        _weekend_anchor(other_day)
                    )).days) == 7
                    for other_day in existing_days
                )

            while (
                not runtime_exceeded()
                and weekend_repair_rescan_rounds < weekend_round_limit
                and weekend_repairs_attempted < weekend_attempt_limit
            ):
                weekend_report = _weekend_volume_report(
                    instances, physicians, state, contract_by_physician,
                    details=True,
                )
                anchor_targets = []
                seen_anchors = set()
                for violation in sorted(
                    weekend_report.get('violations', ()),
                    key=lambda row: -Decimal(str(row.get('penalty', 0))),
                ):
                    physician_id = violation.get('physician_id')
                    violation_type = violation.get('violation_type') or ''
                    for instance_id in violation.get('shift_instance_ids') or ():
                        anchor = (instance_id, physician_id, violation_type)
                        if (
                            physician_id in state.get(instance_id, ())
                            and (instance_id, physician_id) not in manual_pairs
                            and anchor not in seen_anchors
                        ):
                            seen_anchors.add(anchor)
                            anchor_targets.append(anchor)
                if not anchor_targets:
                    break
                weekend_had_targets = True
                weekend_repair_rescan_rounds += 1
                movable_pairs = _optimizer_pairs(state, manual_pairs)
                movable_by_physician = defaultdict(list)
                for pair in movable_pairs:
                    movable_by_physician[pair[1]].append(pair)
                weekend_date_counts_by_physician = defaultdict(Counter)
                for assigned_instance_id, assigned_physician_ids in state.items():
                    assigned_instance = instances_by_id[assigned_instance_id]
                    if not _is_weekend_designated(assigned_instance):
                        continue
                    for assigned_physician_id in assigned_physician_ids:
                        weekend_date_counts_by_physician[
                            assigned_physician_id
                        ][assigned_instance.date] += 1

                # For minimum-block and Friday-before-weekend violations, the
                # isolated assignment is an anchor that should normally stay
                # in place. Exchange one of that physician's other assignments
                # for an adjacent configured-weekend shift. Moving the anchor
                # itself simply recreates a one-day block elsewhere.
                weekend_sources = []
                for anchor_instance_id, physician_id, violation_type in anchor_targets:
                    if runtime_exceeded():
                        mark_timeout('final_plateau_repair')
                        final_plateau_repair_reason = 'runtime_limit'
                        break
                    anchor_pair = (anchor_instance_id, physician_id)
                    support_pairs = [
                        pair for pair in movable_by_physician[physician_id]
                        if pair != anchor_pair
                    ]
                    support_pairs.sort(key=lambda pair: (
                        0 if not _is_weekend_designated(
                            instances_by_id[pair[0]]
                        ) else 1,
                        abs((
                            instances_by_id[pair[0]].date
                            - instances_by_id[anchor_instance_id].date
                        ).days),
                        pair[0],
                    ))
                    support_pairs = support_pairs[:20]
                    if (
                        violation_type.startswith('MIN_')
                        or violation_type == 'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF'
                    ):
                        source_pairs = [*support_pairs, anchor_pair]
                    else:
                        source_pairs = [anchor_pair, *support_pairs]
                    weekend_sources.extend(
                        (anchor_instance_id, violation_type, pair)
                        for pair in source_pairs
                    )
                weekend_sources = list(dict.fromkeys(weekend_sources))
                ordered_rights = {}
                for anchor_instance_id, violation_type, left_pair in weekend_sources:
                    if runtime_exceeded():
                        mark_timeout('final_plateau_repair')
                        final_plateau_repair_reason = 'runtime_limit'
                        break
                    left_instance_id, left_physician_id = left_pair
                    anchor_instance = instances_by_id[anchor_instance_id]
                    left_instance = instances_by_id[left_instance_id]
                    left_remaining = assigned_weekend_dates(
                        left_physician_id, left_instance_id,
                    )
                    candidates = []
                    for candidate_index, (
                        right_instance_id, right_physician_id,
                    ) in enumerate(movable_pairs):
                        if candidate_index % 64 == 0 and runtime_exceeded():
                            mark_timeout('final_plateau_repair')
                            final_plateau_repair_reason = 'runtime_limit'
                            break
                        if (
                            right_instance_id == left_instance_id
                            or right_physician_id == left_physician_id
                        ):
                            continue
                        right_instance = instances_by_id[right_instance_id]
                        day_delta = abs((
                            right_instance.date - anchor_instance.date
                        ).days)
                        if (
                            violation_type == 'MIN_CONSECUTIVE_WEEKEND_SHIFTS'
                            and (
                                not _is_weekend_designated(right_instance)
                                or day_delta != 1
                            )
                        ):
                            continue
                        if (
                            violation_type == 'FRIDAY_NIGHT_BEFORE_WEEKEND_OFF'
                            and (
                                not _is_weekend_designated(right_instance)
                                or day_delta not in {1, 2}
                            )
                        ):
                            continue
                        if (
                            violation_type == 'MIN_CONSECUTIVE_WEEKENDS'
                            and (
                                not _is_weekend_designated(right_instance)
                                or abs((
                                    _weekend_anchor(right_instance.date)
                                    - (
                                        _weekend_anchor(anchor_instance.date)
                                    )
                                ).days) != 7
                            )
                        ):
                            continue
                        right_remaining = assigned_weekend_dates(
                            right_physician_id, right_instance_id,
                        )
                        right_joins_left = (
                            _is_weekend_designated(right_instance)
                            and joins_configured_weekend(
                                right_instance.date,
                                left_remaining | {anchor_instance.date},
                            )
                        )
                        left_joins_right = (
                            _is_weekend_designated(left_instance)
                            and joins_configured_weekend(
                                left_instance.date, right_remaining,
                            )
                        )
                        candidates.append((
                            (
                                -(int(right_joins_left) + int(left_joins_right)),
                                0 if abs((
                                    right_instance.date - anchor_instance.date
                                ).days) == 1 else 1,
                                0 if right_joins_left else 1,
                                0 if _is_weekend_designated(right_instance) else 1,
                                abs(
                                    _shift_hours(right_instance)
                                    - _shift_hours(left_instance)
                                ),
                                abs((right_instance.date - anchor_instance.date).days),
                                right_physician_id,
                                right_instance_id,
                            ),
                            (right_instance_id, right_physician_id),
                        ))
                    source_key = (
                        anchor_instance_id, violation_type,
                        left_instance_id, left_physician_id,
                    )
                    if runtime_exceeded():
                        break
                    ordered_rights[source_key] = [
                        pair for _priority, pair in sorted(candidates)
                    ]

                if runtime_exceeded():
                    break

                # Interleave targets so one expensive violation cannot consume
                # the entire bounded candidate budget before the others are
                # examined. This matters for long, multi-month blocks.
                accepted_weekend_swap = False
                maximum_rank = max(
                    (len(rows) for rows in ordered_rights.values()),
                    default=0,
                )
                for rank in range(maximum_rank):
                    if accepted_weekend_swap or runtime_exceeded():
                        break
                    for source_key in ordered_rights:
                        rights = ordered_rights[source_key]
                        if rank >= len(rights):
                            continue
                        if weekend_repairs_attempted >= weekend_attempt_limit:
                            break
                        right_pair = rights[rank]
                        left_pair = (source_key[2], source_key[3])
                        weekend_repairs_attempted += 1
                        pairwise_candidates_considered += 1
                        pairwise_swaps_attempted += 1
                        final_plateau_repair_attempts += 1
                        phase_attempts['final_plateau_repair'] += 1
                        result = evaluate_plateau_pairwise_swap(
                            instances=instances,
                            physicians=physicians,
                            state=state,
                            instances_by_id=instances_by_id,
                            manual_pairs=manual_pairs,
                            locked_open_instance_ids=set(source_locked_open_ids),
                            targets=targets,
                            contract_by_physician=contract_by_physician,
                            requests_by_physician_date=requests_by_physician_date,
                            eligible_facilities_by_physician=(
                                eligible_facilities_by_physician
                            ),
                            minimum_rest_by_physician=minimum_rest_by_physician,
                            current_score=final_score,
                            left_instance_id=left_pair[0],
                            left_physician_id=left_pair[1],
                            right_instance_id=right_pair[0],
                            right_physician_id=right_pair[1],
                        )
                        if not result.get('legal') or not result.get('improving'):
                            continue
                        score_before_swap = final_score
                        state = result['state']
                        plateau_scoring = result['scoring']
                        final_score = result['scoring']['score']
                        improvement_count += 1
                        weekend_repairs_accepted += 1
                        final_plateau_repair_accepts += 1
                        pairwise_swaps_accepted += 1
                        phase_improvements['final_plateau_repair'] += 1
                        plateau_improved = True
                        accepted_weekend_swap = True
                        final_plateau_repair_reason = 'improved'
                        accepted_pairwise_swap_details.append({
                            'action': 'weekend_violation_swap',
                            'weekend_anchor_shift_instance_id': source_key[0],
                            'weekend_violation_type': source_key[1],
                            'left_shift_instance_id': left_pair[0],
                            'left_physician_id': left_pair[1],
                            'right_shift_instance_id': right_pair[0],
                            'right_physician_id': right_pair[1],
                            'score_before': float(score_before_swap),
                            'score_after': float(final_score),
                            'score_delta': float(result['score_delta']),
                        })
                        break
                if not accepted_weekend_swap:
                    break

        targeted_night_types = {
            'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NON_NIGHT',
            'INSUFFICIENT_DAYS_OFF_AFTER_NIGHT_BEFORE_NEXT_NIGHT_BLOCK',
            'NIGHT_OVER_MAXIMUM',
        }
        if not runtime_exceeded():
            def current_night_target_pairs():
                current_targets = []
                maximum_targets = []
                includes_night_maximum = False
                current_night_report = _night_violation_report(
                    instances, physicians, state, contract_by_physician,
                )
                for violation in current_night_report['night_violations']:
                    if violation['violation_type'] not in targeted_night_types:
                        continue
                    if violation['violation_type'] == 'NIGHT_OVER_MAXIMUM':
                        includes_night_maximum = True
                    movable_pairs = _current_violation_assignment_pairs(
                        violation, state, manual_pairs,
                    )
                    current_targets.extend(movable_pairs)
                    if violation['violation_type'] == 'NIGHT_OVER_MAXIMUM':
                        maximum_targets.extend(movable_pairs)
                return (
                    list(dict.fromkeys(current_targets)),
                    includes_night_maximum,
                    list(dict.fromkeys(maximum_targets)),
                )

            targeted_pairs, includes_night_maximum, maximum_target_pairs = current_night_target_pairs()

            def current_night_counts():
                counts = defaultdict(int)
                for assigned_instance_id, assigned_physician_ids in state.items():
                    assigned_instance = instances_by_id.get(assigned_instance_id)
                    if assigned_instance is None or not assigned_instance.shift_template.night_shift:
                        continue
                    for assigned_physician_id in assigned_physician_ids:
                        counts[assigned_physician_id] += 1
                return counts

            repaired_night = False
            direct_attempts_for_plateau = 0
            for instance_id, from_physician_id in targeted_pairs:
                night_counts = current_night_counts()
                ordered_recipient_ids = sorted(
                    physician_ids,
                    key=lambda candidate_id: (night_counts[candidate_id], candidate_id),
                )
                for to_physician_id in ordered_recipient_ids:
                    if direct_attempts_for_plateau >= plateau_candidate_limit:
                        break
                    if runtime_exceeded():
                        mark_timeout('final_plateau_repair')
                        final_plateau_repair_reason = 'runtime_limit'
                        break
                    direct_attempts_for_plateau += 1
                    final_plateau_repair_attempts += 1
                    night_recovery_repairs_attempted += 1
                    phase_attempts['final_plateau_repair'] += 1
                    result = try_final_plateau_reassign(
                        instance_id, from_physician_id, to_physician_id,
                    )
                    if result is None:
                        continue
                    trial_scoring, trial_state = result
                    if is_optimization_improvement(trial_scoring):
                        state = trial_state
                        plateau_scoring = trial_scoring
                        final_score = trial_scoring['score']
                        improvement_count += 1
                        final_plateau_repair_accepts += 1
                        night_recovery_repairs_accepted += 1
                        phase_improvements['final_plateau_repair'] += 1
                        plateau_improved = True
                        repaired_night = True
                        final_plateau_repair_reason = 'improved'
                if runtime_exceeded():
                    break
                if direct_attempts_for_plateau >= plateau_candidate_limit:
                    break

            def legal_swap_state(base_state, left_instance_id, left_physician_id,
                                 right_instance_id, right_physician_id):
                if (
                    left_instance_id == right_instance_id
                    or left_physician_id == right_physician_id
                    or (left_instance_id, left_physician_id) in manual_pairs
                    or (right_instance_id, right_physician_id) in manual_pairs
                    or left_instance_id in source_locked_open_ids
                    or right_instance_id in source_locked_open_ids
                    or right_physician_id in base_state[left_instance_id]
                    or left_physician_id in base_state[right_instance_id]
                ):
                    return None
                trial_state = _copy_state(base_state)
                _replace_in_state(
                    trial_state, left_instance_id, left_physician_id, right_physician_id,
                )
                _replace_in_state(
                    trial_state, right_instance_id, right_physician_id, left_physician_id,
                )
                for candidate_instance_id, candidate_physician_id in (
                    (left_instance_id, right_physician_id),
                    (right_instance_id, left_physician_id),
                ):
                    candidate_instance = instances_by_id[candidate_instance_id]
                    if not _is_instance_eligible(
                        candidate_instance, candidate_physician_id,
                        eligible_facilities_by_physician,
                    ):
                        return None
                    if not _can_assign_in_state(
                        trial_state,
                        instances_by_id,
                        candidate_instance,
                        candidate_physician_id,
                        eligible_facilities_by_physician,
                        minimum_rest_by_physician,
                        exclude_instance_id=candidate_instance_id,
                    ):
                        return None
                return trial_state

            # Build several coordinated exchanges before invoking the expensive
            # complete score. This can cross the multi-move neighborhood that a
            # concentrated two-month schedule requires, while the full official
            # objective still decides whether the entire batch is retained.
            batch_round_limit = 4
            batch_swap_limit = 48
            for _batch_round in range(batch_round_limit):
                if runtime_exceeded():
                    break
                (
                    targeted_pairs,
                    includes_night_maximum,
                    maximum_target_pairs,
                ) = current_night_target_pairs()
                if not maximum_target_pairs:
                    break
                batch_state = _copy_state(state)
                batch_counts = current_night_counts()
                batch_swaps = []
                ordered_maximum_pairs = sorted(
                    maximum_target_pairs,
                    key=lambda pair: (-batch_counts[pair[1]], pair[1], pair[0]),
                )
                for night_instance_id, donor_id in ordered_maximum_pairs:
                    if len(batch_swaps) >= batch_swap_limit:
                        break
                    night_instance = instances_by_id[night_instance_id]
                    recipient_ids = sorted(
                        (
                            candidate_id for candidate_id in physician_ids
                            if candidate_id != donor_id
                            and batch_counts[candidate_id] + 1 < batch_counts[donor_id]
                        ),
                        key=lambda candidate_id: (batch_counts[candidate_id], candidate_id),
                    )
                    accepted_batch_swap = False
                    for recipient_id in recipient_ids:
                        recipient_day_pairs = sorted(
                            (
                                (candidate_instance_id, candidate_owner_id)
                                for candidate_instance_id, candidate_owner_id in _optimizer_pairs(batch_state, manual_pairs)
                                if candidate_owner_id == recipient_id
                                and not instances_by_id[candidate_instance_id].shift_template.night_shift
                                and candidate_instance_id not in source_locked_open_ids
                            ),
                            key=lambda pair: (
                                abs(_shift_hours(instances_by_id[pair[0]]) - _shift_hours(night_instance)),
                                abs((instances_by_id[pair[0]].date - night_instance.date).days),
                                pair[0],
                            ),
                        )
                        for day_instance_id, _owner_id in recipient_day_pairs:
                            trial_batch_state = legal_swap_state(
                                batch_state,
                                night_instance_id,
                                donor_id,
                                day_instance_id,
                                recipient_id,
                            )
                            if trial_batch_state is None:
                                continue
                            batch_state = trial_batch_state
                            batch_counts[donor_id] -= 1
                            batch_counts[recipient_id] += 1
                            batch_swaps.append((
                                night_instance_id, donor_id, day_instance_id, recipient_id,
                            ))
                            accepted_batch_swap = True
                            break
                        if accepted_batch_swap:
                            break
                if not batch_swaps:
                    break
                batch_scoring = _score_schedule(
                    instances,
                    physicians,
                    batch_state,
                    targets,
                    contract_by_physician,
                    requests_by_physician_date,
                    eligible_facilities_by_physician,
                    minimum_rest_by_physician,
                )
                if has_hard_invalids(batch_scoring) or not is_optimization_improvement(batch_scoring):
                    break
                score_before_batch = final_score
                state = batch_state
                plateau_scoring = batch_scoring
                final_score = batch_scoring['score']
                improvement_count += 1
                final_plateau_repair_accepts += len(batch_swaps)
                pairwise_swaps_accepted += len(batch_swaps)
                night_recovery_repairs_accepted += len(batch_swaps)
                phase_attempts['final_plateau_repair'] += len(batch_swaps)
                phase_improvements['final_plateau_repair'] += len(batch_swaps)
                plateau_improved = True
                repaired_night = True
                final_plateau_repair_reason = 'improved'
                accepted_pairwise_swap_details.append({
                    'action': 'night_day_redistribution_batch',
                    'swap_count': len(batch_swaps),
                    'score_before': float(score_before_batch),
                    'score_after': float(final_score),
                    'score_delta': float(final_score - score_before_batch),
                })

            # A concentrated night fill is often not repairable by a direct
            # reassignment because the low-night recipient already owns a day
            # shift that overlaps or violates rest.  Try the coordinated move
            # the scheduler actually needs: give that day shift to the night
            # donor while transferring the night to the low-night physician.
            # The official complete score remains the acceptance rule.
            redistribution_round_limit = 64
            redistribution_attempt_limit = 2000
            redistribution_rounds = 0
            redistribution_attempts = 0
            while (
                not runtime_exceeded()
                and redistribution_rounds < redistribution_round_limit
                and redistribution_attempts < redistribution_attempt_limit
            ):
                (
                    targeted_pairs,
                    includes_night_maximum,
                    maximum_target_pairs,
                ) = current_night_target_pairs()
                if not maximum_target_pairs:
                    break
                night_counts = current_night_counts()
                ordered_maximum_pairs = sorted(
                    maximum_target_pairs,
                    key=lambda pair: (-night_counts[pair[1]], pair[1], pair[0]),
                )
                accepted_redistribution = False
                for night_instance_id, donor_id in ordered_maximum_pairs:
                    night_instance = instances_by_id[night_instance_id]
                    recipient_ids = sorted(
                        (
                            candidate_id for candidate_id in physician_ids
                            if candidate_id != donor_id
                            and night_counts[candidate_id] < night_counts[donor_id]
                        ),
                        key=lambda candidate_id: (night_counts[candidate_id], candidate_id),
                    )
                    for recipient_id in recipient_ids:
                        recipient_day_pairs = sorted(
                            (
                                (candidate_instance_id, candidate_owner_id)
                                for candidate_instance_id, candidate_owner_id in _optimizer_pairs(state, manual_pairs)
                                if candidate_owner_id == recipient_id
                                and not instances_by_id[candidate_instance_id].shift_template.night_shift
                                and candidate_instance_id not in source_locked_open_ids
                            ),
                            key=lambda pair: (
                                abs(_shift_hours(instances_by_id[pair[0]]) - _shift_hours(night_instance)),
                                abs((instances_by_id[pair[0]].date - night_instance.date).days),
                                pair[0],
                            ),
                        )
                        for day_instance_id, _recipient_owner_id in recipient_day_pairs:
                            if runtime_exceeded() or redistribution_attempts >= redistribution_attempt_limit:
                                break
                            redistribution_attempts += 1
                            pairwise_candidates_considered += 1
                            pairwise_swaps_attempted += 1
                            final_plateau_repair_attempts += 1
                            night_recovery_repairs_attempted += 1
                            phase_attempts['final_plateau_repair'] += 1
                            result = evaluate_plateau_pairwise_swap(
                                instances=instances,
                                physicians=physicians,
                                state=state,
                                instances_by_id=instances_by_id,
                                manual_pairs=manual_pairs,
                                locked_open_instance_ids=set(source_locked_open_ids),
                                targets=targets,
                                contract_by_physician=contract_by_physician,
                                requests_by_physician_date=requests_by_physician_date,
                                eligible_facilities_by_physician=eligible_facilities_by_physician,
                                minimum_rest_by_physician=minimum_rest_by_physician,
                                current_score=final_score,
                                left_instance_id=night_instance_id,
                                left_physician_id=donor_id,
                                right_instance_id=day_instance_id,
                                right_physician_id=recipient_id,
                            )
                            if not result['legal'] or not result['improving']:
                                continue
                            score_before_swap = final_score
                            state = result['state']
                            plateau_scoring = result['scoring']
                            final_score = result['scoring']['score']
                            improvement_count += 1
                            final_plateau_repair_accepts += 1
                            pairwise_swaps_accepted += 1
                            night_recovery_repairs_accepted += 1
                            phase_improvements['final_plateau_repair'] += 1
                            plateau_improved = True
                            repaired_night = True
                            accepted_redistribution = True
                            final_plateau_repair_reason = 'improved'
                            accepted_pairwise_swap_details.append({
                                'action': 'night_day_redistribution',
                                'left_shift_instance_id': night_instance_id,
                                'left_physician_id': donor_id,
                                'right_shift_instance_id': day_instance_id,
                                'right_physician_id': recipient_id,
                                'score_before': float(score_before_swap),
                                'score_after': float(final_score),
                                'score_delta': float(result['score_delta']),
                            })
                            break
                        if accepted_redistribution or runtime_exceeded():
                            break
                    if accepted_redistribution or runtime_exceeded():
                        break
                if not accepted_redistribution:
                    break
                redistribution_rounds += 1

            if not runtime_exceeded():
                pairwise_attempt_limit = min(
                    10000, max(4000, plateau_candidate_limit * 50),
                )
                pairwise_round_limit = 8
                accepted_swap_count_at_start = pairwise_swaps_accepted
                while pairwise_rescan_rounds < pairwise_round_limit:
                    if runtime_exceeded():
                        mark_timeout('final_plateau_repair')
                        final_plateau_repair_reason = 'runtime_limit'
                        break
                    (
                        targeted_pairs,
                        includes_night_maximum,
                        maximum_target_pairs,
                    ) = current_night_target_pairs()
                    workload_rows = plateau_scoring.get('workload_score_rows', [])
                    violating_workload_ids = {
                        row['physician_id'] for row in workload_rows
                        if row.get('deviation_direction') in {'above_maximum', 'below_minimum'}
                    }
                    movable_pairs = _optimizer_pairs(state, manual_pairs)
                    workload_pairs = [
                        pair for pair in movable_pairs
                        if pair[1] in violating_workload_ids
                    ]
                    violation_pairs = list(dict.fromkeys([*targeted_pairs, *workload_pairs]))
                    if not violation_pairs:
                        break
                    pairwise_rescan_rounds += 1
                    violation_pair_set = set(violation_pairs)
                    involved_physician_ids = {pair[1] for pair in violation_pairs}
                    nearby_pairs = [
                        pair for pair in movable_pairs
                        if pair[1] in involved_physician_ids and pair not in violation_pair_set
                    ]
                    nearby_pair_set = set(nearby_pairs)
                    other_pairs = [
                        pair for pair in movable_pairs
                        if pair not in violation_pair_set and pair not in nearby_pair_set
                    ]
                    night_counts = current_night_counts()
                    other_pairs.sort(key=lambda pair: (
                        night_counts[pair[1]],
                        0 if not instances_by_id[pair[0]].shift_template.night_shift else 1,
                        pair[1],
                        instances_by_id[pair[0]].date,
                        pair[0],
                    ))
                    # A normal one-month build is small enough to cover the same
                    # violation-involved neighborhood as explain_optimizer_plateau.
                    # Larger schedules stay focused on violating physicians.
                    prioritized_right_pairs = (
                        [*other_pairs, *nearby_pairs, *violation_pairs]
                        if includes_night_maximum
                        else [*violation_pairs, *nearby_pairs]
                    )
                    if len(movable_pairs) <= 250 and not includes_night_maximum:
                        prioritized_right_pairs.extend(other_pairs)
                    prioritized_right_pairs = list(dict.fromkeys(prioritized_right_pairs))
                    candidate_count = len(violation_pairs) * len(prioritized_right_pairs)
                    remaining_budget = pairwise_attempt_limit - pairwise_candidates_considered
                    if remaining_budget <= 0:
                        pairwise_candidates_skipped_by_cap += candidate_count
                        pairwise_best_missed_candidate_if_any = {
                            'reason': 'not_evaluated_due_to_attempt_cap',
                            'remaining_candidate_count': candidate_count,
                        }
                        break
                    round_candidates = _bounded_pairwise_candidates(
                        violation_pairs, prioritized_right_pairs, remaining_budget,
                    )
                    skipped_this_round = max(0, candidate_count - remaining_budget)
                    accepted_swap = False
                    night_target_pair_set = set(targeted_pairs)
                    for (
                        left_instance_id, left_physician_id,
                        right_instance_id, right_physician_id,
                    ) in round_candidates:
                        if runtime_exceeded():
                            mark_timeout('final_plateau_repair')
                            final_plateau_repair_reason = 'runtime_limit'
                            break
                        pairwise_candidates_considered += 1
                        pairwise_swaps_attempted += 1
                        final_plateau_repair_attempts += 1
                        if (left_instance_id, left_physician_id) in night_target_pair_set:
                            night_recovery_repairs_attempted += 1
                        phase_attempts['final_plateau_repair'] += 1
                        result = evaluate_plateau_pairwise_swap(
                            instances=instances,
                            physicians=physicians,
                            state=state,
                            instances_by_id=instances_by_id,
                            manual_pairs=manual_pairs,
                            locked_open_instance_ids=set(source_locked_open_ids),
                            targets=targets,
                            contract_by_physician=contract_by_physician,
                            requests_by_physician_date=requests_by_physician_date,
                            eligible_facilities_by_physician=eligible_facilities_by_physician,
                            minimum_rest_by_physician=minimum_rest_by_physician,
                            current_score=final_score,
                            left_instance_id=left_instance_id,
                            left_physician_id=left_physician_id,
                            right_instance_id=right_instance_id,
                            right_physician_id=right_physician_id,
                        )
                        if not result['legal']:
                            continue
                        delta = result['score_delta']
                        if best_pairwise_swap_delta is None or delta < best_pairwise_swap_delta:
                            best_pairwise_swap_delta = delta
                        if result['improving']:
                            score_before_swap = final_score
                            state = result['state']
                            plateau_scoring = result['scoring']
                            final_score = result['scoring']['score']
                            improvement_count += 1
                            final_plateau_repair_accepts += 1
                            pairwise_swaps_accepted += 1
                            if (left_instance_id, left_physician_id) in night_target_pair_set:
                                night_recovery_repairs_accepted += 1
                            phase_improvements['final_plateau_repair'] += 1
                            plateau_improved = True
                            repaired_night = True
                            accepted_swap = True
                            accepted_pairwise_swap_details.append({
                                'left_shift_instance_id': left_instance_id,
                                'left_physician_id': left_physician_id,
                                'right_shift_instance_id': right_instance_id,
                                'right_physician_id': right_physician_id,
                                'score_before': float(score_before_swap),
                                'score_after': float(final_score),
                                'score_delta': float(delta),
                            })
                            final_plateau_repair_reason = 'improved'
                            break
                    if accepted_swap:
                        if pairwise_rescan_rounds > 1:
                            pairwise_accepts_after_rescan += 1
                        continue
                    if skipped_this_round:
                        pairwise_candidates_skipped_by_cap += skipped_this_round
                        left_index, right_index = divmod(
                            remaining_budget, len(prioritized_right_pairs),
                        )
                        first_skipped = (
                            *violation_pairs[left_index], *prioritized_right_pairs[right_index],
                        )
                        pairwise_best_missed_candidate_if_any = {
                            'reason': 'not_evaluated_due_to_attempt_cap',
                            'remaining_candidate_count': skipped_this_round,
                            'first_skipped_candidate': {
                                'left_shift_instance_id': first_skipped[0],
                                'left_physician_id': first_skipped[1],
                                'right_shift_instance_id': first_skipped[2],
                                'right_physician_id': first_skipped[3],
                            },
                        }
                    break
                if (
                    pairwise_rescan_rounds >= pairwise_round_limit
                    and pairwise_swaps_accepted > accepted_swap_count_at_start
                ):
                    pairwise_best_missed_candidate_if_any = (
                        pairwise_best_missed_candidate_if_any or {
                            'reason': 'not_evaluated_due_to_round_cap',
                        }
                    )

        if not plateau_improved and final_plateau_repair_reason != 'runtime_limit':
            final_plateau_repair_reason = (
                'no_target_violations'
                if (
                    not violating_workload_ids
                    and not targeted_pairs
                    and not weekend_had_targets
                )
                else 'no_legal_improving_move_or_swap'
            )
        score_after_final_plateau_repair = float(final_score)

        final_scoring = _score_schedule(
            instances,
            physicians,
            state,
            targets,
            contract_by_physician,
            requests_by_physician_date,
            eligible_facilities_by_physician,
            minimum_rest_by_physician,
        )
        final_score = final_scoring['score']
        source_unfilled_shift_count = _unfilled_slot_count(instances, source_state_snapshot)
        coverage_improved_to_complete = bool(
            start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE
            and source_unfilled_shift_count > 0
            and _result_priority(final_scoring, _unfilled_slot_count(instances, state))[0] == 0
        )
        if (
            start_mode == OptimizerRun.StartMode.CURRENT_SCHEDULE
            and source_run is not None
            and _result_priority(source_state_reported_scoring, source_unfilled_shift_count)
            < _result_priority(final_scoring, _unfilled_slot_count(instances, state))
        ):
            state = _copy_state(source_state_snapshot)
            final_scoring = source_state_reported_scoring
            final_score = source_state_reported_score_before_pre_score_changes
            source_state_restored_as_best = True
        if adaptive_runtime:
            observe_best(state, final_scoring)
            if search_budget.best_score is not None and not construction_only:
                adaptive_continuation_started = True
                state, final_scoring, adaptive_debug = _run_adaptive_search_rounds(
                    instances=instances, physicians=physicians,
                    initial_state=adaptive_best_state,
                    initial_scoring=adaptive_best_scoring,
                    manual_pairs=manual_pairs, targets=targets,
                    contract_by_physician=contract_by_physician,
                    requests_by_physician_date=requests_by_physician_date,
                    eligible_facilities_by_physician=eligible_facilities_by_physician,
                    minimum_rest_by_physician=minimum_rest_by_physician,
                    search_budget=search_budget, rng=rng, debug=adaptive_debug,
                    progress_callback=progress_callback,
                    distribution_focus=(
                        optimization_focus
                        == OptimizerRun.OptimizationFocus.DISTRIBUTION
                    ),
                )
                adaptive_best_state, adaptive_best_scoring = state, final_scoring
                final_score = final_scoring['score']
                improvement_count += adaptive_debug['improvements']
                candidates_considered_before_timeout += adaptive_debug['attempts']
                source_state_restored_as_best = False
                timed_out = False
            stopped_reason = (
                'productivity_exhausted'
                if adaptive_debug.get('productivity_exhausted')
                else 'restart_exhausted'
                if adaptive_debug.get('restart_exhausted')
                else search_budget.reason() or 'no_complete_valid_schedule'
            )
            adaptive_debug['stopped_reason'] = stopped_reason
            adaptive_debug['runtime_seconds'] = runtime_seconds_elapsed()
            adaptive_debug['seconds_since_improvement'] = monotonic() - search_budget.last_improvement

        if construction_only and construction_complete:
            # The internal construction handoff uses the same stop callback as
            # a user cancellation. Keep its diagnostics distinct so a healthy
            # Fresh Fill bootstrap is not reported as timed out or user-stopped.
            timed_out = False
            stopped_reason = 'construction_complete'
            adaptive_debug['stopped_reason'] = stopped_reason

        final_fixed_request_diagnostic = _fixed_shift_on_request_workload_floor(
            instances,
            physicians,
            targets,
            requests_by_physician_date,
            eligible_facilities_by_physician,
            state=state,
            manual_assignment_only_physician_ids=manual_assignment_only_physician_ids,
        )
        adaptive_debug['reached_proven_score_floor'] = bool(
            final_fixed_request_diagnostic['all_resolved_requests_satisfied']
            and final_score <= proven_score_floor
        )

        search_finished_at = monotonic()
        final_workload_range_counts = _workload_range_counts(final_scoring)
        same_shift_violations_final = len(final_scoring['same_shift_violations'])
        final_night_report = _night_violation_report(
            instances,
            scoring_physicians,
            state,
            scoring_contract_by_physician,
        )
        final_night_block_debug = _night_block_debug(
            instances,
            physicians,
            state,
            contract_by_physician,
        )
        final_night_minimum_status = _night_minimum_status(
            instances,
            physicians,
            state,
            contract_by_physician,
        )
        night_minimum_unresolved_reasons = [
            {
                **row,
                'reason': (
                    'No improving valid optimizer reassignment or swap was found for this physician and period.'
                ),
            }
            for row in final_night_minimum_status['physicians_under_night_minimum']
        ]

        assignment_pairs_at_final_scoring = {
            (instance_id, physician_id)
            for instance_id, physician_ids in state.items()
            for physician_id in physician_ids
        }
        locked_open_instance_ids = {instance.id for instance in instances if instance.is_locked_open}
        for instance_id in locked_open_instance_ids:
            state[instance_id] = []
        assignment_pairs_after_locked_open_projection = {
            (instance_id, physician_id)
            for instance_id, physician_ids in state.items()
            for physician_id in physician_ids
        }
        assignments_removed_after_final_scoring = len(
            assignment_pairs_at_final_scoring - assignment_pairs_after_locked_open_projection
        )
        unlocked_manual_ids = [
            assignment.id for assignment in assignments
            if assignment.assignment_source == ScheduleShiftAssignment.AssignmentSource.MANUAL
            and not assignment.is_locked
            and assignment.physician_id not in manual_assignment_only_physician_ids
        ]
        if unlocked_manual_ids and not isolated_run:
            ScheduleShiftAssignment.objects.filter(id__in=unlocked_manual_ids).delete()

        invalid_assignment_capacity = _invalid_state_assignment_capacity(
            instances, state, manual_assignment_only_physician_ids,
        )
        if invalid_assignment_capacity:
            raise ValueError(
                'Optimizer produced duplicate or over-capacity assignments; no run assignments were persisted. '
                f'Details: {invalid_assignment_capacity}'
            )

        persistence_started_at = monotonic()
        assignment_rows = []
        changed_instances = []
        persisted_at = timezone.now()
        for instance in instances:
            optimizer_physician_ids = [
                physician_id
                for physician_id in state[instance.id]
                if (instance.id, physician_id) not in manual_pairs
            ]
            for physician_id in optimizer_physician_ids:
                assignment_rows.append(ScheduleShiftAssignment(
                    shift_instance=instance,
                    physician_id=physician_id,
                    created_by=created_by,
                    assignment_source=ScheduleShiftAssignment.AssignmentSource.OPTIMIZER,
                    optimizer_run=optimizer_run,
                ))

            next_status = (
                ScheduleShiftInstance.Status.ASSIGNED
                if len(state[instance.id]) >= instance.required_staffing
                else ScheduleShiftInstance.Status.OPEN
            )
            if instance.status != next_status:
                instance.status = next_status
                instance.updated_at = persisted_at
                changed_instances.append(instance)

        # Keep the snapshot atomic without one database round trip per slot.
        ScheduleShiftAssignment.objects.bulk_create(assignment_rows, batch_size=1000)
        if not isolated_run:
            ScheduleShiftInstance.objects.bulk_update(
                changed_instances, ['status', 'updated_at'], batch_size=500,
            )
        persistence_finished_at = monotonic()

        persisted_visible_assignment_pairs = set(
            assignments_for_viewed_run(version, optimizer_run).values_list(
                'shift_instance_id', 'physician_id'
            )
        )
        visible_assignments_added_after_final_scoring = len(
            persisted_visible_assignment_pairs - assignment_pairs_after_locked_open_projection
        )
        visible_assignments_missing_after_final_scoring = len(
            assignment_pairs_after_locked_open_projection - persisted_visible_assignment_pairs
        )

        unfilled_shift_count = _unfilled_slot_count(instances, state)
        assignments_made_during_search = assignments_made
        assignments_made = len(persisted_visible_assignment_pairs - loaded_start_assignment_pairs)
        improvements_during_search = improvement_count
        if source_state_restored_as_best:
            improvement_count = 0

    preserve_timeout_result = _should_preserve_timeout_result(
        timed_out=timed_out,
        initial_score=reported_initial_score,
        final_score=final_score,
        final_scoring=final_scoring,
        unfilled_shift_count=unfilled_shift_count,
        coverage_improved_to_complete=coverage_improved_to_complete,
    )
    # Reaching a configured search boundary is a normal optimizer completion,
    # not an execution failure.  A non-improving bounded result remains saved
    # for comparison while the previous active run stays selected.
    activate_result = (not timed_out or preserve_timeout_result) and not isolated_run

    if preserve_timeout_result:
        message = 'Optimizer reached the runtime limit. Best complete improved schedule retained.'
    elif timed_out:
        message = (
            'Optimizer completed at the search limit without finding a better schedule. '
            'This run was saved for comparison; the previous active run was preserved.'
        )
    elif source_state_restored_as_best:
        message = 'Previous schedule retained; no better complete/valid result was found.'
    elif coverage_improved_to_complete:
        message = (
            'Complete valid coverage retained in preference to the incomplete starting schedule. '
            'The total penalty may be higher; contract weights are unchanged.'
        )
    elif open_slots_available == 0:
        message = 'No open slots were available; manual assignments were preserved.'
    elif assignments_made == 0:
        message = 'Optimizer completed, but no eligible open slots could be assigned.'
    elif improvement_count == 0:
        message = (
            f'Optimizer completed: {assignments_made} assignment(s) made, '
            f'{unfilled_shift_count} unfilled shift(s). No improving moves found.'
        )
    else:
        message = (
            f'Optimizer completed: {assignments_made} assignment(s) made, '
            f'{unfilled_shift_count} unfilled shift(s), '
            f'{improvement_count} improvement(s) kept.'
        )

    final_breakdown = {
        key: float(value)
        for key, value in final_scoring['breakdown'].items()
    }
    if adaptive_runtime:
        total_minutes = search_budget.total_seconds / 60
        total_minutes_label = int(total_minutes) if total_minutes.is_integer() else total_minutes
        stop_label = {'stall_limit': f'{search_budget.stall_seconds:g} seconds without a new best schedule',
                      'overall_runtime_limit': f'the {total_minutes_label}-minute limit',
                      'productivity_exhausted': 'several independently seeded search portfolios were exhausted without improvement',
                      'restart_exhausted': 'three diversified search windows without improvement',
                      'user_stop': 'your Stop request', 'score_zero': 'score zero',
                      'proven_score_floor': 'the proven request-compliant score floor'}.get(stopped_reason, stopped_reason)
        if activate_result:
            message = f'Optimizer finished after {stop_label}. Best complete valid schedule retained.'
        else:
            message = (
                f'Optimizer finished after {stop_label} without finding a better schedule. '
                'This run was saved for comparison; the previous active run was preserved.'
            )
    if isolated_run:
        if source_state_restored_as_best:
            message = (
                'Independent optimizer run completed without improving its starting schedule. '
                'The result was saved for comparison; the active schedule was not changed.'
            )
        else:
            message = (
                'Independent optimizer run completed and was saved for review. '
                'The active schedule was not changed; activate this run if you want to use it.'
            )
    final_validation = final_scoring['validation']
    final_request_rows = _request_scoring_rows(
        instances,
        scoring_physicians,
        state,
        scoring_contract_by_physician,
        requests_by_physician_date,
    )
    final_score_audit = _score_audit(
        final_scoring,
        final_night_report,
        final_request_rows,
    )
    runtime_seconds = (
        runtime_seconds_elapsed()
    )

    summary = {
        'message': message,
        'optimizer_run_id': optimizer_run.id,
        'optimizer_run_number': optimizer_run.run_number,
        'start_mode': start_mode,
        'optimization_focus': optimization_focus,
        'seed': seed,
        'total_score': float(final_score),
        'initial_score': float(reported_initial_score),
        'final_score': float(final_score),
        'timed_out': timed_out,
        'partial_result_preserved': preserve_timeout_result,
        'stopped_reason': stopped_reason,
        'runtime_seconds': runtime_seconds,
        'score_breakdown': final_breakdown,
        'proportionality': {
            'total': float(final_scoring['proportionality_score']),
            **{
                key: float(value)
                for key, value in final_scoring['proportionality_breakdown'].items()
            },
            'targets': _proportionality_target_payload(final_scoring),
            'is_penalty': False,
            'unit': 'PERCENT',
        },
        'same_shift_violations_count': same_shift_violations_final,
        'night_violations_count': final_night_report['night_violations_count'],
        'total_night_shifts': final_night_report['total_night_shifts'],
        'max_nights_assigned_to_one_physician': final_night_report['max_nights_assigned_to_one_physician'],
        'night_fix_improvements': night_fix_improvements,
        'night_unresolved_reasons': final_night_report['night_unresolved_reasons'],
        **final_validation,
        'improvement_count': improvement_count,
        'iterations_run': iterations_run,
        'unfilled_shift_count': unfilled_shift_count,
        'assignments_made': assignments_made,
        'request_violations_summary': {
            'violations': final_scoring['request_violations'],
            'rewards': final_scoring['request_rewards'],
        },
        'fixed_request_feasibility': final_fixed_request_diagnostic,
        'candidate_rest_rejections': rest_violations_blocked,
        'rest_violations_blocked': rest_violations_blocked,
            'debug': {
            'seed': seed,
            'start_mode': start_mode,
            'optimization_focus': optimization_focus,
            'source_optimizer_run_id': source_run.id if source_run is not None else None,
            'source_assignment_count': source_assignment_count,
            'source_assignment_count_raw': source_assignment_count_raw,
            'source_assignment_normalization': source_assignment_normalization,
            'manual_only_optimizer_source_rows_dropped': (
                manual_only_optimizer_source_rows_dropped
            ),
            'manual_only_request_assignments_seeded': (
                manual_only_request_assignments_seeded
            ),
            'manual_only_request_assignments_already_present': (
                manual_only_request_assignments_already_present
            ),
            'manual_only_request_optimizer_owners_displaced': (
                manual_only_request_optimizer_owners_displaced
            ),
            'manual_only_request_conflicts': manual_only_request_conflicts,
            'seeded_assignment_count': len(assignments),
            'source_unique_assignment_count': len(source_visible_assignment_pairs),
            'copied_start_assignment_count': len(loaded_start_assignment_pairs),
            'assignments_same_at_start': assignments_same_at_start,
            'source_pairs_missing_at_start': source_pairs_missing_at_start,
            'source_pairs_extra_at_start': source_pairs_extra_at_start,
            'source_state_score_before_pre_score_changes': float(
                source_state_score_before_pre_score_changes
            ),
            'source_state_reported_score_before_pre_score_changes': float(
                source_state_reported_score_before_pre_score_changes
            ),
            'source_state_restored_as_best': source_state_restored_as_best,
            'adaptive_runtime': adaptive_debug,
            'fixed_request_feasibility': final_fixed_request_diagnostic,
            'proven_score_floor': float(proven_score_floor),
            'reached_proven_score_floor': adaptive_debug['reached_proven_score_floor'],
            'coverage_improved_to_complete': coverage_improved_to_complete,
            'source_unfilled_shift_count': source_unfilled_shift_count,
            'assignments_made_during_search': assignments_made_during_search,
            'improvements_during_search': improvements_during_search,
            'initial_score_includes_internal_night_heuristics': False,
            'final_score_includes_internal_night_heuristics': False,
            'assignments_added_before_first_score': len(
                assignment_pairs_added_before_first_score
            ),
            'assignments_removed_before_first_score': len(
                assignment_pairs_removed_before_first_score
            ),
            'assignments_changed_before_first_score': len(
                assignment_pairs_added_before_first_score
                | assignment_pairs_removed_before_first_score
            ),
            'locked_open_shift_instance_count': len(source_locked_open_ids),
            'assignments_removed_after_final_scoring': assignments_removed_after_final_scoring,
            'persisted_visible_assignment_count': len(persisted_visible_assignment_pairs),
            'visible_assignments_added_after_final_scoring': (
                visible_assignments_added_after_final_scoring
            ),
            'visible_assignments_missing_after_final_scoring': (
                visible_assignments_missing_after_final_scoring
            ),
            'schedule_version_id': version.id,
            'schedule_block_id': version.schedule_block_id,
            'schedule_block_start_date': version.schedule_block.start_date.isoformat(),
            'schedule_block_end_date': version.schedule_block.end_date.isoformat(),
            'shift_instances_considered': len(instances),
            'assignment_rows_before': assignment_rows_before,
            'optimizer_assignments_deleted': optimizer_assignments_deleted,
            'manual_assignments_preserved': manual_assignments_preserved,
            'open_slots_considered': open_slots_available,
            'assignments_created': assignments_made,
            'initial_score': float(reported_initial_score),
            'search_initial_score': float(search_initial_score),
            'final_score': float(final_score),
            'initial_score_breakdown': {
                key: float(value)
                for key, value in initial_scoring['breakdown'].items()
            },
            'final_score_breakdown': final_breakdown,
            'score_audit': final_score_audit,
            'score_audit_warnings': final_score_audit['warnings'],
            'initial_fill_workload_guard_enabled': True,
            'initial_fill_workload_guard_candidates_above_max': initial_fill_workload_guard_candidates_above_max,
            'initial_fill_workload_guard_candidates_deprioritized': initial_fill_workload_guard_candidates_deprioritized,
            'initial_fill_workload_guard_examples': initial_fill_workload_guard_examples,
            'phase_order': phase_order,
            'phase_passes_run': phase_passes_run,
            'phase_attempts': {phase: phase_attempts.get(phase, 0) for phase in phase_order},
            'phase_improvements': {phase: phase_improvements.get(phase, 0) for phase in phase_order},
            'request_repair_attempts': request_repair_attempts,
            'request_repair_improvements': request_repair_improvements,
            'night_minimum_repair_attempts': phase_attempts.get('night_minimum_repair', 0),
            'night_minimum_repair_improvements': phase_improvements.get('night_minimum_repair', 0),
            'post_night_recovery_repair_attempts': post_night_recovery_repair_attempts,
            'post_night_recovery_repair_improvements': post_night_recovery_repair_improvements,
            'workload_repair_attempts': workload_repair_attempts,
            'workload_repair_improvements': workload_repair_improvements,
            'workload_over_range_count_initial': initial_workload_range_counts['over'],
            'workload_under_range_count_initial': initial_workload_range_counts['under'],
            'workload_over_range_count_final': final_workload_range_counts['over'],
            'workload_under_range_count_final': final_workload_range_counts['under'],
            'workload_candidate_moves_considered': workload_candidate_moves_considered,
            'reassignment_candidates_rejected_incrementally': (
                reassignment_candidates_rejected_incrementally
            ),
            'reassignment_candidates_full_score_verified': (
                reassignment_candidates_full_score_verified
            ),
            'workload_candidate_swaps_considered': workload_candidate_swaps_considered,
            'workload_moves_accepted': workload_moves_accepted,
            'workload_revisit': workload_revisit_debug,
            'night_spacing_revisit': night_spacing_debug,
            'bounded_phase_runtime_seconds': {
                **dict(phase_runtime_seconds),
                'workload_revisit': workload_revisit_debug.get('runtime_seconds', 0),
                'night_spacing_revisit': night_spacing_debug.get('runtime_seconds', 0),
            },
            'workload_swaps_accepted': workload_swaps_accepted,
            'workload_minimum_repair_physicians_considered': workload_minimum_repair_physicians_considered,
            'workload_minimum_repair_candidates_considered': workload_minimum_repair_candidates_considered,
            'workload_minimum_repair_accepts': workload_minimum_repair_accepts,
            'workload_minimum_repair_best_delta': (
                float(workload_minimum_repair_best_delta)
                if workload_minimum_repair_best_delta is not None else None
            ),
            'workload_minimum_repair_rejected_reasons': dict(
                workload_minimum_repair_rejected_reasons
            ),
            'workload_minimum_repair_turner_summary': {
                **workload_minimum_repair_turner_summary,
                'rejected_reasons': dict(
                    workload_minimum_repair_turner_summary['rejected_reasons']
                ),
                'attempt_guard_reached': (
                    workload_minimum_repair_candidates_considered
                    >= minimum_repair_attempt_limit
                ),
                'search_exhausted_without_accept': minimum_repair_exhausted,
            },
            'workload_score_initial': float(initial_scoring['breakdown']['workload_score']),
            'workload_score_final': float(final_scoring['breakdown']['workload_score']),
            'final_plateau_repair_attempts': final_plateau_repair_attempts,
            'final_plateau_repair_accepts': final_plateau_repair_accepts,
            'workload_micro_repairs_attempted': workload_micro_repairs_attempted,
            'workload_micro_repairs_accepted': workload_micro_repairs_accepted,
            'workload_micro_repair_best_delta': (
                float(workload_micro_repair_best_delta)
                if workload_micro_repair_best_delta is not None else None
            ),
            'workload_micro_repair_best_rejected_reason': workload_micro_repair_best_rejected_reason,
            'workload_micro_repair_accepted_details': workload_micro_repair_accepted_details,
            'over_max_physicians_considered': over_max_physicians_considered,
            'night_recovery_repairs_attempted': night_recovery_repairs_attempted,
            'night_recovery_repairs_accepted': night_recovery_repairs_accepted,
            'pairwise_swaps_attempted': pairwise_swaps_attempted,
            'pairwise_swaps_accepted': pairwise_swaps_accepted,
            'best_pairwise_swap_delta': (
                float(best_pairwise_swap_delta)
                if best_pairwise_swap_delta is not None else None
            ),
            'accepted_pairwise_swap_details': accepted_pairwise_swap_details,
            'pairwise_rescan_rounds': pairwise_rescan_rounds,
            'pairwise_candidates_considered': pairwise_candidates_considered,
            'pairwise_candidates_skipped_by_cap': pairwise_candidates_skipped_by_cap,
            'pairwise_best_missed_candidate_if_any': pairwise_best_missed_candidate_if_any,
            'pairwise_accepts_after_rescan': pairwise_accepts_after_rescan,
            'weekend_repairs_attempted': weekend_repairs_attempted,
            'weekend_repairs_accepted': weekend_repairs_accepted,
            'weekend_repair_rescan_rounds': weekend_repair_rescan_rounds,
            'score_before_final_plateau_repair': score_before_final_plateau_repair,
            'score_after_final_plateau_repair': score_after_final_plateau_repair,
            'final_plateau_repair_reason': final_plateau_repair_reason,
            'general_swap_attempts': general_swap_attempts,
            'general_swap_improvements': general_swap_improvements,
            'stopped_reason': stopped_reason,
            'runtime_seconds': runtime_seconds,
            'timed_out': timed_out,
            'phase_running_when_stopped': phase_running_when_stopped,
            'candidates_considered_before_timeout': candidates_considered_before_timeout,
            'full_score_evaluations': _FULL_SCORE_EVALUATIONS.get(),
            'score_cache': {
                'enabled': True,
                'max_entries': SCORE_CACHE_MAX_ENTRIES,
                'entries': len(_SCORE_CACHE.get() or ()),
                'hits': _SCORE_CACHE_HITS.get(),
                'misses': _SCORE_CACHE_MISSES.get(),
                'evictions': _SCORE_CACHE_EVICTIONS.get(),
            },
            'phase_timings_seconds': {
                'setup': optimizer_search_started_at - invocation_started_at,
                'search_and_scoring': search_finished_at - optimizer_search_started_at,
                'final_diagnostics': persistence_started_at - search_finished_at,
                'assignment_persistence': persistence_finished_at - persistence_started_at,
            },
            'partial_result_preserved': preserve_timeout_result,
            **final_validation,
            'improvement_count': improvement_count,
            'iterations_run': iterations_run,
            'workload_transfer_attempts': workload_transfer_attempts,
            'workload_transfer_improvements': workload_transfer_improvements,
            'same_shift_break_attempts': same_shift_break_attempts,
            'same_shift_break_improvements': same_shift_break_improvements,
            'same_shift_violations_initial': same_shift_violations_initial,
            'same_shift_violations_final': same_shift_violations_final,
            'same_shift_violations_count': same_shift_violations_final,
            'same_shift_fix_attempts': same_shift_break_attempts,
            'same_shift_fix_valid_alternatives': same_shift_fix_valid_alternatives,
            'same_shift_fix_improvements': same_shift_break_improvements,
            'same_shift_violations': final_scoring['same_shift_violations'],
            'total_night_shifts': final_night_report['total_night_shifts'],
            'night_shifts_by_physician': final_night_report['night_shifts_by_physician'],
            'night_violations_count': final_night_report['night_violations_count'],
            'night_violations': final_night_report['night_violations'],
            'night_unresolved_reasons': final_night_report['night_unresolved_reasons'],
            'contracts_used_by_physician': final_night_report['contracts_used_by_physician'],
            'night_rules_by_contract': final_night_report['night_rules_by_contract'],
            'physicians_without_contract': final_night_report['physicians_without_contract'],
            'night_block_candidates_by_physician': final_night_report['night_block_candidates_by_physician'],
            'night_minimum_violations_by_contract': final_night_report['night_minimum_violations_by_contract'],
            'night_maximum_violations_by_contract': final_night_report['night_maximum_violations_by_contract'],
            'min_consecutive_night_violations': final_night_report['min_consecutive_night_violations'],
            'max_consecutive_night_violations': final_night_report['max_consecutive_night_violations'],
            'post_night_to_non_night_recovery_violations': final_night_report['post_night_to_non_night_recovery_violations'],
            'post_night_to_next_night_block_recovery_violations': final_night_report['post_night_to_next_night_block_recovery_violations'],
            'night_score_initial': float(initial_night_report['score']),
            'night_score_final': float(final_night_report['score']),
            'night_block_debug_initial': initial_night_block_debug,
            **final_night_block_debug,
            'night_block_builder_enabled': NIGHT_BLOCK_BUILDER_ENABLED,
            'night_construction_heuristics_enabled': NIGHT_CONSTRUCTION_HEURISTICS_ENABLED,
            'night_block_builder_skipped': not NIGHT_BLOCK_BUILDER_ENABLED,
            'night_block_builder_disabled_reason': (
                None
                if NIGHT_BLOCK_BUILDER_ENABLED
                else NIGHT_BLOCK_BUILDER_DISABLED_REASON
            ),
            'night_shift_instances_considered': len(night_instances),
            'night_block_candidates_created': night_block_builder_candidates_created,
            'night_block_builder_blocks_assigned': night_block_builder_assigned_blocks,
            'night_block_lengths_assigned': night_block_builder_lengths_assigned,
            'night_block_assignment_rejections_by_reason': dict(night_block_builder_rejections_by_reason),
            'physicians_below_night_min_before_night_build': physicians_below_night_min_before_night_build,
            'physicians_below_night_min_after_night_build': physicians_below_night_min_after_night_build,
            'night_recovery_conflicts_after_night_build': night_recovery_conflicts_after_night_build,
            'night_distribution_by_physician': night_distribution_by_physician_after_build,
            'night_block_builder_score_before': night_block_builder_score_before,
            'night_block_builder_score_after': night_block_builder_score_after,
            'night_minimum_required': final_night_minimum_status['night_minimum_required'],
            'night_minimum_period': final_night_minimum_status['night_minimum_period'],
            'eligible_physicians_for_nights': len(physicians),
            'physicians_under_night_minimum': final_night_minimum_status['physicians_under_night_minimum'],
            'night_minimum_violations_count': final_night_minimum_status['night_minimum_violations_count'],
            'night_minimum_rules_applied': final_night_minimum_status['night_minimum_rules_applied'],
            'night_minimum_rules_suppressed_as_duplicates': final_night_minimum_status['night_minimum_rules_suppressed_as_duplicates'],
            'night_minimum_fix_attempts': night_minimum_fix_attempts,
            'night_minimum_fix_valid_alternatives': night_minimum_fix_valid_alternatives,
            'night_minimum_fix_improvements': night_minimum_fix_improvements,
            'night_minimum_direct_reassignment_attempts': night_minimum_direct_reassignment_attempts,
            'night_minimum_direct_reassignment_successes': night_minimum_direct_reassignment_successes,
            'night_minimum_swap_attempts': night_minimum_swap_attempts,
            'night_minimum_swap_successes': night_minimum_swap_successes,
            'night_minimum_unresolved_reasons': night_minimum_unresolved_reasons,
            'night_minimum_repair_debug': night_minimum_repair_debug,
            'workload_score_total': float(final_scoring['breakdown']['workload_score']),
            'workload_score_rows': final_scoring['workload_score_rows'],
            'night_fix_attempts': night_fix_attempts,
            'night_fix_valid_alternatives': night_fix_valid_alternatives,
            'night_fix_improvements': night_fix_improvements,
            'night_block_assignment_attempts': night_block_assignment_attempts,
            'night_block_assignment_successes': night_block_assignment_successes,
            'nonnight_assignments_blocked_by_recovery': nonnight_assignments_blocked_by_recovery,
            'nonnight_assignments_allowed_despite_recovery': nonnight_assignments_allowed_despite_recovery,
            'max_nights_assigned_to_one_physician': final_night_report['max_nights_assigned_to_one_physician'],
            'consecutive_day_break_attempts': consecutive_day_break_attempts,
            'consecutive_day_break_improvements': consecutive_day_break_improvements,
            'swap_attempts': swap_attempts,
            'swap_improvements': swap_improvements,
            'reassignment_moves_attempted': (
                workload_transfer_attempts
                + same_shift_break_attempts
                + consecutive_day_break_attempts
            ),
            'reassignment_moves_improved': (
                workload_transfer_improvements
                + same_shift_break_improvements
                + consecutive_day_break_improvements
            ),
            'balancing_moves_attempted': workload_transfer_attempts,
            'balancing_moves_improved': workload_transfer_improvements,
            'swap_moves_attempted': swap_attempts,
            'swap_moves_improved': swap_improvements,
            'candidate_rest_rejections': rest_violations_blocked,
            'duplicate_shift_instance_keys': [
                {
                    'date': item['date'].isoformat(),
                    'shift_template_id': item['shift_template_id'],
                    'row_count': item['row_count'],
                }
                for item in duplicate_shift_instances
            ],
        },
        'workload_summary': _build_workload_summary(
            physicians,
            final_scoring['physician_hours'],
            final_scoring['physician_shifts'],
            final_scoring['physician_night_shifts'],
            targets,
            final_scoring['workload_score_rows'],
        ),
    }
    with transaction.atomic():
        if activate_result:
            OptimizerRun.objects.filter(schedule_version=version, is_active=True).exclude(id=optimizer_run.id).update(is_active=False)
        optimizer_run.status = (
            OptimizerRun.Status.COMPLETED
            if finalize_run
            else OptimizerRun.Status.RUNNING
        )
        optimizer_run.initial_score = summary['initial_score']
        optimizer_run.final_score = summary['final_score']
        optimizer_run.score_breakdown = summary['score_breakdown']
        optimizer_run.optimizer_summary = summary
        optimizer_run.optimizer_debug = summary.get('debug', {})
        optimizer_run.score_is_stale = False
        optimizer_run.is_active = activate_result
        if preserve_timeout_result:
            optimizer_run.notes = 'Runtime limit reached; best complete improved schedule retained.'
        elif timed_out:
            optimizer_run.notes = (
                'Search limit reached without improvement; run saved for comparison. '
                'Previous active run preserved.'
            )
        if not finalize_run:
            optimizer_run.notes = (
                'Fresh-fill bootstrap completed; Atlas v2 improvement is running.'
            )
        optimizer_run.save(update_fields=[
            'status',
            'initial_score',
            'final_score',
            'score_breakdown',
            'optimizer_summary',
            'optimizer_debug',
            'seed',
            'is_active',
            'notes',
            'score_is_stale',
        ])
        if activate_result:
            version.optimizer_summary = summary
            version.score_is_stale = False
            version.save(update_fields=['optimizer_summary', 'score_is_stale', 'updated_at'])
    # Release cached scoring reports promptly in long-lived worker processes.
    # Diagnostics above retain the hit/miss totals needed for comparison.
    _SCORE_CACHE.set(None)
    return summary
