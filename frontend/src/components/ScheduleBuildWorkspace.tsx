import React, { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import { API_BASE } from '../api'
import OptimizerRunStatistics from './OptimizerRunStatistics'
import { startOptimizerStatusPolling, StatusHttpError } from '../utils/optimizerStatusPolling'
import {
  assignablePhysicians,
  mergeOptimizerPollResults,
  optimizerRecalculateTarget,
  optimizerStartOptions,
  shouldTickOptimizerClock,
  type OptimizerStartSelection,
} from '../utils/regressionRules'

type BuildStatus = 'PRE_BUILD' | 'BUILD' | 'PREVIEW' | 'ARCHIVE'
type OptimizerStartMode = 'CURRENT_SCHEDULE' | 'ORIGINAL_PUBLISHED_SCHEDULE' | 'FRESH_FILL'
const OPTIMIZER_LANE_COUNT = 6

type ScheduleBlock = {
  id: number
  name: string
  domain: number
  domain_name: string
  region: number
  region_name: string
  start_date: string
  end_date: string
  build_status: BuildStatus
  published_at: string | null
  preview_optimizer_run: number | null
  preview_run_number: number | null
}

type DomainOption = {
  id: number
  name: string
  region: number
  region_name: string
}

type ScheduleVersion = {
  id: number
  schedule_block: number
  domain: number
  domain_name: string
  version_number: number
  name: string
  status: 'BUILD' | 'PREVIEW' | 'ARCHIVED'
  shift_instance_count: number
  score_is_stale: boolean
  published_optimizer_run: {
    id: number
    run_number: number
    final_score: string | number | null
  } | null
  has_original_published_snapshot: boolean
}

type ShiftInstance = {
  id: number
  schedule_version: number
  date: string
  shift_template: number
  shift_template_name: string
  facility_short_name: string
  template_start_time: string
  template_end_time: string
  required_staffing: number
  assigned_count: number
  open_count: number
  is_open: boolean
  status: 'OPEN' | 'ASSIGNED'
  is_locked_open: boolean
  assignments: ShiftAssignment[]
}

type ShiftAssignment = {
  id: number
  physician: number
  physician_name: string
  assignment_source: 'MANUAL' | 'OPTIMIZER'
  is_locked: boolean
}

type EligiblePhysician = {
  id: number
  name: string
  already_assigned: boolean
  domain_eligible: boolean
  facility_eligible: boolean
  can_assign: boolean
  ineligibility_reason: string
}

type AssignmentContext = {
  shift_instance: ShiftInstance
  eligible_physicians: EligiblePhysician[]
}

type WorkloadContractAdjustment = {
  fte: number
  contract: string
  user_count: number
  contract_rules: Array<{
    period_type: string
    units: string
    minimum: number | null
    maximum: number | null
  }>
  original_block_minimum_hours: number | null
  original_block_maximum_hours: number | null
  effective_block_minimum_hours: number | null
  effective_block_maximum_hours: number | null
  minimum_adjustment_hours: number | null
  maximum_adjustment_hours: number | null
}

type OptimizerSummary = {
  optimizer_engine?: string
  message?: string
  optimizer_run_id?: number
  optimizer_run_number?: number
  seed?: number
  assignments_cleared?: number
  total_score: number
  initial_score?: number
  final_score?: number
  improvement_count?: number
  iterations_run?: number
  runtime_seconds?: number
  timed_out?: boolean
  stopped_reason?: string
  optimization_focus?: 'STANDARD' | 'DISTRIBUTION'
  unfilled_shift_count: number
  assignments_made: number
  candidate_rest_rejections?: number
  rest_violations_blocked?: number
  final_rest_violations?: number
  final_overlap_violations?: number
  final_duplicate_violations?: number
  final_overstaffed_violations?: number
  same_shift_violations_count?: number
  night_violations_count?: number
  total_night_shifts?: number
  max_nights_assigned_to_one_physician?: number
  night_fix_improvements?: number
  night_unresolved_reasons?: string[]
  score_breakdown?: {
    coverage_score: number
    workload_score: number
    underutilization_score?: number
    request_score: number
    rest_score: number
    overlap_score: number
    invalid_assignment_score?: number
    consecutive_days_score?: number
    same_shift_score?: number
    shift_rule_score?: number
    night_score?: number
    weekend_score?: number
    facility_distribution_score?: number
    total_score: number
  }
  proportionality?: {
    total: number
    facility: number
    time_of_day: number
    is_penalty: false
    unit?: 'PERCENT'
  }
  debug?: Record<string, unknown> | string
  request_violations_summary?: {
    violations: number
    rewards: number
  }
  workload_summary?: Array<{
    physician_id: number
    physician_name: string
    contract_name?: string | null
    assigned_hours: number
    assigned_shifts: number
    night_shifts?: number
    target_units: 'HOURS' | 'SHIFTS' | null
    target: number | null
    effective_workload_range?: {
      period_type: string
      period_start: string
      period_end: string
      units: 'HOURS' | 'SHIFTS'
      raw_min_value: number | null
      raw_max_value: number | null
      min_value: number | null
      max_value: number | null
      debug_warning?: string | null
    } | null
    deviation?: number
    deviation_direction?: string
    score_contribution?: number
  }>
}

type OptimizerRun = {
  id: number
  schedule_version: number
  run_number: number
  created_at: string
  created_by_name?: string | null
  started_at?: string | null
  live_best_score?: string | number | null
  status: 'RUNNING' | 'COMPLETED' | 'FAILED'
  seed: number | string | null
  initial_score: string | number | null
  final_score: string | number | null
  is_active: boolean
  is_published: boolean
  score_is_stale: boolean
  copied_from_run: number | null
  copied_from_run_number: number | null
  started_from_run: number | null
  started_from_run_number: number | null
  run_kind: 'OPTIMIZER' | 'OPTIMIZER_V2' | 'OPTIMIZER_V2_TEST' | 'OPTIMIZER_V3' | 'COPY' | 'BENCHMARK' | 'IMPORTED'
  locked_open_shift_instance_ids: number[]
  start_mode: OptimizerStartMode
  max_runtime_seconds: number
  optimization_focus: 'STANDARD' | 'DISTRIBUTION'
  runtime_seconds?: number | null
  optimizer_summary?: OptimizerSummary
  optimizer_debug?: OptimizerSummary['debug']
  notes?: string | null
  scheduler_comment?: string | null
  scheduler_comment_updated_at?: string | null
  scheduler_comment_updated_by_name?: string | null
  telemetry_group_id?: string | null
  is_internal_lane?: boolean
  lane_index?: number | null
  lane_prune_checkpoint_minutes?: number | null
  lane_group_winner?: boolean
  has_pending_manual_changes: boolean
}

type CalendarViolation = {
  violation_type: string
  dates_involved: string[]
  configured_limit: number | string | null
  actual_value: number | string | null
  penalty_amount: number
  explanation: string
}

type CalendarRequest = {
  id: number
  physician: number
  date: string
  request_scope: 'USER' | 'ADMIN'
  request_type: 'DAY_OFF' | 'SHIFT_OFF' | 'DAY_ON' | 'SHIFT_ON'
  weight: 'LOW' | 'MEDIUM' | 'HIGH' | 'FIXED'
  shift_template_details: Array<{
    id: number
    name: string
    facility_name: string
  }>
}

type ViolationReport = {
  users: Array<{
    user_id: number
    display_name: string
    violations: CalendarViolation[]
  }>
  requests?: CalendarRequest[]
}

type PopoverPosition = {
  left: number
  top?: number
  bottom?: number
  maxHeight: number
}

type OptimizerPreflight = {
  request_review?: {
    complete: boolean
    conflicts: Array<{
      dates: string[]
      reason: string
      requests: Array<{ id: number; date: string; physician: string; weight: string; type: string; shifts: string[] }>
      related_shifts: Array<{ date: string; shift: string; detail: string }>
    }>
  }
  status: 'ready' | 'conflict'
  has_conflicts: boolean
  conflict_count: number
  detail: string
  start_mode: OptimizerStartMode
  source_run_id: number | null
  source_run_number: number | null
  unresolved_requests: Array<{
    request_id: number
    physician_id: number
    physician: string
    date: string
    reason: string
  }>
  conflicts: Array<{
    shift_instance_id: number
    date: string
    facility: string
    shift: string
    required_staffing: number
    mandatory_assignments: number
    overstaffed_by: number
    contributors: Array<{
      physician_id: number
      physician: string
      sources: Array<{
        type: 'LOCKED_ASSIGNMENT' | 'MANUAL_ONLY_ASSIGNMENT' | 'AUTHORITATIVE_SHIFT_ON_REQUEST'
        label: string
        assignment_id?: number
        request_id?: number
        request_scope?: 'USER' | 'ADMIN'
        request_weight?: 'LOW' | 'MEDIUM' | 'HIGH' | 'FIXED'
      }>
    }>
  }>
}

type BuildContext = {
  schedule_block: ScheduleBlock
  can_manage_build_workspace: boolean
  can_view_preview: boolean
  can_publish_schedule: boolean
  default_optimizer_engine?: 'V2' | 'V3'
  atlas_v2_enabled: boolean
  atlas_v2_test_enabled?: boolean
  shift_generation_required: boolean
  entry_blocked_by_shift_changes?: boolean
  pending_shift_changes?: Array<{
    id: number
    revision: number
    change_type: 'ADDED' | 'UPDATED' | 'DELETED'
    shift_template_id: number
    shift_name: string
    changed_at: string
  }>
  domains: DomainOption[]
  versions: ScheduleVersion[]
  selected_version: ScheduleVersion | null
  optimizer_summary?: OptimizerSummary | null
  optimizer_runs?: OptimizerRun[]
  optimizer_capacity?: {
    limit: number
    running_count: number
    available_slots: number
    running_run_ids: number[]
    protected_source_run_ids: number[]
  }
  selected_optimizer_run?: OptimizerRun | null
  run_state?: {
    viewed_run_id: number | null
    active_run_id: number | null
    viewed_run_is_editable: boolean
    viewed_run_can_activate: boolean
    viewed_run_can_copy: boolean
    viewed_run_can_be_optimizer_source: boolean
  }
  shift_instances: ShiftInstance[]
  workload_feasibility?: {
    sum_effective_minimum_hours: number
    sum_effective_maximum_hours: number | null
    sum_achievable_minimum_hours: number
    sum_achievable_maximum_hours: number | null
    shift_hour_granularity: number | null
    total_available_scheduled_hours: number
    total_generated_required_hours: number
    manual_only_fixed_hours: number
    manual_only_fixed_shift_slots: number
    manual_only_physician_count: number
    available_minus_total_minimum: number
    total_maximum_minus_available: number | null
    status: 'minimum_infeasible' | 'maximum_infeasible' | 'aggregate_feasible'
    interpretation: string
    physicians_without_hour_ranges: string[]
    total_generated_shift_instances: number
    has_workload_hour_overrides: boolean
    workload_contract_adjustments: WorkloadContractAdjustment[]
    night_feasibility: {
      status: 'feasible' | 'penalty_unavoidable'
      fixed_manual_night_shifts: number
      scope_note: string
      periods: Array<{
        period_type: string
        period_start: string
        period_end: string
        required_night_shifts: number
        fixed_manual_night_shifts: number
        remaining_night_shifts: number
        remaining_minimum_night_shifts: number
        remaining_maximum_night_shifts: number | null
        status: 'feasible' | 'penalty_unavoidable'
        interpretation: string
        fixed_limit_violations?: Array<unknown>
        overlapping_rule_conflicts?: Array<unknown>
      }>
    }
    request_off_feasibility: {
      status: 'feasible' | 'infeasible'
      dates_checked: number
      interpretation: string
      scope_note: string
      affected_dates: Array<{
        date: string
        window_start: string
        window_end: string
        required_staffing: number
        maximum_staffable: number
        shortage: number
        physicians_requested_off: number
      }>
    }
    weekend_feasibility: {
      status: 'conflict_proven' | 'no_conflict_found'
      weekend_shift_slots: number
      fixed_weekend_shifts: number
      checked_rule_count: number
      conflicts: Array<{
        rule: string
        physician: string | null
        period_start: string
        period_end: string
        explanation: string
      }>
      volume_periods: Array<{
        period_type: 'MONTH' | 'SCHEDULE_BLOCK'
        period_start: string
        period_end: string
        required_weekend_assignments: number
        fixed_weekend_assignments: number
        remaining_weekend_assignments: number
        remaining_minimum_weekend_assignments: number
        remaining_maximum_weekend_assignments: number | null
        status: 'within_range' | 'minimum_excess' | 'maximum_shortfall' | 'range_conflict'
        range_adjustment: null | {
          direction: 'raise_range' | 'lower_range'
          required_change: number
          current_minimum: number
          current_maximum: number | null
          proposed_minimum: number
          proposed_maximum: number | null
          explanation: string
        }
        overlapping_rule_conflicts: Array<{
          physician: string
          effective_minimum: number
          effective_maximum: number
        }>
      }>
      interpretation: string
      scope_note: string
    }
    fte_adjustment_preview: {
      direction: 'increase_maximum' | 'decrease_minimum'
      required_adjustment_hours: number
      total_applicable_target_hours: number
      recommended_target_change_percent: number | null
      adjustment_hours_per_fte: number | null
      can_preview: boolean
      reason: string | null
      proposals: Array<{
        physician_id: number
        physician: string
        fte: number
        current_target_hours: number
        current_minimum_hours: number
        current_maximum_hours: number | null
        adjustment_hours: number
        proposed_target_hours: number
        proposed_minimum_hours: number
        proposed_maximum_hours: number | null
        proposed_bound_hours: number
      }>
    } | null
  } | null
}

type Props = {
  blockId: number
  onBack: () => void
}

const DEFAULT_OPTIMIZER_RUNTIME_MINUTES = 120
const OPTIMIZER_RUNTIME_STORAGE_KEY = 'atlas-optimizer-max-runtime-minutes'

function storedOptimizerRuntimeMinutes() {
  const stored = Number(window.localStorage.getItem(OPTIMIZER_RUNTIME_STORAGE_KEY))
  return Number.isInteger(stored) && stored >= 1 && stored <= 240
    ? stored
    : DEFAULT_OPTIMIZER_RUNTIME_MINUTES
}

function parseIsoDateToUtc(value: string) {
  const [year, month, day] = value.split('-').map(Number)
  return new Date(Date.UTC(year, month - 1, day))
}

function toIsoDateUtc(value: Date) {
  const year = value.getUTCFullYear()
  const month = String(value.getUTCMonth() + 1).padStart(2, '0')
  const day = String(value.getUTCDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

function startOfMonthUtc(value: Date) {
  return new Date(Date.UTC(value.getUTCFullYear(), value.getUTCMonth(), 1))
}

function endOfMonthUtc(value: Date) {
  return new Date(Date.UTC(value.getUTCFullYear(), value.getUTCMonth() + 1, 0))
}

function nightPeriodLabel(periodType: string, start: string, end: string) {
  const startDate = parseIsoDateToUtc(start)
  const endDate = parseIsoDateToUtc(end)
  if (periodType === 'MONTH') {
    return startDate.toLocaleDateString(undefined, { month: 'long', year: 'numeric', timeZone: 'UTC' })
  }
  if (periodType === 'WEEK') {
    return `Rolling 7 days · ${startDate.toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' })}–${endDate.toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' })}`
  }
  return `Full block · ${startDate.toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone: 'UTC' })}–${endDate.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric', timeZone: 'UTC' })}`
}

function monthLabel(value: Date) {
  return value.toLocaleDateString('en-US', {
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  })
}

function formatDate(value: string) {
  return parseIsoDateToUtc(value).toLocaleDateString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    timeZone: 'UTC',
  })
}

export function RequestFeasibilityNotice({ review }: { review: OptimizerPreflight['request_review'] }) {
  if (!review) return null
  return (
    <>
      {review.conflicts.length > 0 && (
        <section className="optimizer-preflight-conflicts" role="alert" aria-label="Request feasibility conflicts">
          <h3>Review conflicting High or Fixed requests</h3>
          <div className="optimizer-preflight-conflict-list">
            {review.conflicts.map((conflict) => (
              <article className="optimizer-preflight-conflict" key={conflict.requests.map(request => request.id).join('-')}>
                <div>
                  <strong>{conflict.dates.map(formatDate).join(' · ')}</strong>
                  <span>{conflict.reason}</span>
                </div>
                <ul>
                  {conflict.requests.map(request => (
                    <li key={request.id}>
                      <strong>{request.physician}</strong>
                      <span>{formatDate(request.date)} · {request.weight} {request.type}{request.shifts.length > 0 && ` · ${request.shifts.join(' or ')}`} · #{request.id}</span>
                    </li>
                  ))}
                  {conflict.related_shifts.map((shift, index) => (
                    <li key={index}>{formatDate(shift.date)} · {shift.shift} · {shift.detail}</li>
                  ))}
                </ul>
              </article>
            ))}
          </div>
        </section>
      )}
      {!review.complete && (
        <p role="status">The request feasibility check could not finish. Additional conflicts may exist.</p>
      )}
    </>
  )
}

function readableRequestType(value: CalendarRequest['request_type']) {
  return value
    .split('_')
    .map((part) => part.charAt(0) + part.slice(1).toLowerCase())
    .join(' ')
}

function formatTimestamp(value: string) {
  return new Date(value).toLocaleString('en-US', {
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
  })
}

function formatScore(value: string | number | null | undefined) {
  if (value === null || value === undefined || value === '') {
    return '-'
  }
  return Number(value).toFixed(1)
}

function formatDistribution(value: number, unit?: 'PERCENT') {
  return `${value.toFixed(1)}${unit === 'PERCENT' ? '%' : ''}`
}

function isCompletedOptimizerRun(run: OptimizerRun) {
  return run.status === 'COMPLETED'
}

function isTimedOutOptimizerRun(run: OptimizerRun) {
  const debug = run.optimizer_debug
  return Boolean(run.optimizer_summary?.timed_out || (typeof debug === 'object' && debug?.timed_out))
}

function optimizerRunStatusLabel(run: OptimizerRun) {
  if (isTimedOutOptimizerRun(run)) {
    return 'FAILED/TIMEOUT'
  }
  return run.status
}

function optimizerRunScoreLabel(run: OptimizerRun) {
  if (!isCompletedOptimizerRun(run)) {
    return run.final_score === null || run.final_score === undefined
      ? 'No final penalty'
      : `${formatScore(run.final_score)} partial penalty`
  }
  return `Final penalty ${formatScore(run.final_score)}`
}

function optimizerRunStartLabel(run: OptimizerRun) {
  if (run.run_kind === 'IMPORTED') return 'Imported schedule'
  if (run.start_mode === 'CURRENT_SCHEDULE') {
    return run.started_from_run_number
      ? `Started from Run ${run.started_from_run_number}`
      : 'Started from a saved schedule'
  }
  return run.start_mode === 'ORIGINAL_PUBLISHED_SCHEDULE'
    ? 'Started from original published schedule'
    : 'Fresh fill'
}

function optimizerRunLabel(run: OptimizerRun) {
  const copyLabel = run.copied_from_run_number ? ` - Copy of Run ${run.copied_from_run_number}` : ''
  const startLabel = optimizerRunStartLabel(run)
  const runtimeLabel = run.runtime_seconds == null
    ? ''
    : ` - total time ${formatRuntimeMinutes(run.runtime_seconds)}`
  const staleLabel = run.score_is_stale ? ' - stored under prior schedule/rules' : ''
  const publishedLabel = run.is_published ? ' - PUBLISHED' : ''
  const focusLabel = run.optimization_focus === 'DISTRIBUTION'
    ? ' - Facility/Shift distribution focus'
    : ''
  if (!isCompletedOptimizerRun(run)) {
    return `Run ${run.run_number}${publishedLabel}${focusLabel} - ${optimizerRunStatusLabel(run)} - ${formatTimestamp(run.created_at)}${runtimeLabel}${staleLabel}`
  }
  return `Run ${run.run_number}${publishedLabel}${copyLabel}${focusLabel} - ${startLabel} - starting penalty ${formatScore(run.initial_score)} - final penalty ${formatScore(run.final_score)} - ${formatTimestamp(run.created_at)}${runtimeLabel}${staleLabel}`
}

function formatRuntimeMinutes(runtimeSeconds: number) {
  const minutes = runtimeSeconds / 60
  const displayed = Number.isInteger(minutes) ? String(minutes) : minutes.toFixed(1)
  return `${displayed} ${minutes === 1 ? 'minute' : 'minutes'}`
}

export function optimizerRunIdsForDeleteVersion(
  runIds: number[],
  selectionVersionId: number | null,
  currentVersionId: number | null,
) {
  return selectionVersionId === currentVersionId ? runIds : []
}

function hourRangeLabel(minimum: number | null, maximum: number | null) {
  const value = (hours: number | null) => hours === null ? 'No limit' : `${hours.toFixed(1)}h`
  return `${value(minimum)}–${value(maximum)}`
}

function signedHourAdjustment(value: number | null) {
  if (value === null || Math.abs(value) < 0.0001) return 'No change'
  return `${value > 0 ? '+' : '−'}${Math.abs(value).toFixed(1)}h`
}

function contractWorkloadRuleLabel(adjustment: WorkloadContractAdjustment) {
  return adjustment.contract_rules.map((rule) => {
    const minimum = rule.minimum === null ? 'No min' : rule.minimum.toFixed(1)
    const maximum = rule.maximum === null ? 'No max' : rule.maximum.toFixed(1)
    return `${minimum}–${maximum} ${rule.units.toLowerCase()}/${rule.period_type.replace(/_/g, ' ').toLowerCase()}`
  }).join('; ') || 'No contract hour rule'
}

function WorkloadAdjustmentHover({
  adjustments,
  isResetting,
  resetDisabled,
  onReset,
}: {
  adjustments: WorkloadContractAdjustment[]
  isResetting: boolean
  resetDisabled: boolean
  onReset: () => void
}) {
  const hasAdjustments = adjustments.length > 0
  return (
    <div className="feasibility-compact-item workload-adjustment-compact-item">
      <strong
        className={hasAdjustments ? 'feasibility-adjustment-active' : ''}
        tabIndex={0}
      >
        Workload adjustments{hasAdjustments ? ` · ${adjustments.length}` : ''}
      </strong>
      <div
        className={`feasibility-hover-panel workload-adjustment-hover-panel${hasAdjustments ? ' workload-adjustment-hover-panel-active' : ''}`}
        role="dialog"
        aria-label="Block-specific Contract workload adjustments"
      >
        <h3>Block-specific Contract workload adjustments</h3>
        {hasAdjustments ? (
          <div className="workload-adjustment-hover-list">
            {adjustments.map((adjustment) => (
              <article key={`${adjustment.contract}-${adjustment.fte}-${adjustment.effective_block_minimum_hours}-${adjustment.effective_block_maximum_hours}`}>
                <h4>{adjustment.contract}</h4>
                <small>{adjustment.user_count} user{adjustment.user_count === 1 ? '' : 's'} · {adjustment.fte.toFixed(2)} FTE</small>
                <dl>
                  <div><dt>Permanent rule</dt><dd>{contractWorkloadRuleLabel(adjustment)}</dd></div>
                  <div><dt>Original block range</dt><dd>{hourRangeLabel(adjustment.original_block_minimum_hours, adjustment.original_block_maximum_hours)}</dd></div>
                  <div><dt>Block adjustment</dt><dd>Min {signedHourAdjustment(adjustment.minimum_adjustment_hours)} · Max {signedHourAdjustment(adjustment.maximum_adjustment_hours)}</dd></div>
                  <div><dt>Effective block range</dt><dd>{hourRangeLabel(adjustment.effective_block_minimum_hours, adjustment.effective_block_maximum_hours)}</dd></div>
                </dl>
              </article>
            ))}
          </div>
        ) : (
          <p>No block-specific workload adjustment is active. Permanent Contract workload rules apply unchanged.</p>
        )}
        <small>Only Contracts whose effective limits differ for this Schedule Version are shown.</small>
        {hasAdjustments && (
          <button type="button" className="secondary" disabled={resetDisabled} onClick={onReset}>
            {isResetting ? 'Resetting...' : 'Reset Block Adjustments'}
          </button>
        )}
      </div>
    </div>
  )
}

function formatElapsedTime(totalSeconds: number) {
  const hours = Math.floor(totalSeconds / 3600)
  const minutes = Math.floor((totalSeconds % 3600) / 60)
  const seconds = totalSeconds % 60
  const minuteSeconds = `${String(minutes).padStart(2, '0')}:${String(seconds).padStart(2, '0')}`
  return hours > 0 ? `${hours}:${minuteSeconds}` : minuteSeconds
}

function workloadRangeLabel(range: NonNullable<OptimizerSummary['workload_summary']>[number]['effective_workload_range']) {
  if (!range) {
    return 'No workload range'
  }
  const value = (item: number | null | undefined) => item === null || item === undefined ? '-' : item
  const units = range.units === 'HOURS' ? 'h' : ' shifts'
  return `${range.period_type} raw ${value(range.raw_min_value)}–${value(range.raw_max_value)}${units} · effective ${value(range.min_value)}–${value(range.max_value)}${units}`
}

function formatTime(value: string) {
  const [hoursRaw, minutesRaw] = value.split(':')
  const hours = Number(hoursRaw)
  const minutes = Number(minutesRaw)
  const suffix = hours < 12 ? 'a' : 'p'
  const hour = hours % 12 || 12
  return minutes === 0 ? `${hour}${suffix}` : `${hour}:${String(minutes).padStart(2, '0')}${suffix}`
}

function shiftLabel(instance: ShiftInstance) {
  const staffing = `${instance.assigned_count}/${instance.required_staffing}`
  const names = instance.assignments.map((assignment) => assignment.physician_name)
  const assignedLabel = names.length
    ? `${names[0]}${names.length > 1 ? ` +${names.length - 1}` : ''}`
    : ''
  const openLabel = instance.is_open ? 'Open ' : ''
  const lockedLabel = instance.is_locked_open || instance.assignments.some((assignment) => assignment.is_locked) ? 'Locked' : ''
  return [
    instance.facility_short_name,
    `${formatTime(instance.template_start_time)}-${formatTime(instance.template_end_time)}`,
    assignedLabel,
    lockedLabel,
    `${openLabel}${staffing}`,
  ].filter(Boolean).join(' ')
}

function monthGrid(month: Date, blockStart: Date, blockEnd: Date) {
  const first = startOfMonthUtc(month)
  const last = endOfMonthUtc(month)
  const cells: Array<{ key: string; date: Date | null; inRange: boolean }> = []

  for (let index = 0; index < first.getUTCDay(); index += 1) {
    cells.push({ key: `empty-${index}`, date: null, inRange: false })
  }

  for (let day = 1; day <= last.getUTCDate(); day += 1) {
    const date = new Date(Date.UTC(month.getUTCFullYear(), month.getUTCMonth(), day))
    cells.push({
      key: toIsoDateUtc(date),
      date,
      inRange: date >= blockStart && date <= blockEnd,
    })
  }

  return cells
}

function apiError(data: unknown, fallback: string) {
  if (!data || typeof data !== 'object') {
    return fallback
  }
  const payload = data as Record<string, unknown>
  if (typeof payload.detail === 'string') {
    return payload.detail
  }
  const messages = Object.entries(payload).flatMap(([field, value]) => {
    if (typeof value === 'string') {
      return `${field}: ${value}`
    }
    if (Array.isArray(value)) {
      return value.map((item) => `${field}: ${String(item)}`)
    }
    return []
  })
  return messages.join(' ') || fallback
}

const workspaceContextRequests = new Map<string, Promise<BuildContext>>()

function loadWorkspaceContext(url: string) {
  const existingRequest = workspaceContextRequests.get(url)
  if (existingRequest) {
    return existingRequest
  }

  const request = fetch(url, {
    credentials: 'include',
    cache: 'no-store',
  }).then(async (response) => {
    const data = await response.json().catch(() => null)
    if (!response.ok) {
      throw new StatusHttpError(response.status, apiError(data, 'Unable to load the Schedule Build Workspace.'))
    }
    return data as BuildContext
  })
  workspaceContextRequests.set(url, request)
  const clearRequest = () => {
    if (workspaceContextRequests.get(url) === request) {
      workspaceContextRequests.delete(url)
    }
  }
  void request.then(clearRequest, clearRequest)
  return request
}

function sortedPhysicianMatches(
  physicians: EligiblePhysician[],
  query: string,
) {
  const normalizedQuery = query.trim().toLocaleLowerCase()
  const alphaSort = (left: EligiblePhysician, right: EligiblePhysician) => (
    left.name.localeCompare(right.name, undefined, { sensitivity: 'base' })
  )

  if (!normalizedQuery) {
    return [...physicians].sort(alphaSort)
  }

  return physicians
    .filter((physician) => physician.name.toLocaleLowerCase().includes(normalizedQuery))
    .sort((left, right) => {
      const leftStarts = left.name.toLocaleLowerCase().startsWith(normalizedQuery)
      const rightStarts = right.name.toLocaleLowerCase().startsWith(normalizedQuery)
      if (leftStarts !== rightStarts) {
        return leftStarts ? -1 : 1
      }
      return alphaSort(left, right)
    })
}

export default function ScheduleBuildWorkspace({ blockId, onBack }: Props) {
  const [context, setContext] = useState<BuildContext | null>(null)
  const [selectedDomainId, setSelectedDomainId] = useState<number | null>(null)
  const [visibleMonth, setVisibleMonth] = useState<Date | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [isGenerating, setIsGenerating] = useState(false)
  const [isAcknowledgingShiftChanges, setIsAcknowledgingShiftChanges] = useState(false)
  const automaticGenerationKeyRef = useRef<string | null>(null)
  const [isLaunchingOptimizer, setIsLaunchingOptimizer] = useState(false)
  const [stoppingOptimizerRunIds, setStoppingOptimizerRunIds] = useState<number[]>([])
  const [optimizerClockMs, setOptimizerClockMs] = useState(() => Date.now())
  const [optimizerStartMode, setOptimizerStartMode] = useState<OptimizerStartSelection>('FRESH_FILL')
  const [optimizerSourceRunId, setOptimizerSourceRunId] = useState<number | null>(null)
  const [optimizerPreflight, setOptimizerPreflight] = useState<OptimizerPreflight | null>(null)
  const [isOptimizerPreflightLoading, setIsOptimizerPreflightLoading] = useState(false)
  const [optimizerMaxRuntimeMinutes, setOptimizerMaxRuntimeMinutes] = useState(storedOptimizerRuntimeMinutes)
  const [selectedOptimizerEngine, setSelectedOptimizerEngine] = useState<'V2' | 'V3' | undefined>()
  const defaultOptimizerEngine = context?.default_optimizer_engine ?? 'V2'
  const canSelectFallback = defaultOptimizerEngine === 'V3' && context?.atlas_v2_enabled
  const optimizerEngine = canSelectFallback && selectedOptimizerEngine ? selectedOptimizerEngine : defaultOptimizerEngine
  const [optimizerFocus, setOptimizerFocus] = useState<'STANDARD' | 'DISTRIBUTION'>('STANDARD')
  const [isRecalculatingScore, setIsRecalculatingScore] = useState(false)
  const [manualSaveAction, setManualSaveAction] = useState<'current' | 'new' | null>(null)
  const [isPreviewingRunId, setIsPreviewingRunId] = useState<number | null>(null)
  const [isPublishingRunId, setIsPublishingRunId] = useState<number | null>(null)
  const [isMovingBackToBuild, setIsMovingBackToBuild] = useState(false)
  const [deletingRunId, setDeletingRunId] = useState<number | null>(null)
  const [isBulkDeletingRuns, setIsBulkDeletingRuns] = useState(false)
  const [selectedRunIdsForDelete, setSelectedRunIdsForDelete] = useState<number[]>([])
  const [selectedRunDeleteVersionId, setSelectedRunDeleteVersionId] = useState<number | null>(null)
  const lastRunDeleteSelectionRef = useRef<number | null>(null)
  const [optimizerSummary, setOptimizerSummary] = useState<OptimizerSummary | null>(null)
  const [selectedOptimizerRunId, setSelectedOptimizerRunIdState] = useState<number | null>(null)
  const [showRunHistory, setShowRunHistory] = useState(false)
  const [showScoreDetails, setShowScoreDetails] = useState(false)
  const [schedulerCommentDraft, setSchedulerCommentDraft] = useState('')
  const [isSavingSchedulerComment, setIsSavingSchedulerComment] = useState(false)
  const [showWorkloadDetails, setShowWorkloadDetails] = useState(false)
  const [showOptimizerDebug, setShowOptimizerDebug] = useState(false)
  const [activeWorkspaceTab, setActiveWorkspaceTab] = useState<'workspace' | 'statistics'>('workspace')
  const [isApplyingWorkloadAdjustment, setIsApplyingWorkloadAdjustment] = useState(false)
  const [debugCopyStatus, setDebugCopyStatus] = useState<'idle' | 'copied' | 'failed'>('idle')
  const [summaryCopyStatus, setSummaryCopyStatus] = useState<'idle' | 'copied' | 'failed'>('idle')
  const [error, setError] = useState<string | null>(null)
  const [optimizerStatusError, setOptimizerStatusError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [assignmentContext, setAssignmentContext] = useState<AssignmentContext | null>(null)
  const [assignmentTarget, setAssignmentTarget] = useState<ShiftInstance | null>(null)
  const [isAssignmentLoading, setIsAssignmentLoading] = useState(false)
  const [isAssignmentSaving, setIsAssignmentSaving] = useState(false)
  const [assignmentError, setAssignmentError] = useState<string | null>(null)
  const [physicianSearch, setPhysicianSearch] = useState('')
  const [editingAssignmentId, setEditingAssignmentId] = useState<number | null>(null)
  const [selectedPhysicianId, setSelectedPhysicianId] = useState<number | null>(null)
  const [calendarPhysicianId, setCalendarPhysicianId] = useState<number | null>(null)
  const [calendarViolationReport, setCalendarViolationReport] = useState<ViolationReport | null>(null)
  const [calendarViolationError, setCalendarViolationError] = useState<string | null>(null)
  const [isCalendarViolationLoading, setIsCalendarViolationLoading] = useState(false)
  const [isUnlockingPhysicianShifts, setIsUnlockingPhysicianShifts] = useState(false)
  const [lockAssignment, setLockAssignment] = useState(false)
  const [lockOpen, setLockOpen] = useState(false)
  const [popoverPosition, setPopoverPosition] = useState<PopoverPosition | null>(null)
  const assignmentPopoverRef = useRef<HTMLDivElement | null>(null)
  const assignmentTriggerRef = useRef<HTMLButtonElement | null>(null)
  const assignmentLoadIdRef = useRef(0)
  const selectedOptimizerRunIdRef = useRef<number | null>(null)

  const setSelectedOptimizerRunId = (runId: number | null) => {
    selectedOptimizerRunIdRef.current = runId
    setSelectedOptimizerRunIdState(runId)
  }

  useEffect(() => {
    if (
      Number.isInteger(optimizerMaxRuntimeMinutes)
      && optimizerMaxRuntimeMinutes >= 1
      && optimizerMaxRuntimeMinutes <= 240
    ) {
      window.localStorage.setItem(
        OPTIMIZER_RUNTIME_STORAGE_KEY,
        String(optimizerMaxRuntimeMinutes),
      )
    }
  }, [optimizerMaxRuntimeMinutes])

  const closeAssignments = () => {
    assignmentLoadIdRef.current += 1
    setAssignmentTarget(null)
    setAssignmentContext(null)
    setAssignmentError(null)
    setPhysicianSearch('')
    setEditingAssignmentId(null)
    setSelectedPhysicianId(null)
    setLockAssignment(false)
    setLockOpen(false)
    setPopoverPosition(null)
    assignmentTriggerRef.current = null
  }

  const updateOptimizerRunUrl = (runId: number | null) => {
    const url = new URL(window.location.href)
    if (runId) {
      url.searchParams.set('optimizer_run_id', String(runId))
    } else {
      url.searchParams.delete('optimizer_run_id')
    }
    window.history.replaceState(null, '', `${url.pathname}${url.search}`)
  }

  const copyTextToClipboard = async (text: string) => {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text)
      return
    }

    const textArea = document.createElement('textarea')
    textArea.value = text
    textArea.setAttribute('readonly', 'true')
    textArea.style.position = 'fixed'
    textArea.style.left = '-9999px'
    textArea.style.top = '0'
    document.body.appendChild(textArea)
    textArea.focus()
    textArea.select()
    const copied = document.execCommand('copy')
    document.body.removeChild(textArea)
    if (!copied) {
      throw new Error('Copy command failed.')
    }
  }

  const debugJsonText = () => {
    if (!optimizerSummary?.debug) {
      return ''
    }
    return typeof optimizerSummary.debug === 'string'
      ? optimizerSummary.debug
      : JSON.stringify(optimizerSummary.debug, null, 2)
  }

  const scoreSummaryText = () => {
    if (!optimizerSummary) {
      return ''
    }
    const breakdown = optimizerSummary.score_breakdown
    const debug = typeof optimizerSummary.debug === 'string' ? {} : optimizerSummary.debug ?? {}
    const rows = [
      ['run id', optimizerSummary.optimizer_run_id ?? selectedOptimizerRunId ?? ''],
      ['seed', optimizerSummary.seed ?? debug.seed ?? ''],
      ['starting penalty', optimizerSummary.initial_score ?? optimizerSummary.total_score],
      ['final penalty', optimizerSummary.final_score ?? optimizerSummary.total_score],
      ['iterations', optimizerSummary.iterations_run ?? (optimizerSummary.optimizer_engine === 'V3' ? '' : 0)],
      ['runtime seconds', optimizerSummary.runtime_seconds ?? debug.runtime_seconds ?? ''],
      ['request score', breakdown?.request_score ?? 0],
      ['workload score', breakdown?.workload_score ?? 0],
      ['night score', breakdown?.night_score ?? 0],
      ['same shift score', breakdown?.same_shift_score ?? 0],
      ['shift rule score', breakdown?.shift_rule_score ?? 0],
      ['coverage score', breakdown?.coverage_score ?? 0],
      ['rest / overlap score', `${breakdown?.rest_score ?? 0} / ${breakdown?.overlap_score ?? 0}`],
      ['unfilled shifts', optimizerSummary.unfilled_shift_count],
      ['assignments made', optimizerSummary.assignments_made],
      ['timed out', optimizerSummary.timed_out ?? debug.timed_out ?? false],
      ['stopped reason', optimizerSummary.stopped_reason ?? debug.stopped_reason ?? ''],
    ]
    return rows.map(([label, value]) => `${label}: ${String(value)}`).join('\n')
  }

  const copyOptimizerDebug = async () => {
    try {
      await copyTextToClipboard(debugJsonText())
      setDebugCopyStatus('copied')
      window.setTimeout(() => setDebugCopyStatus('idle'), 1600)
    } catch {
      setDebugCopyStatus('failed')
    }
  }

  const copyScoreSummary = async () => {
    try {
      await copyTextToClipboard(scoreSummaryText())
      setSummaryCopyStatus('copied')
      window.setTimeout(() => setSummaryCopyStatus('idle'), 1600)
    } catch {
      setSummaryCopyStatus('failed')
    }
  }

  const resetLegacyWorkloadAdjustment = async () => {
    const version = context?.selected_version
    if (!version) return
    try {
      setIsApplyingWorkloadAdjustment(true)
      setError(null)
      setNotice(null)
      const response = await fetch(`${API_BASE}/schedule-versions/${version.id}/workload-hour-adjustment/`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ reset: true }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to adjust Schedule Block workload limits.'))
      setNotice(data.detail)
      await fetchContext(version.id, { optimizerRunId: selectedOptimizerRunIdRef.current })
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : 'Unable to adjust Schedule Block workload limits.')
    } finally {
      setIsApplyingWorkloadAdjustment(false)
    }
  }

  const fetchContext = async (
    versionId?: number,
    options: { preserveError?: boolean; quiet?: boolean; rethrow?: boolean; optimizerRunId?: number | null; deferFeasibility?: boolean } = {},
  ) => {
    try {
      if (!options.quiet) {
        setIsLoading(true)
      }
      if (!options.preserveError) {
        setError(null)
      }
      const params = new URLSearchParams()
      if (versionId) {
        params.set('version_id', String(versionId))
      }
      const requestedOptimizerRunId = (
        options.optimizerRunId !== undefined
          ? options.optimizerRunId
          : selectedOptimizerRunIdRef.current
      )
      if (requestedOptimizerRunId) {
        params.set('optimizer_run_id', String(requestedOptimizerRunId))
      }
      if (options.deferFeasibility) {
        params.set('include_workload_feasibility', 'false')
      }
      const query = params.toString() ? `?${params.toString()}` : ''
      console.info('Fetching workspace for optimizer_run_id', requestedOptimizerRunId ?? 'active/default')
      const nextContext = await loadWorkspaceContext(
        `${API_BASE}/schedule-blocks/${blockId}/build/${query}`,
      )
      setContext(nextContext)
      setOptimizerSummary(nextContext.optimizer_summary ?? null)
      const completedRuns = (nextContext.optimizer_runs ?? []).filter(isCompletedOptimizerRun)
      setOptimizerSourceRunId((current) => (
        nextContext.selected_version?.published_optimizer_run?.id
        ?? nextContext.run_state?.active_run_id
        ?? (completedRuns.some((run) => run.id === current) ? current : null)
        ?? nextContext.selected_optimizer_run?.id
        ?? completedRuns[0]?.id
        ?? null
      ))
      const returnedRunId = nextContext.selected_optimizer_run?.id ?? null
      if (requestedOptimizerRunId !== undefined || selectedOptimizerRunIdRef.current === null) {
        setSelectedOptimizerRunId(returnedRunId)
      }
      if (requestedOptimizerRunId !== undefined && returnedRunId !== requestedOptimizerRunId) {
        updateOptimizerRunUrl(returnedRunId)
      }
      if (
        options.deferFeasibility
        && nextContext.selected_version
        && !nextContext.schedule_block.published_at
      ) {
        const feasibilityVersionId = nextContext.selected_version.id
        const feasibilityParams = new URLSearchParams()
        if (returnedRunId) {
          feasibilityParams.set('optimizer_run_id', String(returnedRunId))
        }
        const feasibilityQuery = feasibilityParams.toString()
          ? `?${feasibilityParams.toString()}`
          : ''
        void fetch(
          `${API_BASE}/schedule-versions/${feasibilityVersionId}/workload-feasibility/${feasibilityQuery}`,
          { credentials: 'include' },
        ).then(async (response) => {
          const data = await response.json().catch(() => null)
          if (!response.ok) throw new Error(apiError(data, 'Unable to refresh workload feasibility.'))
          setContext((current) => (
            current?.selected_version?.id === feasibilityVersionId
            && (current.selected_optimizer_run?.id ?? null) === returnedRunId
              ? { ...current, workload_feasibility: data }
              : current
          ))
        }).catch(() => {
          // The schedule is already usable; a later workspace refresh retries feasibility.
        })
      }
      setSelectedDomainId(
        nextContext.selected_version?.domain
        ?? nextContext.domains[0]?.id
        ?? null,
      )
      setVisibleMonth(startOfMonthUtc(parseIsoDateToUtc(nextContext.schedule_block.start_date)))
      return nextContext
    } catch (loadError) {
      if (!options.preserveError) {
        setError(loadError instanceof Error ? loadError.message : 'Unable to load the Schedule Build Workspace.')
      }
      if (options.rethrow) {
        throw loadError
      }
    } finally {
      if (!options.quiet) {
        setIsLoading(false)
      }
    }
  }

  const acknowledgeShiftChanges = async () => {
    try {
      setIsAcknowledgingShiftChanges(true)
      setError(null)
      const response = await fetch(`${API_BASE}/schedule-blocks/${blockId}/build/acknowledge-shift-changes/`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to acknowledge Shift Builder changes.'))
      setNotice(data?.detail ?? 'Shift Builder changes were applied.')
      await fetchContext(undefined, { optimizerRunId: null })
    } catch (acknowledgeError) {
      setError(acknowledgeError instanceof Error ? acknowledgeError.message : 'Unable to acknowledge Shift Builder changes.')
    } finally {
      setIsAcknowledgingShiftChanges(false)
    }
  }

  const runningOptimizerRuns = (context?.optimizer_runs ?? []).filter((run) => run.status === 'RUNNING')
  const runningOptimizerRunIds = runningOptimizerRuns.map((run) => run.id).join(',')
  const activeOptimizerSearches = Object.values(
    runningOptimizerRuns.reduce<Record<string, OptimizerRun[]>>((groups, run) => {
      const key = run.telemetry_group_id ?? `run-${run.id}`
      groups[key] = [...(groups[key] ?? []), run]
      return groups
    }, {}),
  )

  useEffect(() => {
    const versionId = context?.selected_version?.id
    if (!versionId || !runningOptimizerRuns.length) return
    const polledGroupIds = new Set(
      runningOptimizerRuns.flatMap((run) => run.telemetry_group_id ? [run.telemetry_group_id] : []),
    )
    setOptimizerStatusError(null)
    return startOptimizerStatusPolling(async (signal) => {
      const responses = await Promise.all(runningOptimizerRuns.map(async (currentRun) => {
        const response = await fetch(`${API_BASE}/optimizer-runs/${currentRun.id}/?compact=1`, {
          credentials: 'include', cache: 'no-store', signal,
        })
        // Group cleanup deletes temporary lane rows as soon as the public
        // winner is promoted. A missing polled row is therefore a normal
        // completion handoff, even if this browser loaded before the lane
        // was marked as internal.
        if (response.status === 404) return null
        const run = await response.json().catch(() => null) as OptimizerRun | null
        if (!response.ok) throw new StatusHttpError(response.status, apiError(run, 'Unable to refresh optimizer status.'))
        if (!run) throw new Error('Invalid optimizer status response.')
        return run
      }))
      if (signal.aborted) return
      if (responses.some((run) => run === null)) {
        const refreshedContext = await fetchContext(versionId, {
          preserveError: true,
          rethrow: true,
          quiet: true,
          // A missing temporary lane means group finalization has committed.
          // Load the active/default run so the promoted public winner replaces
          // the source run in both page state and the URL.
          optimizerRunId: null,
        })
        if (signal.aborted) return
        if (refreshedContext) {
          const refreshedRunningRuns = (refreshedContext.optimizer_runs ?? []).filter(
            (run) => run.status === 'RUNNING',
          )
          if (!refreshedRunningRuns.length) {
            const promotedWinner = (refreshedContext.optimizer_runs ?? []).find(
              (run) => (
                run.lane_group_winner
                && (!run.telemetry_group_id || polledGroupIds.has(run.telemetry_group_id))
              ),
            )
            setNotice(
              promotedWinner
                ? `Optimizer Run ${promotedWinner.run_number} completed.`
                : 'Optimizer search completed.',
            )
            setError((current) => (
              current?.includes('No OptimizerRun matches the given query')
                ? null
                : current
            ))
          }
        }
        return
      }
      const finishedRuns = responses.filter((run) => run && run.status !== 'RUNNING') as OptimizerRun[]
      if (finishedRuns.length) {
        setStoppingOptimizerRunIds((ids) => ids.filter((id) => !finishedRuns.some((run) => run.id === id)))
        const publicFinishedRuns = finishedRuns.filter((run) => !run.is_internal_lane)
        if (!publicFinishedRuns.length) {
          // A lane can become terminal just before the worker promotes the
          // group winner and deletes its temporary rows. Keep polling the
          // same lane IDs until cleanup returns 404, but continue applying
          // live scores from every lane that is still searching.
          setContext((current) => current ? {
            ...current,
            optimizer_runs: mergeOptimizerPollResults(
              current.optimizer_runs ?? [], responses,
            ),
          } : current)
          return
        }
        const refreshedContext = await fetchContext(versionId, {
          preserveError: true,
          rethrow: true,
          quiet: true,
          optimizerRunId: null,
        })
        if (signal.aborted) return
        const promotedWinner = (refreshedContext?.optimizer_runs ?? []).find(
          (run) => run.lane_group_winner && run.telemetry_group_id && polledGroupIds.has(run.telemetry_group_id),
        )
        const failed = publicFinishedRuns.find((run) => run.status === 'FAILED')
        if (failed) {
          setError(failed.notes
            ? `Optimizer Run ${failed.run_number} did not complete. ${failed.notes}`
            : `Optimizer Run ${failed.run_number} did not complete. No failure reason was recorded.`)
        } else if (promotedWinner) {
          setNotice(`Optimizer Run ${promotedWinner.run_number} completed.`)
        } else {
          setNotice(
            publicFinishedRuns
              .map((run) => `Optimizer Run ${run.run_number} completed.`)
              .join(' '),
          )
        }
        return
      }
      setContext((current) => current ? {
        ...current,
        optimizer_runs: mergeOptimizerPollResults(
          current.optimizer_runs ?? [], responses,
        ),
      } : current)
    }, setOptimizerStatusError)
  // IDs deliberately represent the polling set; score updates must not recreate the interval.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [context?.selected_version?.id, runningOptimizerRunIds])

  useEffect(() => {
    if (!shouldTickOptimizerClock(runningOptimizerRuns)) return
    setOptimizerClockMs(Date.now())
    const timer = window.setInterval(() => setOptimizerClockMs(Date.now()), 1000)
    return () => window.clearInterval(timer)
  }, [runningOptimizerRunIds])

  useEffect(() => {
    const versionId = context?.selected_version?.id
    if (!versionId || !context.shift_instances.length || context.schedule_block.published_at) {
      setOptimizerPreflight(null)
      return
    }
    let cancelled = false
    const sourceRunId = optimizerStartMode === 'CURRENT_SCHEDULE'
      || optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
      ? optimizerSourceRunId
      : optimizerStartMode === 'FRESH_FILL'
        ? context.selected_optimizer_run?.id ?? null
        : null
    setIsOptimizerPreflightLoading(true)
    const timer = window.setTimeout(() => {
      void fetch(`${API_BASE}/schedule-versions/${versionId}/optimizer-preflight/`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          start_mode: optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
            ? 'CURRENT_SCHEDULE'
            : optimizerStartMode,
          source_run_id: optimizerStartMode === 'CURRENT_SCHEDULE'
            || optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
            ? sourceRunId
            : null,
          currently_viewed_run_id: optimizerStartMode === 'FRESH_FILL' ? sourceRunId : null,
        }),
      })
        .then(async (response) => {
          const data = await response.json().catch(() => null)
          if (!response.ok) throw new Error(apiError(data, 'Unable to check mandatory assignment conflicts.'))
          if (!cancelled) setOptimizerPreflight(data as OptimizerPreflight)
        })
        .catch((preflightError) => {
          if (!cancelled) {
            setOptimizerPreflight(null)
            setError(preflightError instanceof Error
              ? preflightError.message
              : 'Unable to check mandatory assignment conflicts.')
          }
        })
        .finally(() => {
          if (!cancelled) setIsOptimizerPreflightLoading(false)
        })
    }, 75)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [
    context?.selected_version?.id,
    context?.selected_optimizer_run?.id,
    context?.shift_instances,
    context?.schedule_block.published_at,
    optimizerSourceRunId,
    optimizerStartMode,
  ])

  const moveBackToBuild = async () => {
    const confirmed = window.confirm(
      'Move this schedule block back to BUILD? Users will no longer be viewing it as preview, and scheduler edits/optimization will be enabled again.',
    )
    if (!confirmed) return

    try {
      setError(null)
      setNotice(null)
      setIsMovingBackToBuild(true)
      const response = await fetch(`${API_BASE}/schedule-blocks/${blockId}/move-back-to-build/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({}),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to move Schedule Block back to BUILD.'))
      await fetchContext(context?.selected_version?.id, { quiet: true, preserveError: true })
      setNotice('Schedule Block moved back to BUILD. Scheduler edits and optimization are enabled again.')
    } catch (moveError) {
      setError(moveError instanceof Error ? moveError.message : 'Unable to move Schedule Block back to BUILD.')
    } finally {
      setIsMovingBackToBuild(false)
    }
  }

  const selectedOptimizerRun = context?.selected_optimizer_run ?? null
  const allOptimizerRuns = context?.optimizer_runs ?? []
  const finalizedLaneGroupIds = new Set(
    allOptimizerRuns
      .filter((run) => run.lane_group_winner && run.telemetry_group_id)
      .map((run) => run.telemetry_group_id as string),
  )
  const optimizerRuns = allOptimizerRuns.filter((run) => (
    !run.is_internal_lane
    && (
      !run.telemetry_group_id
      || !finalizedLaneGroupIds.has(run.telemetry_group_id)
      || run.lane_group_winner
    )
  ))
  const isOptimizing = runningOptimizerRuns.length > 0
  const optimizerCapacity = context?.optimizer_capacity ?? {
    limit: 1,
    running_count: runningOptimizerRuns.length,
    available_slots: runningOptimizerRuns.length ? 0 : 1,
    running_run_ids: runningOptimizerRuns.map((run) => run.id),
    protected_source_run_ids: [],
  }
  const completedOptimizerRuns = optimizerRuns.filter(isCompletedOptimizerRun)
  const optimizerSourceRun = completedOptimizerRuns.find((run) => run.id === optimizerSourceRunId) ?? null
  const selectedRunForActions = completedOptimizerRuns.find((run) => run.id === selectedOptimizerRunId)
    ?? selectedOptimizerRun

  useEffect(() => {
    setSchedulerCommentDraft(selectedRunForActions?.scheduler_comment ?? '')
  }, [selectedRunForActions?.id, selectedRunForActions?.scheduler_comment])

  const saveSchedulerComment = async () => {
    if (!selectedRunForActions?.is_active || !isCompletedOptimizerRun(selectedRunForActions)) return
    try {
      setIsSavingSchedulerComment(true)
      setError(null)
      setNotice(null)
      const response = await fetch(`${API_BASE}/optimizer-runs/${selectedRunForActions.id}/`, {
        method: 'PATCH',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ scheduler_comment: schedulerCommentDraft }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to save scheduler comment.'))
      const updatedRun = data as OptimizerRun
      setSchedulerCommentDraft(updatedRun.scheduler_comment ?? '')
      setContext((current) => current ? {
        ...current,
        optimizer_runs: (current.optimizer_runs ?? []).map((run) => (
          run.id === updatedRun.id ? { ...run, ...updatedRun } : run
        )),
        selected_optimizer_run: current.selected_optimizer_run?.id === updatedRun.id
          ? { ...current.selected_optimizer_run, ...updatedRun }
          : current.selected_optimizer_run,
      } : current)
      setNotice(updatedRun.scheduler_comment ? 'Scheduler comment saved.' : 'Scheduler comment cleared.')
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Unable to save scheduler comment.')
    } finally {
      setIsSavingSchedulerComment(false)
    }
  }
  const recalculateTargetRun = optimizerRecalculateTarget(
    optimizerStartMode,
    optimizerSourceRun,
    selectedRunForActions,
  )
  const viewedOptimizerRunId = context?.run_state?.viewed_run_id ?? selectedOptimizerRunId

  const runDeleteProtectionReason = (run: OptimizerRun) => {
    if (run.is_published) return 'Unpublish this Schedule Block before changing its published run.'
    if (run.is_active) return 'Select another run before deleting the active run.'
    if (run.id === viewedOptimizerRunId) return 'Select another run before deleting this run.'
    if (run.status === 'RUNNING') return 'Running optimizer runs cannot be deleted.'
    if (optimizerCapacity.protected_source_run_ids.includes(run.id)) {
      return 'This run is the starting schedule for an optimizer currently in progress.'
    }
    return null
  }
  const selectedVersionId = context?.selected_version?.id ?? null
  const selectedRunIdsForCurrentVersion = optimizerRunIdsForDeleteVersion(
    selectedRunIdsForDelete,
    selectedRunDeleteVersionId,
    selectedVersionId,
  )
  const eligibleSelectedRunIds = selectedRunIdsForCurrentVersion.filter((runId) => {
    const run = optimizerRuns.find((item) => item.id === runId)
    return Boolean(run && !runDeleteProtectionReason(run))
  })

  const removeOptimizerRunsFromLocalHistory = (runIds: number[]) => {
    const deletedRunIds = new Set(runIds)
    const remainingRuns = optimizerRuns.filter((run) => !deletedRunIds.has(run.id))
    setContext((current) => current ? {
      ...current,
      optimizer_runs: (current.optimizer_runs ?? []).filter(
        (run) => !deletedRunIds.has(run.id),
      ),
    } : current)
    setOptimizerSourceRunId((current) => (
      current !== null && deletedRunIds.has(current)
        ? remainingRuns.find(isCompletedOptimizerRun)?.id ?? null
        : current
    ))
  }

  const updateRunDeleteSelection = (runId: number, checked: boolean, shiftKey: boolean) => {
    const versionId = context?.selected_version?.id ?? null
    if (versionId === null) return
    const anchorRunId = lastRunDeleteSelectionRef.current
    const currentIndex = optimizerRuns.findIndex((run) => run.id === runId)
    const anchorIndex = anchorRunId == null
      ? -1
      : optimizerRuns.findIndex((run) => run.id === anchorRunId)
    const rangeIds = shiftKey && currentIndex >= 0 && anchorIndex >= 0
      ? optimizerRuns
        .slice(Math.min(currentIndex, anchorIndex), Math.max(currentIndex, anchorIndex) + 1)
        .filter((run) => !runDeleteProtectionReason(run))
        .map((run) => run.id)
      : [runId]

    setSelectedRunIdsForDelete((current) => {
      const next = new Set(
        selectedRunDeleteVersionId === versionId ? current : [],
      )
      rangeIds.forEach((id) => checked ? next.add(id) : next.delete(id))
      return [...next]
    })
    setSelectedRunDeleteVersionId(versionId)
    lastRunDeleteSelectionRef.current = runId
  }

  const selectOptimizerRun = async (run: OptimizerRun) => {
    if (!isCompletedOptimizerRun(run)) {
      return
    }
    if (
      selectedRunForActions?.has_pending_manual_changes
      && selectedRunForActions.id !== run.id
    ) {
      setError('Save the manual changes to the current run before selecting another run.')
      return
    }
    try {
      closeAssignments()
      setError(null)
      setNotice(null)
      if (
        context?.schedule_block.build_status === 'BUILD'
        && context.selected_version?.status === 'BUILD'
        && context.can_manage_build_workspace
        && !run.is_active
        && !isOptimizing
      ) {
        const response = await fetch(`${API_BASE}/optimizer-runs/${run.id}/activate/`, {
          method: 'POST',
          credentials: 'include',
        })
        const data = await response.json().catch(() => null)
        if (!response.ok) {
          throw new Error(apiError(data, 'Unable to select optimizer run.'))
        }
      }
      setSelectedOptimizerRunId(run.id)
      updateOptimizerRunUrl(run.id)
      await fetchContext(run.schedule_version, {
        optimizerRunId: run.id,
        quiet: true,
        deferFeasibility: true,
      })
      setNotice(`Run ${run.run_number} selected.`)
    } catch (viewError) {
      setError(viewError instanceof Error ? viewError.message : 'Unable to select optimizer run.')
    }
  }

  const publishOptimizerRun = async (run: OptimizerRun) => {
    const versionId = context?.selected_version?.id
    if (!context || !versionId || context.schedule_block.build_status !== 'PREVIEW') {
      setError('The Schedule Block must be in PREVIEW before a run can be published.')
      return
    }
    const sendPublish = (acknowledgeOverlap: boolean) => fetch(
      `${API_BASE}/schedule-blocks/${context.schedule_block.id}/publish/`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({
          optimizer_run_id: run.id,
          acknowledge_overlap: acknowledgeOverlap,
        }),
      },
    )
    try {
      setIsPublishingRunId(run.id)
      setError(null)
      setNotice(null)
      let response = await sendPublish(false)
      let data = await response.json().catch(() => null)
      if (response.status === 409 && data?.requires_acknowledgement && data?.warning) {
        const acknowledged = window.confirm(data.warning)
        if (!acknowledged) return
        response = await sendPublish(true)
        data = await response.json().catch(() => null)
      }
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to publish this optimizer run.'))
      }
      setNotice(`Run ${run.run_number} is now the published schedule.`)
      await fetchContext(versionId, { optimizerRunId: run.id, quiet: true, preserveError: true })
    } catch (publishError) {
      setError(publishError instanceof Error ? publishError.message : 'Unable to publish this optimizer run.')
    } finally {
      setIsPublishingRunId(null)
    }
  }

  const previewOptimizerRun = async (run: OptimizerRun) => {
    const versionId = context?.selected_version?.id
    if (!context || !versionId || !['PRE_BUILD', 'BUILD'].includes(context.schedule_block.build_status)) {
      setError('Return the Schedule Block to BUILD before selecting a run for Preview.')
      return
    }
    try {
      setIsPreviewingRunId(run.id)
      setError(null)
      setNotice(null)
      const response = await fetch(
        `${API_BASE}/schedule-blocks/${context.schedule_block.id}/enter-preview/`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
          body: JSON.stringify({ optimizer_run_id: run.id }),
        },
      )
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to preview this optimizer run.'))
      }
      setNotice(`Run ${run.run_number} is now in Preview.`)
      setSelectedOptimizerRunId(run.id)
      updateOptimizerRunUrl(run.id)
      await fetchContext(versionId, { optimizerRunId: run.id, quiet: true, preserveError: true })
    } catch (previewError) {
      setError(previewError instanceof Error ? previewError.message : 'Unable to preview this optimizer run.')
    } finally {
      setIsPreviewingRunId(null)
    }
  }

  const deleteOptimizerRun = async (run: OptimizerRun) => {
    const versionId = context?.selected_version?.id
    if (!versionId) {
      return
    }
    const protectionReason = runDeleteProtectionReason(run)
    if (protectionReason) {
      setError(protectionReason)
      return
    }
    const confirmed = window.confirm(
      `Delete optimizer run ${run.run_number}? This removes only that optimizer run and its optimizer-owned assignments. Schedule versions and other runs are preserved.`,
    )
    if (!confirmed) {
      return
    }
    try {
      closeAssignments()
      setDeletingRunId(run.id)
      setError(null)
      setNotice(null)
      const viewedQuery = viewedOptimizerRunId ? `?viewed_run_id=${viewedOptimizerRunId}` : ''
      const response = await fetch(`${API_BASE}/optimizer-runs/${run.id}/${viewedQuery}`, {
        method: 'DELETE',
        credentials: 'include',
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to delete optimizer run.'))
      }
      const nextRunId = data?.next_viewed_run_id ?? viewedOptimizerRunId ?? null
      setSelectedRunIdsForDelete((current) => current.filter((id) => id !== run.id))
      setSelectedOptimizerRunId(nextRunId)
      updateOptimizerRunUrl(nextRunId)
      removeOptimizerRunsFromLocalHistory([run.id])
      setNotice(data?.message ?? `Run ${run.run_number} deleted.`)
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Unable to delete optimizer run.')
    } finally {
      setDeletingRunId(null)
    }
  }

  const bulkDeleteOptimizerRuns = async () => {
    const versionId = context?.selected_version?.id
    if (!versionId || eligibleSelectedRunIds.length === 0) {
      setError('Select at least one eligible inactive optimizer run to delete.')
      return
    }
    const confirmed = window.confirm(
      `Delete ${eligibleSelectedRunIds.length} selected optimizer run${eligibleSelectedRunIds.length === 1 ? '' : 's'}? This removes only those optimizer runs and their optimizer-owned assignments.`,
    )
    if (!confirmed) return
    try {
      closeAssignments()
      setIsBulkDeletingRuns(true)
      setError(null)
      setNotice(null)
      const response = await fetch(
        `${API_BASE}/schedule-versions/${versionId}/optimizer-runs/bulk-delete/`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
          body: JSON.stringify({
            run_ids: eligibleSelectedRunIds,
            viewed_run_id: viewedOptimizerRunId,
          }),
        },
      )
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to delete selected optimizer runs.'))
      const nextRunId = data?.next_viewed_run_id ?? viewedOptimizerRunId ?? null
      const deletedRunIds = Array.isArray(data?.deleted_run_ids)
        ? data.deleted_run_ids as number[]
        : []
      setSelectedRunIdsForDelete([])
      setSelectedOptimizerRunId(nextRunId)
      updateOptimizerRunUrl(nextRunId)
      removeOptimizerRunsFromLocalHistory(deletedRunIds)
      const deletedCount = deletedRunIds.length
      const skippedRows = Array.isArray(data?.skipped_run_ids) ? data.skipped_run_ids : []
      const skippedDetails = skippedRows.map((row: { id: number, reason: string }) => {
        const matchingRun = optimizerRuns.find((run) => run.id === row.id)
        const runLabel = matchingRun
          ? `Run ${matchingRun.run_number}`
          : `Run record ${row.id}`
        return `${runLabel}: ${row.reason.replace(/_/g, ' ')}`
      }).join('; ')
      setNotice(
        skippedRows.length
          ? `Deleted ${deletedCount} optimizer run${deletedCount === 1 ? '' : 's'}. Skipped: ${skippedDetails}.`
          : `Deleted ${deletedCount} optimizer run${deletedCount === 1 ? '' : 's'}.`,
      )
    } catch (deleteError) {
      setError(deleteError instanceof Error ? deleteError.message : 'Unable to delete selected optimizer runs.')
    } finally {
      setIsBulkDeletingRuns(false)
    }
  }

  useEffect(() => {
    setSelectedRunIdsForDelete([])
    setSelectedRunDeleteVersionId(context?.selected_version?.id ?? null)
    lastRunDeleteSelectionRef.current = null
  }, [context?.selected_version?.id])

  useEffect(() => {
    setSelectedRunIdsForDelete((current) => {
      const filtered = current.filter((runId) => {
        const run = optimizerRuns.find((item) => item.id === runId)
        return Boolean(run && !run.is_active && run.id !== viewedOptimizerRunId && run.status !== 'RUNNING')
      })
      return filtered.length === current.length ? current : filtered
    })
  }, [optimizerRuns, viewedOptimizerRunId])

  useEffect(() => {
    closeAssignments()
    const optimizerRunId = new URLSearchParams(window.location.search).get('optimizer_run_id')
    const parsedOptimizerRunId = optimizerRunId && Number.isFinite(Number(optimizerRunId))
      ? Number(optimizerRunId)
      : null
    setSelectedOptimizerRunId(parsedOptimizerRunId)
    void fetchContext(undefined, {
      optimizerRunId: parsedOptimizerRunId,
    })
  }, [blockId])

  useEffect(() => {
    setDebugCopyStatus('idle')
    setSummaryCopyStatus('idle')
  }, [optimizerSummary?.optimizer_run_id, optimizerSummary?.seed])

  useEffect(() => {
    const liveRunId = context?.selected_version?.published_optimizer_run?.id ?? null
    const activeRunId = context?.run_state?.active_run_id ?? null
    setOptimizerStartMode(
      liveRunId
        ? 'CURRENT_SCHEDULE'
        : activeRunId
          ? 'PREVIOUS_OPTIMIZER_RUN'
          : 'FRESH_FILL',
    )
    setOptimizerSourceRunId(liveRunId ?? activeRunId)
  }, [
    context?.run_state?.active_run_id,
    context?.selected_version?.id,
    context?.selected_version?.published_optimizer_run?.id,
  ])

  useEffect(() => {
    if (!assignmentTarget) {
      return undefined
    }

    const handlePointerDown = (event: MouseEvent) => {
      const target = event.target as Node
      if (
        !assignmentPopoverRef.current?.contains(target)
        && !assignmentTriggerRef.current?.contains(target)
        && !isAssignmentSaving
      ) {
        closeAssignments()
      }
    }
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !isAssignmentSaving) {
        closeAssignments()
      }
    }
    const handleViewportChange = () => {
      if (!isAssignmentSaving) {
        closeAssignments()
      }
    }
    const handleScroll = (event: Event) => {
      const target = event.target
      if (
        target instanceof Node
        && assignmentPopoverRef.current?.contains(target)
      ) {
        return
      }
      handleViewportChange()
    }

    document.addEventListener('mousedown', handlePointerDown)
    document.addEventListener('keydown', handleKeyDown)
    window.addEventListener('resize', handleViewportChange)
    document.addEventListener('scroll', handleScroll, true)
    return () => {
      document.removeEventListener('mousedown', handlePointerDown)
      document.removeEventListener('keydown', handleKeyDown)
      window.removeEventListener('resize', handleViewportChange)
      document.removeEventListener('scroll', handleScroll, true)
    }
  }, [assignmentTarget, isAssignmentSaving])

  const instancesByDate = useMemo(() => {
    const map = new Map<string, ShiftInstance[]>()
    for (const instance of context?.shift_instances ?? []) {
      const values = map.get(instance.date) ?? []
      values.push(instance)
      map.set(instance.date, values)
    }
    for (const instances of map.values()) {
      instances.sort((left, right) => {
        const facilityOrder = left.facility_short_name.localeCompare(
          right.facility_short_name,
          undefined,
          { sensitivity: 'base' },
        )
        if (facilityOrder !== 0) {
          return facilityOrder
        }

        const startTimeOrder = left.template_start_time.localeCompare(right.template_start_time)
        if (startTimeOrder !== 0) {
          return startTimeOrder
        }

        return left.id - right.id
      })
    }
    return map
  }, [context?.shift_instances])

  const calendarPhysicians = useMemo(() => {
    const names = new Map<number, string>()
    for (const row of optimizerSummary?.workload_summary ?? []) {
      names.set(row.physician_id, row.physician_name)
    }
    for (const instance of context?.shift_instances ?? []) {
      for (const assignment of instance.assignments) {
        names.set(assignment.physician, assignment.physician_name)
      }
    }
    return [...names.entries()]
      .map(([id, name]) => ({ id, name }))
      .sort((left, right) => left.name.localeCompare(right.name))
  }, [context?.shift_instances, optimizerSummary?.workload_summary])

  const selectedCalendarViolationUser = useMemo(() => (
    calendarViolationReport?.users.find((user) => user.user_id === calendarPhysicianId) ?? null
  ), [calendarPhysicianId, calendarViolationReport])

  const selectedCalendarPhysician = useMemo(() => (
    calendarPhysicians.find((physician) => physician.id === calendarPhysicianId) ?? null
  ), [calendarPhysicianId, calendarPhysicians])

  const selectedPhysicianLockedShiftCount = useMemo(() => (
    (context?.shift_instances ?? []).reduce((count, instance) => (
      count + instance.assignments.filter((assignment) => (
        assignment.physician === calendarPhysicianId && assignment.is_locked
      )).length
    ), 0)
  ), [calendarPhysicianId, context?.shift_instances])

  const calendarViolationsByDate = useMemo(() => {
    const values = new Map<string, CalendarViolation[]>()
    for (const violation of selectedCalendarViolationUser?.violations ?? []) {
      for (const date of violation.dates_involved ?? []) {
        const rows = values.get(date) ?? []
        rows.push(violation)
        values.set(date, rows)
      }
    }
    return values
  }, [selectedCalendarViolationUser])

  const calendarRequests = useMemo(() => (
    (calendarViolationReport?.requests ?? []).filter((item) => item.physician === calendarPhysicianId)
  ), [calendarPhysicianId, calendarViolationReport?.requests])

  const calendarRequestsByDate = useMemo(() => {
    const values = new Map<string, CalendarRequest[]>()
    for (const requestItem of calendarRequests) {
      const rows = values.get(requestItem.date) ?? []
      rows.push(requestItem)
      values.set(requestItem.date, rows)
    }
    for (const rows of values.values()) {
      rows.sort((left, right) => left.request_scope.localeCompare(right.request_scope))
    }
    return values
  }, [calendarRequests])

  useEffect(() => {
    if (!calendarPhysicianId || !context?.selected_version) {
      setCalendarViolationReport(null)
      setCalendarViolationError(null)
      setIsCalendarViolationLoading(false)
      return
    }
    let cancelled = false
    const loadViolations = async () => {
      setIsCalendarViolationLoading(true)
      setCalendarViolationError(null)
      try {
        const params = new URLSearchParams({ physician_id: String(calendarPhysicianId) })
        if (selectedOptimizerRunId) {
          params.set('optimizer_run_id', String(selectedOptimizerRunId))
        }
        const response = await fetch(
          `${API_BASE}/schedule-versions/${context.selected_version!.id}/violation-report/?${params.toString()}`,
          { credentials: 'include' },
        )
        const data = await response.json().catch(() => null)
        if (!response.ok) {
          throw new Error(apiError(data, 'Unable to load physician violations.'))
        }
        if (!cancelled) {
          setCalendarViolationReport(data as ViolationReport)
        }
      } catch (loadError) {
        if (!cancelled) {
          setCalendarViolationReport(null)
          setCalendarViolationError(
            loadError instanceof Error ? loadError.message : 'Unable to load physician violations.',
          )
        }
      } finally {
        if (!cancelled) {
          setIsCalendarViolationLoading(false)
        }
      }
    }
    void loadViolations()
    return () => {
      cancelled = true
    }
  }, [calendarPhysicianId, context?.selected_version?.id, selectedOptimizerRunId, optimizerSummary])

  const blockStart = context ? parseIsoDateToUtc(context.schedule_block.start_date) : null
  const blockEnd = context ? parseIsoDateToUtc(context.schedule_block.end_date) : null
  const calendarCells = visibleMonth && blockStart && blockEnd
    ? monthGrid(visibleMonth, blockStart, blockEnd)
    : []

  const generateInstances = async (options: { quiet?: boolean } = {}) => {
    if (!selectedDomainId) {
      setError('Select a Domain before generating shift instances.')
      return
    }

    try {
      setIsGenerating(true)
      setError(null)
      setNotice(null)
      const response = await fetch(`${API_BASE}/schedule-blocks/${blockId}/build/generate/`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        credentials: 'include',
        body: JSON.stringify({ domain_id: selectedDomainId }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to generate shift instances.'))
      }

      if (!options.quiet && (data.created_count || data.updated_count)) {
        setNotice('Schedule shifts are ready.')
      }
      if (!data.created_count && !data.updated_count) {
        setContext((current) => current ? {
          ...current,
          shift_generation_required: false,
        } : current)
        return
      }
      setSelectedOptimizerRunId(null)
      updateOptimizerRunUrl(null)
      await fetchContext(data.schedule_version.id, { optimizerRunId: null })
    } catch (generateError) {
      setError(generateError instanceof Error ? generateError.message : 'Unable to generate shift instances.')
    } finally {
      setIsGenerating(false)
    }
  }

  useEffect(() => {
    if (
      !context
      || !selectedDomainId
      || isGenerating
      || !context.can_manage_build_workspace
      || !['PRE_BUILD', 'BUILD'].includes(context.schedule_block.build_status)
      || !context.shift_generation_required
    ) {
      return
    }
    const generationKey = `${context.schedule_block.id}:${selectedDomainId}`
    if (automaticGenerationKeyRef.current === generationKey) {
      return
    }
    automaticGenerationKeyRef.current = generationKey
    void generateInstances({ quiet: true })
  }, [context, selectedDomainId, isGenerating])

  const runOptimizer = async () => {
    const versionId = context?.selected_version?.id
    if (!versionId) {
      setError('Select a BUILD Schedule Version before running the optimizer.')
      return
    }
    if (optimizerPreflight?.has_conflicts) {
      setError(optimizerPreflight.detail)
      return
    }
    if (
      !Number.isInteger(optimizerMaxRuntimeMinutes)
      || optimizerMaxRuntimeMinutes < 1
      || optimizerMaxRuntimeMinutes > 240
    ) {
      setError('Maximum runtime must be a whole number from 1 to 240 minutes.')
      return
    }
    const viewedRun = context.selected_optimizer_run ?? null
    if (viewedRun?.has_pending_manual_changes) {
      setError('Save the manual changes to the selected run before starting the optimizer.')
      return
    }
    const sourceRun = (context.optimizer_runs ?? []).find(
      (run) => run.id === optimizerSourceRunId && isCompletedOptimizerRun(run),
    ) ?? null
    if (
      optimizerStartMode === 'CURRENT_SCHEDULE'
      || optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
    ) {
      if (!sourceRun) {
        setError(
          optimizerStartMode === 'CURRENT_SCHEDULE'
            ? 'No current live schedule is available.'
            : 'Select a completed optimizer run to use as the starting schedule.',
        )
        return
      }
      const sourceScore = Number(sourceRun.final_score)
      if (
        Number.isFinite(sourceScore)
        && sourceScore === 0
        && !sourceRun.score_is_stale
      ) {
        setError(null)
        setNotice('This schedule already has score 0. No optimizer run was started.')
        return
      }
    }
    if (
      context.schedule_block.build_status !== 'BUILD'
      || context.selected_version?.status !== 'BUILD'
    ) {
      setError('Run Optimizer is available only while the Schedule Block and Schedule Version are in BUILD.')
      return
    }

    let optimizeErrorMessage: string | null = null
    try {
      closeAssignments()
      setIsLaunchingOptimizer(true)
      setError(null)
      setNotice(null)
      setShowScoreDetails(false)
      setShowWorkloadDetails(false)
      setShowOptimizerDebug(false)
      const response = await fetch(
        `${API_BASE}/schedule-versions/${versionId}/run-optimizer/`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
          body: JSON.stringify({
            schedule_version_id: versionId,
            currently_viewed_run_id: viewedRun?.id ?? null,
            source_run_id: optimizerStartMode === 'CURRENT_SCHEDULE'
              || optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
              ? sourceRun?.id ?? null
              : null,
            start_mode: optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
              ? 'CURRENT_SCHEDULE'
              : optimizerStartMode,
            max_runtime_minutes: optimizerMaxRuntimeMinutes,
            optimization_focus: optimizerFocus,
            optimizer_engine: canSelectFallback ? selectedOptimizerEngine : undefined,
            lane_race: true,
            search_token: crypto.randomUUID(),
            background: true,
          }),
        },
      )
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to run optimizer.'))
      }

      const queuedSearch = data as {
        optimizer_runs?: OptimizerRun[]
        message?: string
      }
      setNotice(
        queuedSearch.message
        ?? 'Optimizer search started. You may leave this page.',
      )
    } catch (optimizeError) {
      optimizeErrorMessage = optimizeError instanceof Error ? optimizeError.message : 'Unable to run optimizer.'
      setError(optimizeErrorMessage)
    } finally {
      try {
        await fetchContext(versionId, {
          preserveError: Boolean(optimizeErrorMessage),
          quiet: true,
          rethrow: true,
          optimizerRunId: selectedOptimizerRunIdRef.current,
        })
      } catch {
        if (!optimizeErrorMessage) {
          setError('Optimizer started, but its current status could not be refreshed.')
        }
      }
      setIsLaunchingOptimizer(false)
    }
  }

  const stopOptimizerSearch = async (runs: OptimizerRun[]) => {
    const versionId = context?.selected_version?.id
    if (!versionId || runs.length === 0) return
    const runIds = runs.map((run) => run.id)
    setStoppingOptimizerRunIds((ids) => [...new Set([...ids, ...runIds])])
    setError(null)
    try {
      const results = await Promise.all(runIds.map(async (runId) => {
        const response = await fetch(`${API_BASE}/schedule-versions/${versionId}/stop-optimizer/`, {
          method: 'POST', credentials: 'include', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ optimizer_run_id: runId }),
        })
        const data = await response.json().catch(() => null)
        return { runId, response, data }
      }))
      const failures = results.filter(({ response }) => !response.ok && response.status !== 409)
      if (failures.length > 0) {
        const failure = failures[0]
        throw new Error(apiError(failure.data, 'Unable to request Stop.'))
      }
      const accepted = results.find(({ response }) => response.ok)
      setNotice(
        accepted?.data?.detail
        ?? 'This search has already finished or is completing its final check.',
      )
    } catch (error) {
      setError(error instanceof Error ? error.message : 'Unable to request Stop.')
      setStoppingOptimizerRunIds((ids) => ids.filter((id) => !runIds.includes(id)))
    }
  }

  const recalculateScore = async () => {
    const versionId = context?.selected_version?.id
    const runId = recalculateTargetRun?.id
    if (!versionId || !runId) return
    if (optimizerPreflight?.has_conflicts) {
      setError(optimizerPreflight.detail)
      return
    }
    try {
      setIsRecalculatingScore(true)
      setError(null)
      setNotice(null)
      const response = await fetch(`${API_BASE}/schedule-versions/${versionId}/recalculate-score/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ optimizer_run_id: runId }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to recalculate score.'))
      setContext((current) => current ? {
        ...current,
        optimizer_runs: (current.optimizer_runs ?? []).map((run) => (
          run.id === runId ? { ...run, ...data.optimizer_run } : run
        )),
        selected_optimizer_run: current.selected_optimizer_run?.id === runId
          ? { ...current.selected_optimizer_run, ...data.optimizer_run }
          : current.selected_optimizer_run,
        optimizer_summary: current.selected_optimizer_run?.id === runId
          ? data.optimizer_summary
          : current.optimizer_summary,
      } : current)
      if (selectedRunForActions?.id === runId) {
        setOptimizerSummary(data.optimizer_summary)
      }
      setNotice(`Run ${recalculateTargetRun.run_number} score, workload details, and violations recalculated.`)
    } catch (recalculateError) {
      setError(recalculateError instanceof Error ? recalculateError.message : 'Unable to recalculate score.')
    } finally {
      setIsRecalculatingScore(false)
    }
  }

  const saveManualChanges = async (mode: 'current' | 'new') => {
    const source = selectedRunForActions
    if (!source) return
    try {
      setManualSaveAction(mode)
      setError(null)
      setNotice(null)
      const endpoint = mode === 'new'
        ? 'save-manual-changes-as-new'
        : 'save-manual-changes'
      const response = await fetch(`${API_BASE}/optimizer-runs/${source.id}/${endpoint}/`, {
        method: 'POST', credentials: 'include',
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to save manual changes.'))
      const saved = data.optimizer_run as OptimizerRun
      setSelectedOptimizerRunId(saved.id)
      updateOptimizerRunUrl(saved.id)
      await fetchContext(saved.schedule_version, { optimizerRunId: saved.id, quiet: true })
      setNotice(
        mode === 'new'
          ? `Manual changes saved as Run ${saved.run_number}; Run ${source.run_number} remains unchanged.`
          : `Manual changes and the recalculated score were saved to Run ${saved.run_number}.`,
      )
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Unable to save manual changes.')
    } finally {
      setManualSaveAction(null)
    }
  }

  const applyAssignmentContext = (nextAssignmentContext: AssignmentContext) => {
    setAssignmentContext(nextAssignmentContext)
    setContext((current) => current
      ? {
        ...current,
        shift_instances: current.shift_instances.map((instance) => (
          instance.id === nextAssignmentContext.shift_instance.id
            ? nextAssignmentContext.shift_instance
            : instance
        )),
      }
      : current)
  }

  const openAssignments = async (
    instance: ShiftInstance,
    trigger: HTMLButtonElement,
  ) => {
    if (isAssignmentSaving) {
      return
    }
    if (assignmentTarget?.id === instance.id) {
      closeAssignments()
      return
    }

    const loadId = assignmentLoadIdRef.current + 1
    assignmentLoadIdRef.current = loadId
    try {
      const triggerRect = trigger.getBoundingClientRect()
      const popoverWidth = Math.min(320, window.innerWidth - 16)
      const left = Math.max(
        8,
        Math.min(triggerRect.left, window.innerWidth - popoverWidth - 8),
      )
      const spaceBelow = window.innerHeight - triggerRect.bottom - 12
      const spaceAbove = triggerRect.top - 12
      const opensBelow = spaceBelow >= spaceAbove || spaceAbove < 180
      const maxHeight = Math.max(120, Math.min(440, opensBelow ? spaceBelow : spaceAbove))
      setPopoverPosition(opensBelow
        ? { left, top: triggerRect.bottom + 6, maxHeight }
        : { left, bottom: window.innerHeight - triggerRect.top + 6, maxHeight })
      assignmentTriggerRef.current = trigger
      setAssignmentTarget(instance)
      setAssignmentContext(null)
      setIsAssignmentLoading(true)
      setAssignmentError(null)
      setPhysicianSearch('')
      const response = await fetch(
        `${API_BASE}/schedule-blocks/${blockId}/build/shift-instances/${instance.id}/assignments/`,
        {
          credentials: 'include',
          cache: 'no-store',
        },
      )
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to load shift assignments.'))
      }
      if (assignmentLoadIdRef.current !== loadId) {
        return
      }
      setAssignmentContext(data as AssignmentContext)
      const loaded = data as AssignmentContext
      const firstAssignment = loaded.shift_instance.assignments[0]
      setEditingAssignmentId(firstAssignment?.id ?? null)
      setSelectedPhysicianId(firstAssignment?.physician ?? null)
      setLockAssignment(firstAssignment?.is_locked ?? loaded.shift_instance.is_locked_open)
      setLockOpen(loaded.shift_instance.is_locked_open)
    } catch (assignmentLoadError) {
      if (assignmentLoadIdRef.current !== loadId) {
        return
      }
      setAssignmentError(
        assignmentLoadError instanceof Error
          ? assignmentLoadError.message
          : 'Unable to load shift assignments.',
      )
    } finally {
      if (assignmentLoadIdRef.current === loadId) {
        setIsAssignmentLoading(false)
      }
    }
  }

  const assignPhysician = async (physicianId: number) => {
    if (!assignmentContext) {
      return
    }
    try {
      setIsAssignmentSaving(true)
      setAssignmentError(null)
      const response = await fetch(
        `${API_BASE}/schedule-blocks/${blockId}/build/shift-instances/${assignmentContext.shift_instance.id}/assignments/`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
          body: JSON.stringify({ physician_id: physicianId, optimizer_run_id: selectedOptimizerRunId }),
        },
      )
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to assign physician.'))
      }
      const nextAssignmentContext = data as AssignmentContext
      applyAssignmentContext(nextAssignmentContext)
      await fetchContext(context?.selected_version?.id, { quiet: true, preserveError: true })
      setPhysicianSearch('')
      if (nextAssignmentContext.shift_instance.open_count === 0) {
        closeAssignments()
      } else {
        setAssignmentTarget(nextAssignmentContext.shift_instance)
      }
    } catch (assignmentSaveError) {
      setAssignmentError(
        assignmentSaveError instanceof Error
          ? assignmentSaveError.message
          : 'Unable to assign physician.',
      )
    } finally {
      setIsAssignmentSaving(false)
    }
  }

  const removeAssignment = async (assignmentId: number) => {
    if (!assignmentContext) {
      return
    }
    try {
      setIsAssignmentSaving(true)
      setAssignmentError(null)
      const response = await fetch(
        `${API_BASE}/schedule-blocks/${blockId}/build/shift-instances/${assignmentContext.shift_instance.id}/assignments/${assignmentId}/`,
        {
          method: 'DELETE',
          credentials: 'include',
        },
      )
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to remove physician.'))
      }
      applyAssignmentContext(data as AssignmentContext)
      await fetchContext(context?.selected_version?.id, { quiet: true, preserveError: true })
    } catch (assignmentSaveError) {
      setAssignmentError(
        assignmentSaveError instanceof Error
          ? assignmentSaveError.message
          : 'Unable to remove physician.',
      )
    } finally {
      setIsAssignmentSaving(false)
    }
  }

  const saveAssignment = async () => {
    if (!assignmentContext || !selectedPhysicianId) return
    try {
      setIsAssignmentSaving(true)
      setAssignmentError(null)
      const base = `${API_BASE}/schedule-blocks/${blockId}/build/shift-instances/${assignmentContext.shift_instance.id}/assignments/`
      const response = await fetch(editingAssignmentId ? `${base}${editingAssignmentId}/` : base, {
        method: editingAssignmentId ? 'PATCH' : 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ physician_id: selectedPhysicianId, assignment_source: 'MANUAL', is_locked: lockAssignment, optimizer_run_id: selectedOptimizerRunId }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to save assignment.'))
      applyAssignmentContext(data as AssignmentContext)
      closeAssignments()
      await fetchContext(context?.selected_version?.id, { quiet: true, preserveError: true })
      setNotice('Manual assignment saved.')
    } catch (saveError) {
      setAssignmentError(saveError instanceof Error ? saveError.message : 'Unable to save assignment.')
    } finally {
      setIsAssignmentSaving(false)
    }
  }

  const markOpen = async () => {
    if (!assignmentContext) return
    try {
      setIsAssignmentSaving(true)
      const response = await fetch(`${API_BASE}/schedule-blocks/${blockId}/build/shift-instances/${assignmentContext.shift_instance.id}/assignments/`, {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' }, credentials: 'include',
        body: JSON.stringify({ physician_id: null, is_locked_open: lockOpen, optimizer_run_id: selectedOptimizerRunId }),
      })
      const data = await response.json().catch(() => null)
      if (!response.ok) throw new Error(apiError(data, 'Unable to mark shift open.'))
      closeAssignments()
      await fetchContext(context?.selected_version?.id, { quiet: true, preserveError: true })
      setNotice(lockOpen ? 'Shift marked open and locked.' : 'Shift marked open.')
    } catch (openError) {
      setAssignmentError(openError instanceof Error ? openError.message : 'Unable to mark shift open.')
    } finally { setIsAssignmentSaving(false) }
  }

  const unlockSelectedPhysicianShifts = async () => {
    if (!calendarPhysicianId || !context?.selected_version) return
    const physicianName = selectedCalendarPhysician?.name ?? 'this physician'
    const confirmed = window.confirm(
      `Unlock all ${selectedPhysicianLockedShiftCount} locked shift${selectedPhysicianLockedShiftCount === 1 ? '' : 's'} for ${physicianName}? The assignments will remain on the schedule.`,
    )
    if (!confirmed) return

    try {
      setIsUnlockingPhysicianShifts(true)
      setError(null)
      setNotice(null)
      const response = await fetch(
        `${API_BASE}/schedule-versions/${context.selected_version.id}/physicians/${calendarPhysicianId}/unlock-assignments/`,
        {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
          body: JSON.stringify({ optimizer_run_id: selectedOptimizerRunId }),
        },
      )
      const data = await response.json().catch(() => null)
      if (!response.ok) {
        throw new Error(apiError(data, 'Unable to unlock this physician’s shifts.'))
      }
      await fetchContext(context.selected_version.id, {
        optimizerRunId: selectedOptimizerRunIdRef.current,
        quiet: true,
        preserveError: true,
      })
      setNotice(data?.detail ?? `Unlocked all locked shifts for ${physicianName}.`)
    } catch (unlockError) {
      setError(unlockError instanceof Error ? unlockError.message : 'Unable to unlock this physician’s shifts.')
    } finally {
      setIsUnlockingPhysicianShifts(false)
    }
  }

  if (isLoading && !context) {
    return <div className="scheduler-loading">Loading Schedule Build Workspace...</div>
  }

  if (context?.entry_blocked_by_shift_changes) {
    return (
      <div className="facilities-view-card shift-change-gate">
        <div className="facilities-header">
          <div>
            <h2>Shift Builder Changes Require Acknowledgment</h2>
            <p>This Build workspace cannot be opened until these Shift changes are acknowledged.</p>
          </div>
        </div>
        {error && <div className="facilities-error">{error}</div>}
        <div className="shift-change-gate-list">
          {(context.pending_shift_changes ?? []).map((change) => (
            <article key={change.id}>
              <span className={`shift-change-type shift-change-type-${change.change_type.toLowerCase()}`}>{change.change_type}</span>
              <strong>{change.shift_name}</strong>
              <small>Shift Builder revision {change.revision}</small>
            </article>
          ))}
        </div>
        <div className="shift-change-gate-note">
          Cancel to return to Shift Builder and correct any mistakes. You cannot enter this affected Build workspace until the discrepancies are corrected or the changes are acknowledged.
        </div>
        <div className="shift-change-gate-actions">
          <button type="button" className="secondary" onClick={onBack}>Cancel</button>
          <button type="button" className="primary-action" disabled={isAcknowledgingShiftChanges} onClick={() => void acknowledgeShiftChanges()}>
            {isAcknowledgingShiftChanges ? 'Applying Changes...' : 'Acknowledge Shift Changes'}
          </button>
        </div>
      </div>
    )
  }

  if (!context || !visibleMonth || !blockStart || !blockEnd) {
    return (
      <div className="facilities-view-card">
        {error && <div className="facilities-error">{error}</div>}
        <button type="button" className="secondary" onClick={onBack}>Back to Schedule Blocks</button>
      </div>
    )
  }

  const canEditAssignments = context.schedule_block.build_status === 'BUILD'
    && context.selected_version?.status === 'BUILD'
    && (!context.selected_optimizer_run || context.selected_optimizer_run.is_active)
  const canOptimizeBuild = context.schedule_block.build_status === 'BUILD'
    && context.selected_version?.status === 'BUILD'
    && context.shift_instances.length > 0
  const sourceScore = Number(optimizerSourceRun?.final_score)
  const sourceScheduleIsZero = (
    optimizerStartMode === 'CURRENT_SCHEDULE'
    || optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
  )
    && Number.isFinite(sourceScore) && sourceScore === 0
  const optimizerUnavailableReason = optimizerPreflight?.has_conflicts
    ? optimizerPreflight.detail
    : sourceScheduleIsZero
    ? 'This schedule already has score 0. No optimizer run will be started.'
    : !canOptimizeBuild
      ? 'Run Optimizer is available only while the Schedule Block and Schedule Version are in BUILD with generated shifts.'
      : (
          optimizerStartMode === 'CURRENT_SCHEDULE'
          || optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
        ) && !optimizerSourceRun
        ? 'Select a completed optimizer run to use as the starting schedule.'
        : optimizerStartMode === 'ORIGINAL_PUBLISHED_SCHEDULE'
          && !context.selected_version?.has_original_published_snapshot
          ? 'No original published schedule is available.'
          : optimizerCapacity.available_slots < OPTIMIZER_LANE_COUNT
            ? 'Another optimizer search is already in progress.'
          : null
  // Keep preflight-rejected actions clickable so selecting Run Optimizer always
  // results in either a request/loading state or a visible explanation.
  const canOptimize = Boolean(context.selected_version) && context.shift_instances.length > 0
  const canManageRunDeletion = context.can_manage_build_workspace
    && context.schedule_block.build_status === 'BUILD'
    && context.selected_version?.status === 'BUILD'
  const canManageRunActions = context.can_manage_build_workspace
    && context.schedule_block.build_status === 'BUILD'
    && context.selected_version?.status === 'BUILD'
  const isBuildMutationBusy = isGenerating || isLaunchingOptimizer || isRecalculatingScore || manualSaveAction !== null || isPreviewingRunId !== null || isPublishingRunId !== null || isMovingBackToBuild || isApplyingWorkloadAdjustment || isUnlockingPhysicianShifts || deletingRunId !== null || isBulkDeletingRuns
  const isMutatingBuild = isBuildMutationBusy || isOptimizing
  const isRunDeletionBusy = isGenerating || isRecalculatingScore || manualSaveAction !== null || isPreviewingRunId !== null || isPublishingRunId !== null || isMovingBackToBuild || isApplyingWorkloadAdjustment || deletingRunId !== null || isBulkDeletingRuns
  const nightFeasibility = context?.workload_feasibility?.night_feasibility
  const requestOffFeasibility = context?.workload_feasibility?.request_off_feasibility
  const weekendFeasibility = context?.workload_feasibility?.weekend_feasibility
  const nightPeriodTone = (period: NonNullable<typeof nightFeasibility>['periods'][number]) => {
    if (period.status === 'feasible') return 'green'
    const violatesMaximum = Boolean(
      period.fixed_limit_violations?.length
      || period.overlapping_rule_conflicts?.length
      || (
        period.remaining_maximum_night_shifts !== null
        && period.remaining_night_shifts > period.remaining_maximum_night_shifts
      ),
    )
    return violatesMaximum ? 'red' : 'yellow'
  }
  const nightFeasibilityTone = nightFeasibility?.status === 'feasible'
    ? 'green'
    : nightFeasibility?.periods.some((period) => nightPeriodTone(period) === 'red')
      ? 'red'
      : 'yellow'
  const weekendFeasibilityTone = weekendFeasibility?.status === 'no_conflict_found'
    ? 'green'
    : weekendFeasibility?.conflicts.some((conflict) => !conflict.rule.toLowerCase().includes('minimum'))
      ? 'red'
      : 'yellow'
  const workloadFeasibilityPass = context?.workload_feasibility?.status === 'aggregate_feasible'
  const nightFeasibilityPass = nightFeasibility?.status === 'feasible'
  const requestOffFeasibilityPass = requestOffFeasibility?.status === 'feasible'
  const weekendFeasibilityPass = weekendFeasibility?.status === 'no_conflict_found'
  const hasPassingFeasibilityChecks = workloadFeasibilityPass
    || nightFeasibilityPass
    || requestOffFeasibilityPass
    || weekendFeasibilityPass
  const nightCapacityShortfall = Math.max(0, ...(nightFeasibility?.periods.map((period) => (
    period.remaining_maximum_night_shifts === null
      ? 0
      : period.remaining_night_shifts - period.remaining_maximum_night_shifts
  )) ?? [0]))
  const eligiblePhysicians = assignablePhysicians(
    assignmentContext?.eligible_physicians ?? [],
  )
  const filteredPhysicians = sortedPhysicianMatches(
    eligiblePhysicians,
    physicianSearch,
  )
  const displayedShift = assignmentContext?.shift_instance ?? assignmentTarget

  return (
    <div className="facilities-view-card build-workspace">
      <div className="build-workspace-header">
        <div>
          <div className="build-workspace-scope">
            {context.schedule_block.region_name} / {context.schedule_block.domain_name}
          </div>
          <h2>{context.schedule_block.name}</h2>
          <div className="build-workspace-subtitle">
            {formatDate(context.schedule_block.start_date)} – {formatDate(context.schedule_block.end_date)}
            {' · '}
            Status: {context.schedule_block.build_status}
          </div>
        </div>
        <div className="facility-actions">
          {context.schedule_block.build_status === 'PREVIEW' && context.can_manage_build_workspace && (
            <button type="button" className="secondary" onClick={() => void moveBackToBuild()} disabled={isMutatingBuild}>
              {isMovingBackToBuild ? 'Moving...' : 'Move Back to Build'}
            </button>
          )}
          <button type="button" className="secondary" onClick={onBack}>Back to Schedule Blocks</button>
        </div>
      </div>

      {error && <div className="facilities-error">{error}</div>}
      {runningOptimizerRuns.length > 0 && optimizerStatusError && (
        <div className="facilities-error" role="alert">{optimizerStatusError}</div>
      )}
      {notice && <div className="contract-saved-banner">{notice}</div>}
      {context.schedule_block.build_status === 'PREVIEW' && context.schedule_block.preview_run_number && (
        <div className="contract-saved-banner" role="status">
          Previewing Run {context.schedule_block.preview_run_number}. This is the only run that can be published from the current Preview.
        </div>
      )}
      {context.schedule_block.published_at && (
        <div className="contract-saved-banner" role="status">
          Published schedule snapshot
          {context.selected_version?.published_optimizer_run
            ? ` · Run ${context.selected_version.published_optimizer_run.run_number} · final penalty ${formatScore(context.selected_version.published_optimizer_run.final_score)}`
            : ' · Manual schedule (no optimizer run)'}
          . Scores and diagnostics are frozen at publication; unpublish the block to evaluate current contracts and requests.
        </div>
      )}

      <div className="build-workspace-tabs" role="tablist" aria-label="Schedule Build Workspace views">
        <button type="button" role="tab" aria-selected={activeWorkspaceTab === 'workspace'} className={activeWorkspaceTab === 'workspace' ? 'active' : ''} onClick={() => setActiveWorkspaceTab('workspace')}>Workspace</button>
        <button type="button" role="tab" aria-selected={activeWorkspaceTab === 'statistics'} className={activeWorkspaceTab === 'statistics' ? 'active' : ''} onClick={() => setActiveWorkspaceTab('statistics')}>Statistics</button>
      </div>

      {activeWorkspaceTab === 'statistics' ? (
        <OptimizerRunStatistics activeRunId={context.run_state?.active_run_id ?? null} />
      ) : <>

      {!isOptimizerPreflightLoading && <RequestFeasibilityNotice review={optimizerPreflight?.request_review} />}

      {optimizerPreflight?.has_conflicts && (
        <section className="optimizer-preflight-conflicts" role="alert" aria-label="Mandatory assignment conflicts">
          <div className="optimizer-preflight-conflicts-header">
            <div>
              <h3>Resolve mandatory assignment conflicts</h3>
              <p>{optimizerPreflight.detail}</p>
            </div>
            <strong>{optimizerPreflight.conflict_count} conflicting shift{optimizerPreflight.conflict_count === 1 ? '' : 's'}</strong>
          </div>
          <div className="optimizer-preflight-conflict-list">
            {optimizerPreflight.conflicts.map((conflict) => (
              <article key={conflict.shift_instance_id} className="optimizer-preflight-conflict">
                <div>
                  <strong>{formatDate(conflict.date)} · {conflict.facility} · {conflict.shift}</strong>
                  <span>
                    Staffing capacity {conflict.required_staffing}; {conflict.mandatory_assignments} mandatory assignments
                    {' '}({conflict.overstaffed_by} over capacity)
                  </span>
                </div>
                <ul>
                  {conflict.contributors.map((contributor) => (
                    <li key={contributor.physician_id}>
                      <strong>{contributor.physician}</strong>
                      <span>
                        {contributor.sources.map((source) => (
                          source.type === 'AUTHORITATIVE_SHIFT_ON_REQUEST'
                            ? `${source.label} #${source.request_id} (${source.request_scope}, ${source.request_weight})`
                            : source.label
                        )).join(' + ')}
                      </span>
                    </li>
                  ))}
                </ul>
              </article>
            ))}
          </div>
          <p className="optimizer-preflight-block-note">
            Optimization and score recalculation are disabled until every conflict is resolved.
          </p>
        </section>
      )}

        <div className="build-workspace-controls">
        <div className="build-workspace-control-fields">
          <div className="optimizer-start-control">
            <label className="facility-field">
              <span>Optimizer Start</span>
              <select
                value={optimizerStartMode}
                onChange={(event) => {
                  const selection = event.target.value as OptimizerStartSelection
                  setOptimizerStartMode(selection)
                  if (selection === 'CURRENT_SCHEDULE') {
                    setOptimizerSourceRunId(
                      context.selected_version?.published_optimizer_run?.id ?? null,
                    )
                  } else if (selection === 'PREVIOUS_OPTIMIZER_RUN') {
                    setOptimizerSourceRunId(
                      context.run_state?.active_run_id
                      ?? completedOptimizerRuns[0]?.id
                      ?? null,
                    )
                  }
                }}
                disabled={isBuildMutationBusy}
              >
                {optimizerStartOptions({
                  hasCurrentLiveSchedule: Boolean(context.selected_version?.published_optimizer_run),
                  hasOriginalPublishedSnapshot: Boolean(context.selected_version?.has_original_published_snapshot),
                }).map((option) => (
                  <option key={option.value} value={option.value} disabled={option.disabled}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
            {optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN' && (
              <label className="facility-field">
                <span>Starting Run</span>
                <select
                  value={optimizerSourceRunId ?? ''}
                  onChange={(event) => setOptimizerSourceRunId(Number(event.target.value))}
                  disabled={isBuildMutationBusy || completedOptimizerRuns.length === 0}
                >
                  {!completedOptimizerRuns.length && <option value="">No completed runs</option>}
                  {completedOptimizerRuns.map((run) => (
                    <option key={run.id} value={run.id}>
                      Run {run.run_number} · penalty {formatScore(run.final_score)}{run.is_active ? ' · Active' : ''}
                    </option>
                  ))}
                </select>
              </label>
            )}
          </div>

          {canSelectFallback && (
            <label className="facility-field">
              <span>Optimizer engine</span>
              <select
                value={optimizerEngine}
                disabled={isBuildMutationBusy}
                onChange={(event) => setSelectedOptimizerEngine(event.target.value === 'V2' ? 'V2' : undefined)}
              >
                <option value="V3">ATLAS V3 (default)</option>
                <option value="V2">ATLAS V2 (fallback)</option>
              </select>
            </label>
          )}
          <label className="facility-field optimizer-runtime-control">
            <span>Maximum Runtime</span>
            <div className="optimizer-runtime-input">
              <input
                type="number"
                min="1"
                max="240"
                step="1"
                value={optimizerMaxRuntimeMinutes}
                onChange={(event) => {
                  const value = Number(event.target.value)
                  setOptimizerMaxRuntimeMinutes(
                    Number.isFinite(value) ? value : DEFAULT_OPTIMIZER_RUNTIME_MINUTES,
                  )
                }}
                disabled={isBuildMutationBusy}
                aria-label="Maximum optimizer runtime in minutes"
              />
              <span>minutes</span>
            </div>
          </label>

          <fieldset className="optimizer-focus-control" disabled={isBuildMutationBusy}>
            <legend>Optimizer Focus</legend>
            <label>
              <input
                type="radio"
                name="optimizer-focus"
                value="STANDARD"
                checked={optimizerFocus === 'STANDARD'}
                onChange={() => setOptimizerFocus('STANDARD')}
              />
              Standard optimization
            </label>
            <label>
              <input
                type="radio"
                name="optimizer-focus"
                value="DISTRIBUTION"
                checked={optimizerFocus === 'DISTRIBUTION'}
                onChange={() => setOptimizerFocus('DISTRIBUTION')}
              />
              Facility/Shift distribution focus
            </label>
          </fieldset>
        </div>

        <div className="build-workspace-optimizer-actions">
          <span className="muted build-workspace-runtime-note">
            {optimizerEngine === 'V3'
              ? 'V3 saves each verified improvement. You may leave this page while it runs.'
              : 'Continues from each new best schedule with a new search seed; diversifies after 120 seconds without improvement and stops after the selected maximum runtime. You may leave this page while it runs.'}
          </span>
          <div className="optimizer-action-buttons">
            <div className="optimizer-run-button-stack">
              <button
                type="button"
                className="primary-action"
                onClick={runOptimizer}
                disabled={!canOptimize || !canOptimizeBuild || isBuildMutationBusy || isOptimizerPreflightLoading || Boolean(optimizerPreflight?.has_conflicts) || Boolean(selectedRunForActions?.has_pending_manual_changes) || optimizerCapacity.available_slots < OPTIMIZER_LANE_COUNT}
              >
                {isLaunchingOptimizer
                  ? 'Starting...'
                  : optimizerCapacity.available_slots < OPTIMIZER_LANE_COUNT
                    ? 'Optimizer Search Running'
                    : optimizerStartMode === 'CURRENT_SCHEDULE'
                      ? 'Run Optimizer from Current Live Schedule'
                      : optimizerStartMode === 'PREVIOUS_OPTIMIZER_RUN'
                        ? `Run Optimizer from Run ${optimizerSourceRun?.run_number ?? '—'}`
                      : optimizerStartMode === 'ORIGINAL_PUBLISHED_SCHEDULE'
                        ? 'Run Optimizer from Original Published Schedule'
                        : 'Run Optimizer from Fresh Fill'}
              </button>
              <span className="optimizer-capacity-label">
                {isOptimizing ? 'Optimizer search in progress' : 'Ready to start optimizer search'}
              </span>
            </div>
            <button
              type="button"
              className="secondary optimizer-recalculate-button"
              onClick={() => void recalculateScore()}
              disabled={!recalculateTargetRun || !canManageRunActions || isMutatingBuild || isOptimizerPreflightLoading || Boolean(optimizerPreflight?.has_conflicts) || recalculateTargetRun.has_pending_manual_changes}
            >
              {isRecalculatingScore
                ? `Recalculating Run ${recalculateTargetRun?.run_number ?? '—'}...`
                : `Recalculate Run ${recalculateTargetRun?.run_number ?? '—'}`}
            </button>
          </div>
        </div>

        {activeOptimizerSearches.length > 0 && (
          <div className="optimizer-active-runs" aria-live="polite">
            {activeOptimizerSearches.map((runs) => {
              const run = runs[0]
              const startedAtValues = runs
                .map((item) => item.started_at ? Date.parse(item.started_at) : Number.NaN)
                .filter(Number.isFinite)
              const startedAtMs = startedAtValues.length
                ? Math.min(...startedAtValues)
                : Number.NaN
              const elapsedSeconds = Number.isFinite(startedAtMs)
                ? Math.max(0, Math.floor((optimizerClockMs - startedAtMs) / 1000))
                : null
              const liveScores = runs.flatMap((item) => {
                if (item.live_best_score === null || item.live_best_score === undefined) return []
                const score = Number(item.live_best_score)
                return Number.isFinite(score) ? [score] : []
              })
              const bestLiveScore = liveScores.length ? Math.min(...liveScores) : null
              const stopping = runs.every((item) => stoppingOptimizerRunIds.includes(item.id))
              return (
                <div
                  className="optimizer-active-run optimizer-lane-search"
                  key={run.telemetry_group_id ?? run.id}
                >
                  <div>
                    <strong>Optimizer Search</strong>
                    <span>{run.start_mode === 'FRESH_FILL'
                      ? 'Fresh Fill'
                      : run.start_mode === 'ORIGINAL_PUBLISHED_SCHEDULE'
                        ? 'Original Published Schedule'
                        : `From Run ${run.started_from_run_number ?? '—'}`}</span>
                    <span>Search in progress</span>
                    {run.run_kind === 'OPTIMIZER_V3' && <span>ATLAS V3</span>}
                    {run.optimization_focus === 'DISTRIBUTION' && <span>Facility/Shift distribution focus</span>}
                  </div>
                  <div>
                    <span className="optimizer-elapsed-time" role="timer" aria-live="off">
                      {elapsedSeconds === null ? 'Queued' : `Elapsed: ${formatElapsedTime(elapsedSeconds)}`}
                    </span>
                    <span className="optimizer-live-best-score">
                      Best verified penalty: {bestLiveScore === null
                        ? run.run_kind === 'OPTIMIZER_V2' || run.run_kind === 'OPTIMIZER_V2_TEST' || run.run_kind === 'OPTIMIZER_V3'
                          ? run.start_mode === 'FRESH_FILL'
                            ? 'Building first complete schedule…'
                            : `Searching from ${formatScore(run.initial_score)}…`
                          : 'Building first complete schedule…'
                        : formatScore(bestLiveScore)}
                    </span>
                  </div>
                  <button type="button" onClick={() => void stopOptimizerSearch(runs)} disabled={stopping}>
                    {stopping ? 'Stopping…' : 'Stop'}
                  </button>
                </div>
              )
            })}
          </div>
        )}

        {optimizerUnavailableReason && (
          <small className="optimizer-action-message" role="status">
            {optimizerUnavailableReason}
          </small>
        )}

      </div>

      {context.workload_feasibility && (
        <>
        {hasPassingFeasibilityChecks && (
          <section className="feasibility-compact-summary" aria-label="Feasibility checks found no necessary conflict">
            {workloadFeasibilityPass && (
            <div className="feasibility-compact-item">
              <strong tabIndex={0}>Workload feasibility</strong>
              <div className="feasibility-hover-panel workload-feasibility-hover-panel" role="tooltip">
                <h3>Workload feasibility</h3>
                <dl>
                  <div><dt>Scheduled coverage hours</dt><dd>{context.workload_feasibility.total_available_scheduled_hours.toFixed(1)}</dd></div>
                  {context.workload_feasibility.manual_only_physician_count > 0 && (
                    <>
                      <div><dt>Total generated hours</dt><dd>{context.workload_feasibility.total_generated_required_hours.toFixed(1)}</dd></div>
                      <div><dt>Fixed manual-only coverage</dt><dd>{context.workload_feasibility.manual_only_fixed_hours.toFixed(1)}</dd></div>
                    </>
                  )}
                  <div><dt>Combined minimum</dt><dd>{context.workload_feasibility.sum_effective_minimum_hours.toFixed(1)}</dd></div>
                  <div>
                    <dt>Combined maximum</dt>
                    <dd>{context.workload_feasibility.sum_effective_maximum_hours === null
                      ? 'Unbounded'
                      : context.workload_feasibility.sum_effective_maximum_hours.toFixed(1)}</dd>
                  </div>
                  {context.workload_feasibility.sum_achievable_maximum_hours !== null
                    && context.workload_feasibility.sum_effective_maximum_hours !== null
                    && context.workload_feasibility.sum_achievable_maximum_hours
                      !== context.workload_feasibility.sum_effective_maximum_hours && (
                    <div><dt>Usable maximum in whole shifts</dt><dd>{context.workload_feasibility.sum_achievable_maximum_hours.toFixed(1)}</dd></div>
                  )}
                  <div><dt>Difference</dt><dd>Inside aggregate range</dd></div>
                </dl>
                <p>{context.workload_feasibility.interpretation}</p>
                {context.workload_feasibility.physicians_without_hour_ranges.length > 0 && (
                  <p>{context.workload_feasibility.physicians_without_hour_ranges.length} active physician(s) are excluded from bounded totals because they do not have an applicable hour range.</p>
                )}
                <small>This compares total scheduled coverage with combined contract workload ranges. It does not evaluate how requests or assignments are distributed among users.</small>
              </div>
            </div>
            )}
            {workloadFeasibilityPass && (
            <WorkloadAdjustmentHover
              adjustments={context.workload_feasibility.workload_contract_adjustments}
              isResetting={isApplyingWorkloadAdjustment}
              resetDisabled={isMutatingBuild}
              onReset={() => void resetLegacyWorkloadAdjustment()}
            />
            )}
            {nightFeasibilityPass && (
            <div className="feasibility-compact-item">
              <strong tabIndex={0}>Night-shift feasibility</strong>
              <div className="feasibility-hover-panel night-feasibility-hover-panel" role="tooltip">
                <h3>Night-shift feasibility</h3>
                <div className="feasibility-hover-periods">
                  {context.workload_feasibility.night_feasibility.periods.map((period) => (
                    <article key={`${period.period_type}-${period.period_start}-${period.period_end}`}>
                      <h4>{nightPeriodLabel(period.period_type, period.period_start, period.period_end)}</h4>
                      <dl>
                        <div><dt>Required</dt><dd>{period.required_night_shifts}</dd></div>
                        <div><dt>Fixed</dt><dd>{period.fixed_manual_night_shifts}</dd></div>
                        <div><dt>Remaining</dt><dd>{period.remaining_night_shifts}</dd></div>
                        <div>
                          <dt>Allowed remaining</dt>
                          <dd>{period.remaining_minimum_night_shifts.toFixed(0)}–{period.remaining_maximum_night_shifts === null ? '∞' : period.remaining_maximum_night_shifts.toFixed(0)}</dd>
                        </div>
                      </dl>
                    </article>
                  ))}
                </div>
                <p>{context.workload_feasibility.night_feasibility.fixed_manual_night_shifts} locked manual night assignment(s) included.</p>
                <small>{context.workload_feasibility.night_feasibility.scope_note}</small>
              </div>
            </div>
            )}
            {requestOffFeasibilityPass && (
            <div className="feasibility-compact-item">
              <strong tabIndex={0}>Request-off feasibility</strong>
              <div className="feasibility-hover-panel request-off-feasibility-hover-panel" role="tooltip">
                <h3>Request-off feasibility</h3>
                <dl>
                  <div><dt>Dates checked</dt><dd>{requestOffFeasibility?.dates_checked ?? 0}</dd></div>
                  <div><dt>Understaffable dates</dt><dd>0</dd></div>
                </dl>
                <p>{requestOffFeasibility?.interpretation}</p>
                <small>{requestOffFeasibility?.scope_note}</small>
              </div>
            </div>
            )}
            {weekendFeasibilityPass && (
            <div className="feasibility-compact-item">
              <strong tabIndex={0}>Weekend feasibility</strong>
              <div className="feasibility-hover-panel" role="tooltip">
                <h3>Weekend feasibility</h3>
                <dl>
                  <div><dt>Weekend slots</dt><dd>{weekendFeasibility?.weekend_shift_slots ?? 0}</dd></div>
                  <div><dt>Fixed assignments</dt><dd>{weekendFeasibility?.fixed_weekend_shifts ?? 0}</dd></div>
                  <div><dt>Configured rules checked</dt><dd>{weekendFeasibility?.checked_rule_count ?? 0}</dd></div>
                  <div><dt>Volume periods checked</dt><dd>{weekendFeasibility?.volume_periods.length ?? 0}</dd></div>
                </dl>
                <p>{weekendFeasibility?.interpretation}</p>
                <small>{weekendFeasibility?.scope_note}</small>
              </div>
            </div>
            )}
          </section>
        )}
        {!workloadFeasibilityPass && (
        <section
          className={`workload-feasibility-card workload-feasibility-${context.workload_feasibility.status}`}
          aria-label="Aggregate workload feasibility"
        >
          <div>
            <strong>Workload feasibility</strong>
            <span>{context.workload_feasibility.interpretation}</span>
            <WorkloadAdjustmentHover
              adjustments={context.workload_feasibility.workload_contract_adjustments}
              isResetting={isApplyingWorkloadAdjustment}
              resetDisabled={isMutatingBuild}
              onReset={() => void resetLegacyWorkloadAdjustment()}
            />
          </div>
          <dl>
            <div>
              <dt>Scheduled coverage hours</dt>
              <dd>{context.workload_feasibility.total_available_scheduled_hours.toFixed(1)}</dd>
            </div>
            {context.workload_feasibility.manual_only_physician_count > 0 && (
              <>
                <div>
                  <dt>Total generated hours</dt>
                  <dd>{context.workload_feasibility.total_generated_required_hours.toFixed(1)}</dd>
                </div>
                <div>
                  <dt>Fixed manual-only coverage</dt>
                  <dd>{context.workload_feasibility.manual_only_fixed_hours.toFixed(1)}</dd>
                </div>
              </>
            )}
            <div>
              <dt>Combined minimum</dt>
              <dd>{context.workload_feasibility.sum_effective_minimum_hours.toFixed(1)}</dd>
            </div>
            <div>
              <dt>Combined maximum</dt>
              <dd>
                {context.workload_feasibility.sum_effective_maximum_hours === null
                  ? 'Unbounded'
                  : context.workload_feasibility.sum_effective_maximum_hours.toFixed(1)}
              </dd>
            </div>
            {context.workload_feasibility.sum_achievable_maximum_hours !== null
              && context.workload_feasibility.sum_effective_maximum_hours !== null
              && context.workload_feasibility.sum_achievable_maximum_hours
                !== context.workload_feasibility.sum_effective_maximum_hours && (
              <div>
                <dt>Usable maximum in whole shifts</dt>
                <dd>{context.workload_feasibility.sum_achievable_maximum_hours.toFixed(1)}</dd>
              </div>
            )}
            <div>
              <dt>Difference</dt>
              <dd>
                {context.workload_feasibility.status === 'minimum_infeasible'
                  ? `${Math.abs(context.workload_feasibility.available_minus_total_minimum).toFixed(1)}h below combined minimum`
                  : context.workload_feasibility.status === 'maximum_infeasible'
                    ? `${Math.abs(context.workload_feasibility.total_maximum_minus_available ?? 0).toFixed(1)}h above usable maximum`
                    : 'Inside aggregate range'}
              </dd>
            </div>
          </dl>
          {context.workload_feasibility.physicians_without_hour_ranges.length > 0 && (
            <small>
              {context.workload_feasibility.physicians_without_hour_ranges.length} active physician(s) do not have an applicable hour range and are excluded from bounded totals.
            </small>
          )}
          <small>This compares total scheduled coverage with combined contract workload ranges. It does not evaluate how requests or assignments are distributed among users.</small>
          {context.workload_feasibility.fte_adjustment_preview && (
            <div className="workload-feasibility-preview">
              {!context.workload_feasibility.fte_adjustment_preview.can_preview && (
                <small>{context.workload_feasibility.fte_adjustment_preview.reason}</small>
              )}
              {context.workload_feasibility.fte_adjustment_preview.can_preview && selectedVersionId != null && (
                <div>
                  <p>
                    The Block Hours ranges require at least{' '}
                    <strong>{context.workload_feasibility.fte_adjustment_preview.required_adjustment_hours.toFixed(0)} aggregate hours</strong>{' '}
                    of {context.workload_feasibility.fte_adjustment_preview.direction === 'decrease_minimum' ? 'reduction' : 'additional capacity'}.
                  </p>
                  <Link
                    className="primary-action workload-review-link"
                    to={`/schedule-blocks/${blockId}/users?workload_version_id=${selectedVersionId}${selectedOptimizerRunId ? `&optimizer_run_id=${selectedOptimizerRunId}` : ''}`}
                  >
                    Review in Block Hours
                  </Link>
                  <small>Nothing changes until the scheduler reviews the cohort-balanced values and saves the proposed Block Target Hours.</small>
                </div>
              )}
            </div>
          )}
        </section>
        )}
        {!nightFeasibilityPass && (
        <section
          className={`night-feasibility-card night-feasibility-${nightFeasibilityTone}`}
          aria-label="Residual night-shift feasibility"
        >
          <div className="night-feasibility-heading">
            <div>
              <strong>Night-shift feasibility</strong>
              <span>{context.workload_feasibility.night_feasibility.status === 'feasible' ? 'All remaining nights fit within preferred limits' : 'Coverage is possible, but a night-volume penalty cannot be avoided'}</span>
            </div>
            <span className={`night-feasibility-badge night-feasibility-badge-${nightFeasibilityTone}`}>
              {nightFeasibilityTone === 'green'
                ? 'Within limits'
                : nightFeasibilityTone === 'red'
                  ? 'Maximum violation'
                  : 'Minimum shortfall'}
            </span>
          </div>
          {nightCapacityShortfall > 0 && (
            <div className="night-feasibility-alert">
              <strong>{nightCapacityShortfall.toFixed(0)} night assignment(s) must exceed a preferred maximum</strong>
              <span>Keep the contract limits unchanged. The optimizer may accept and distribute the resulting penalties.</span>
            </div>
          )}
          <div className="night-feasibility-periods">
            {context.workload_feasibility.night_feasibility.periods.map((period) => {
              const periodTone = nightPeriodTone(period)
              return (
              <article className={`night-period-card night-period-${periodTone}`} key={`${period.period_type}-${period.period_start}-${period.period_end}`}>
                <header>
                  <strong>{nightPeriodLabel(period.period_type, period.period_start, period.period_end)}</strong>
                  <span>{periodTone === 'green' ? 'Within limits' : periodTone === 'red' ? 'Maximum violation' : 'Minimum shortfall'}</span>
                </header>
                <dl>
                  <div><dt>Required</dt><dd>{period.required_night_shifts}</dd></div>
                  <div><dt>Fixed</dt><dd>{period.fixed_manual_night_shifts}</dd></div>
                  <div><dt>Remaining</dt><dd>{period.remaining_night_shifts}</dd></div>
                  <div>
                    <dt>Allowed remaining</dt>
                    <dd>{period.remaining_minimum_night_shifts.toFixed(0)}–{period.remaining_maximum_night_shifts === null ? '∞' : period.remaining_maximum_night_shifts.toFixed(0)}</dd>
                  </div>
                </dl>
                <p>{period.interpretation}</p>
              </article>
              )
            })}
          </div>
          <div className="night-feasibility-fixed-summary">
            <strong>{context.workload_feasibility.night_feasibility.fixed_manual_night_shifts}</strong>
            <span>locked manual night assignment(s) included</span>
          </div>
          <small>{context.workload_feasibility.night_feasibility.scope_note}</small>
        </section>
        )}
        {!requestOffFeasibilityPass && (
        <section
          className={`request-off-feasibility-card request-off-feasibility-${requestOffFeasibility?.status ?? 'feasible'}`}
          aria-label="Request-off staffing feasibility"
        >
          <div className="night-feasibility-heading">
            <div>
              <strong>Request-off feasibility</strong>
              <span>{requestOffFeasibility?.interpretation}</span>
            </div>
            <span className={`request-off-feasibility-badge request-off-feasibility-badge-${requestOffFeasibility?.status ?? 'feasible'}`}>
              {requestOffFeasibility?.status === 'infeasible' ? 'Shortage found' : 'Within capacity'}
            </span>
          </div>
          {requestOffFeasibility?.affected_dates.length ? (
            <div className="request-off-feasibility-dates">
              {requestOffFeasibility.affected_dates.map((row) => (
                <article key={row.date}>
                  <strong>{formatDate(row.date)}</strong>
                  <span>{row.shortage} uncovered position{row.shortage === 1 ? '' : 's'}</span>
                  <dl>
                    <div><dt>Required at once</dt><dd>{row.required_staffing}</dd></div>
                    <div><dt>Maximum staffable</dt><dd>{row.maximum_staffable}</dd></div>
                    <div><dt>Requested off</dt><dd>{row.physicians_requested_off}</dd></div>
                  </dl>
                </article>
              ))}
            </div>
          ) : null}
          <small>{requestOffFeasibility?.scope_note}</small>
        </section>
        )}
        {!weekendFeasibilityPass && (
        <section
          className={`weekend-feasibility-card weekend-feasibility-${weekendFeasibilityTone}`}
          aria-label="Weekend feasibility"
        >
          <div className="night-feasibility-heading">
            <div>
              <strong>Weekend feasibility</strong>
              <span>{weekendFeasibility?.interpretation}</span>
            </div>
            <span className={`weekend-feasibility-badge weekend-feasibility-badge-${weekendFeasibilityTone}`}>
              {weekendFeasibilityTone === 'green'
                ? 'No conflict found'
                : weekendFeasibilityTone === 'red'
                  ? 'Maximum violation'
                  : 'Minimum shortfall'}
            </span>
          </div>
          <dl>
            <div><dt>Weekend-designated slots</dt><dd>{weekendFeasibility?.weekend_shift_slots ?? 0}</dd></div>
            <div><dt>Fixed weekend assignments</dt><dd>{weekendFeasibility?.fixed_weekend_shifts ?? 0}</dd></div>
            <div><dt>Configured rules checked</dt><dd>{weekendFeasibility?.checked_rule_count ?? 0}</dd></div>
          </dl>
          {weekendFeasibility?.volume_periods.some((period) => period.status !== 'within_range') ? (
            <div className="weekend-feasibility-conflicts">
              {weekendFeasibility.volume_periods
                .filter((period) => period.status !== 'within_range')
                .map((period) => (
                  <article key={`weekend-volume-${period.period_type}-${period.period_start}`}>
                    <strong>{nightPeriodLabel(period.period_type, period.period_start, period.period_end)} volume range</strong>
                    <span>{formatDate(period.period_start)}–{formatDate(period.period_end)}</span>
                    <p>
                      {period.remaining_weekend_assignments} remaining assignment(s) must fit inside the configured aggregate range of{' '}
                      {period.remaining_minimum_weekend_assignments}–{period.remaining_maximum_weekend_assignments === null ? 'unlimited' : period.remaining_maximum_weekend_assignments}.
                    </p>
                    {period.range_adjustment && (
                      <p><strong>Recommended range adjustment:</strong> {period.range_adjustment.explanation}</p>
                    )}
                  </article>
                ))}
            </div>
          ) : null}
          {weekendFeasibility?.conflicts.length ? (
            <div className="weekend-feasibility-conflicts">
              {weekendFeasibility.conflicts.map((conflict, index) => (
                <article key={`${conflict.rule}-${conflict.physician}-${conflict.period_start}-${index}`}>
                  <strong>{conflict.rule}{conflict.physician ? ` · ${conflict.physician}` : ''}</strong>
                  <span>{formatDate(conflict.period_start)}–{formatDate(conflict.period_end)}</span>
                  <p>{conflict.explanation}</p>
                </article>
              ))}
            </div>
          ) : null}
          <small>{weekendFeasibility?.scope_note}</small>
        </section>
        )}
        </>
      )}

      {optimizerRuns.length > 0 && (
        <div className="optimizer-run-selector-panel">
          {selectedRunForActions && completedOptimizerRuns.length > 0 && (
            <div className="optimizer-run-selector-main">
              <div className="optimizer-run-select-status">
                <label className="facility-field optimizer-run-select">
                  <span>{isOptimizing ? 'Select run to view' : 'Select to activate'}</span>
                  <select
                    value={selectedRunForActions.id}
                    onChange={(event) => {
                      const nextRun = completedOptimizerRuns.find((run) => run.id === Number(event.target.value))
                      if (nextRun) {
                        void selectOptimizerRun(nextRun)
                      }
                    }}
                    disabled={isBuildMutationBusy}
                  >
                    {completedOptimizerRuns.map((run) => (
                      <option key={run.id} value={run.id}>
                        {optimizerRunLabel(run)}
                      </option>
                    ))}
                  </select>
                </label>
                {selectedRunForActions.is_active && (
                  <span className="optimizer-active-indicator">Active</span>
                )}
              </div>
              <div className="optimizer-run-actions">
                {['PRE_BUILD', 'BUILD'].includes(context.schedule_block.build_status) && (
                  <button
                    type="button"
                    className="primary-action"
                    onClick={() => void previewOptimizerRun(selectedRunForActions)}
                    disabled={!context.can_manage_build_workspace || isMutatingBuild || !isCompletedOptimizerRun(selectedRunForActions) || selectedRunForActions.has_pending_manual_changes || selectedRunForActions.score_is_stale}
                    title={selectedRunForActions.score_is_stale ? 'This run predates acknowledged Shift Builder changes. Start a new optimizer run from it first.' : undefined}
                  >
                    {isPreviewingRunId === selectedRunForActions.id ? 'Changing status...' : 'Change status to Preview'}
                  </button>
                )}
                {context.schedule_block.build_status === 'PREVIEW'
                  && context.schedule_block.preview_optimizer_run === selectedRunForActions.id && (
                  <button
                    type="button"
                    className="primary-action"
                    onClick={() => void publishOptimizerRun(selectedRunForActions)}
                    disabled={!context.can_publish_schedule || isMutatingBuild || !isCompletedOptimizerRun(selectedRunForActions)}
                  >
                    {isPublishingRunId === selectedRunForActions.id ? 'Publishing...' : `Publish Run ${selectedRunForActions.run_number}`}
                  </button>
                )}
                {context.schedule_block.build_status === 'PREVIEW'
                  && context.schedule_block.preview_optimizer_run !== selectedRunForActions.id && (
                  <button type="button" className="secondary" disabled>
                    Previewing Run {context.schedule_block.preview_run_number ?? '-'}
                  </button>
                )}
                {selectedRunForActions.has_pending_manual_changes && (
                  <>
                    <button
                      type="button"
                      className="secondary"
                      onClick={() => void saveManualChanges('new')}
                      disabled={!canManageRunActions || isMutatingBuild}
                    >
                      {manualSaveAction === 'new' ? 'Saving...' : 'Save as New Run'}
                    </button>
                    <button
                      type="button"
                      className="secondary"
                      onClick={() => void saveManualChanges('current')}
                      disabled={!canManageRunActions || isMutatingBuild}
                    >
                      {manualSaveAction === 'current' ? 'Saving...' : 'Save Current Run'}
                    </button>
                  </>
                )}
                {context.schedule_block.published_at && !selectedRunForActions.is_published ? (
                  <button type="button" className="secondary build-violations-link" disabled title="Only the frozen published-run report is available for a published schedule.">
                    Violations
                  </button>
                ) : (
                  <Link
                    className="secondary build-workspace-link-button build-violations-link"
                    to={`/schedule-versions/${selectedRunForActions.schedule_version}/violations?optimizer_run_id=${selectedRunForActions.id}`}
                  >
                    Violations
                  </Link>
                )}
                <button
                  type="button"
                  className="secondary danger-action"
                  onClick={() => void deleteOptimizerRun(selectedRunForActions)}
                  disabled={!canManageRunDeletion || isMutatingBuild || Boolean(runDeleteProtectionReason(selectedRunForActions))}
                  title={runDeleteProtectionReason(selectedRunForActions) ?? undefined}
                >
                  {deletingRunId === selectedRunForActions.id ? 'Deleting...' : 'Delete'}
                </button>
              </div>
              {runDeleteProtectionReason(selectedRunForActions) && (
                <span className="optimizer-run-delete-reason" role="status">
                  {runDeleteProtectionReason(selectedRunForActions)}
                </span>
              )}
            </div>
          )}
          <button
            type="button"
            className="secondary optimizer-history-toggle"
            onClick={() => setShowRunHistory((current) => !current)}
            aria-expanded={showRunHistory}
          >
            {showRunHistory
              ? 'Hide run management'
              : `Manage / delete runs (${optimizerRuns.length})`}
          </button>
          {showRunHistory && (
            <>
              {selectedRunIdsForCurrentVersion.length > 0 && (
              <div className="optimizer-run-bulk-actions">
                <span role="status">
                  {eligibleSelectedRunIds.length} eligible run{eligibleSelectedRunIds.length === 1 ? '' : 's'} selected
                </span>
                <button
                  type="button"
                  className="secondary danger-action"
                  onClick={() => void bulkDeleteOptimizerRuns()}
                  disabled={!canManageRunDeletion || isRunDeletionBusy || eligibleSelectedRunIds.length === 0}
                >
                  {isBulkDeletingRuns ? 'Deleting Selected...' : `Delete Selected Runs (${eligibleSelectedRunIds.length})`}
                </button>
              </div>
              )}
              <div className="optimizer-runs-list">
              {optimizerRuns.map((run) => (
                <div
                  className={`optimizer-run-row${selectedOptimizerRunId === run.id ? ' optimizer-run-row-selected' : ''}`}
                  key={run.id}
                >
                  <label
                    className="optimizer-run-delete-select"
                    title={runDeleteProtectionReason(run) ?? `Select Run ${run.run_number} for deletion. Shift-click to select a range.`}
                  >
                    <input
                      type="checkbox"
                      aria-label={`Select optimizer run ${run.run_number} for deletion`}
                      checked={selectedRunIdsForCurrentVersion.includes(run.id)}
                      disabled={!canManageRunDeletion || isRunDeletionBusy || Boolean(runDeleteProtectionReason(run))}
                      onChange={(event) => {
                        updateRunDeleteSelection(
                          run.id,
                          event.target.checked,
                          (event.nativeEvent as MouseEvent).shiftKey,
                        )
                      }}
                    />
                  </label>
                  <div>
                    {run.scheduler_comment?.trim() && (
                      <span
                        className="optimizer-run-comment-indicator"
                        tabIndex={0}
                        aria-label={`Scheduler comment for Run ${run.run_number}`}
                      >
                        <span aria-hidden="true">💬</span>
                        <span className="optimizer-run-comment-popover" role="tooltip">
                          <strong>Scheduler comment</strong>
                          <span>{run.scheduler_comment}</span>
                          {run.scheduler_comment_updated_by_name && (
                            <small>
                              Updated by {run.scheduler_comment_updated_by_name}
                              {run.scheduler_comment_updated_at ? ` · ${formatTimestamp(run.scheduler_comment_updated_at)}` : ''}
                            </small>
                          )}
                        </span>
                      </span>
                    )}
                    <strong>Run {run.run_number}</strong>
                    {run.is_published && <strong>Published</strong>}
                    <span>{optimizerRunStatusLabel(run)}</span>
                    <span>Started by {run.created_by_name || 'Unknown user'}</span>
                    <span>{optimizerRunStartLabel(run)}</span>
                    <span>Starting penalty {formatScore(run.initial_score)}</span>
                    <span>{optimizerRunScoreLabel(run)}</span>
                    <span>{run.optimization_focus === 'DISTRIBUTION' ? 'Facility/Shift distribution focus' : 'Standard optimization'}</span>
                    {(run.run_kind === 'OPTIMIZER_V2' || run.run_kind === 'OPTIMIZER_V2_TEST') && <span>Atlas V2</span>}
                    {run.run_kind === 'OPTIMIZER_V3' && <span>ATLAS V3</span>}
                    {run.score_is_stale && <span>Stored under prior schedule/rules</span>}
                    <span>{formatTimestamp(run.created_at)}</span>
                    {run.runtime_seconds != null && <span>Total time {formatRuntimeMinutes(run.runtime_seconds)}</span>}
                  </div>
                  <div className="optimizer-run-row-actions">
                    {isCompletedOptimizerRun(run) && (!context.schedule_block.published_at || run.is_published) ? (
                      <Link
                        className="secondary build-workspace-link-button build-violations-link"
                        to={`/schedule-versions/${run.schedule_version}/violations?optimizer_run_id=${run.id}`}
                      >
                        Violations
                      </Link>
                    ) : (
                      <button type="button" className="secondary" disabled>
                        Violations
                      </button>
                    )}
                    <button
                      type="button"
                      className="secondary danger-action"
                      onClick={() => void deleteOptimizerRun(run)}
                      disabled={!canManageRunDeletion || isRunDeletionBusy || Boolean(runDeleteProtectionReason(run))}
                      title={runDeleteProtectionReason(run) ?? undefined}
                    >
                      {deletingRunId === run.id ? 'Deleting...' : 'Delete'}
                    </button>
                  </div>
                </div>
              ))}
              </div>
            </>
          )}
        </div>
      )}

      {optimizerSummary && (
        <section className="optimizer-summary-card" aria-live="polite">
          {selectedRunForActions?.score_is_stale && (
            <div className="optimizer-score-stale" role="status">
              Score was stored before later schedule or rule changes. Recalculate Score before comparing it with current-rule runs.
            </div>
          )}
          <div className="optimizer-summary-grid">
            <div>
              <span>Starting penalty</span>
              <strong>{(optimizerSummary.initial_score ?? optimizerSummary.total_score).toFixed(1)}</strong>
            </div>
            <div>
              <span>Final penalty</span>
              <strong>{(optimizerSummary.final_score ?? optimizerSummary.total_score).toFixed(1)}</strong>
            </div>
            <div>
              <span>Improvements</span>
              <strong>{optimizerSummary.improvement_count ?? (optimizerSummary.optimizer_engine === 'V3' ? '—' : 0)}</strong>
            </div>
            <div>
              <span>Iterations</span>
              <strong>{optimizerSummary.iterations_run ?? (optimizerSummary.optimizer_engine === 'V3' ? '—' : 0)}</strong>
            </div>
            <div>
              <span>Assignments made</span>
              <strong>{optimizerSummary.assignments_made ?? '—'}</strong>
            </div>
            <div>
              <span>Unfilled shifts</span>
              <strong>{optimizerSummary.unfilled_shift_count}</strong>
            </div>
            <div>
              <span>Request score</span>
              <strong>{(optimizerSummary.score_breakdown?.request_score ?? 0).toFixed(1)}</strong>
            </div>
            <div>
              <span>Workload score</span>
              <strong>{(optimizerSummary.score_breakdown?.workload_score ?? 0).toFixed(1)}</strong>
            </div>
            <div>
              <span>Night score</span>
              <strong>{(optimizerSummary.score_breakdown?.night_score ?? 0).toFixed(1)}</strong>
            </div>
            <div>
              <span>Same shift score</span>
              <strong>{(optimizerSummary.score_breakdown?.same_shift_score ?? 0).toFixed(1)}</strong>
            </div>
            <div>
              <span>Coverage score</span>
              <strong>{(optimizerSummary.score_breakdown?.coverage_score ?? 0).toFixed(1)}</strong>
            </div>
            <div>
              <span>Rest / overlap</span>
              <strong>{optimizerSummary.final_rest_violations ?? 0} / {optimizerSummary.final_overlap_violations ?? 0}</strong>
            </div>
          </div>

          <div className="optimizer-detail-actions">
            <button
              type="button"
              className="secondary"
              onClick={() => setShowScoreDetails((current) => !current)}
              aria-expanded={showScoreDetails}
            >
              {showScoreDetails ? 'Hide score details' : 'Show score details'}
            </button>
            {selectedRunForActions?.is_active && isCompletedOptimizerRun(selectedRunForActions) && (
              <div className="optimizer-run-comment-editor">
                <label htmlFor={`optimizer-run-comment-${selectedRunForActions.id}`}>
                  Active Run comment
                </label>
                <textarea
                  id={`optimizer-run-comment-${selectedRunForActions.id}`}
                  value={schedulerCommentDraft}
                  onChange={(event) => setSchedulerCommentDraft(event.target.value)}
                  maxLength={2000}
                  rows={1}
                  placeholder="Scheduler notes about this run"
                />
                <button
                  type="button"
                  className="secondary"
                  onClick={() => void saveSchedulerComment()}
                  disabled={
                    isSavingSchedulerComment
                    || schedulerCommentDraft.trim() === (selectedRunForActions.scheduler_comment ?? '').trim()
                  }
                >
                  {isSavingSchedulerComment ? 'Saving...' : 'Save comment'}
                </button>
              </div>
            )}
            {optimizerSummary.workload_summary?.length ? (
              <button
                type="button"
                className="secondary"
                onClick={() => setShowWorkloadDetails((current) => !current)}
                aria-expanded={showWorkloadDetails}
              >
                {showWorkloadDetails ? 'Hide workload details' : 'Show workload details'}
              </button>
            ) : null}
            {optimizerSummary.debug && (
              <button
                type="button"
                className="secondary"
                onClick={() => setShowOptimizerDebug((current) => !current)}
                aria-expanded={showOptimizerDebug}
              >
                {showOptimizerDebug ? 'Hide optimizer debug' : 'Show optimizer debug'}
              </button>
            )}
          </div>

          {showScoreDetails && (
            <div className="optimizer-extra-grid">
              <div>
                <span>Underutilization score</span>
                <strong>{(optimizerSummary.score_breakdown?.underutilization_score ?? 0).toFixed(1)}</strong>
              </div>
              <div>
                <span>Consecutive days score</span>
                <strong>{(optimizerSummary.score_breakdown?.consecutive_days_score ?? 0).toFixed(1)}</strong>
              </div>
              <div>
                <span>Weekend score</span>
                <strong>{(optimizerSummary.score_breakdown?.weekend_score ?? 0).toFixed(1)}</strong>
              </div>
              <div>
                <span>Shift rule score</span>
                <strong>{(optimizerSummary.score_breakdown?.shift_rule_score ?? 0).toFixed(1)}</strong>
              </div>
              <div>
                <span>Facility distribution</span>
                <strong>{formatDistribution(
                  optimizerSummary.proportionality?.facility ?? 0,
                  optimizerSummary.proportionality?.unit,
                )}</strong>
              </div>
              <div>
                <span>Time distribution</span>
                <strong>{formatDistribution(
                  optimizerSummary.proportionality?.time_of_day ?? 0,
                  optimizerSummary.proportionality?.unit,
                )}</strong>
              </div>
              <div>
                <span>Request violations</span>
                <strong>{optimizerSummary.request_violations_summary?.violations ?? 0}</strong>
              </div>
              <div>
                <span>Same shift violations</span>
                <strong>{optimizerSummary.same_shift_violations_count ?? 0}</strong>
              </div>
              <div>
                <span>Night violations</span>
                <strong>{optimizerSummary.night_violations_count ?? 0}</strong>
              </div>
              <div>
                <span>Night fixes kept</span>
                <strong>{optimizerSummary.night_fix_improvements ?? 0}</strong>
              </div>
              <div>
                <span>Rest rejections</span>
                <strong>{optimizerSummary.candidate_rest_rejections ?? optimizerSummary.rest_violations_blocked ?? 0}</strong>
              </div>
              {optimizerSummary.assignments_cleared !== undefined && (
                <div>
                  <span>Assignments cleared</span>
                  <strong>{optimizerSummary.assignments_cleared}</strong>
                </div>
              )}
            </div>
          )}

          {showWorkloadDetails && optimizerSummary.workload_summary?.length ? (
            <div className="optimizer-workload-grid">
              {[...optimizerSummary.workload_summary]
                .sort((left, right) => left.physician_name.localeCompare(right.physician_name))
                .map((item) => {
                  const nightCount = item.night_shifts ?? 0
                  return (
                    <div className="optimizer-workload-item" key={item.physician_id}>
                      <div>
                        <strong>{item.physician_name}</strong>
                        <span>
                          {item.assigned_shifts} shifts, {item.assigned_hours.toFixed(1)}h, {nightCount} {nightCount === 1 ? 'night' : 'nights'}
                        </span>
                      </div>
                      <small>
                        {item.contract_name ?? 'No contract'} · {workloadRangeLabel(item.effective_workload_range)}
                        {item.score_contribution !== undefined ? ` · score ${item.score_contribution.toFixed(1)}` : ''}
                      </small>
                    </div>
                  )
                })}
            </div>
          ) : null}

          {showOptimizerDebug && optimizerSummary.debug && (
            <div className="optimizer-debug-panel">
              <div className="optimizer-debug-toolbar">
                <button
                  type="button"
                  className="secondary"
                  onClick={() => void copyOptimizerDebug()}
                >
                  {debugCopyStatus === 'copied'
                    ? 'Copied'
                    : debugCopyStatus === 'failed'
                      ? 'Copy failed'
                      : 'Copy Debug JSON'}
                </button>
                <button
                  type="button"
                  className="secondary"
                  onClick={() => void copyScoreSummary()}
                >
                  {summaryCopyStatus === 'copied'
                    ? 'Copied'
                    : summaryCopyStatus === 'failed'
                      ? 'Copy failed'
                      : 'Copy Score Summary'}
                </button>
              </div>
              <pre className="optimizer-debug-details">
                {debugJsonText()}
              </pre>
            </div>
          )}
        </section>
      )}

      {!context.shift_instances.length ? (
        <div className="build-workspace-empty">
          <strong>{isGenerating ? 'Preparing schedule shifts…' : 'Schedule shifts are not available.'}</strong>
        </div>
      ) : (
        <>
          <div className="build-calendar-toolbar">
            <button
              type="button"
              onClick={() => setVisibleMonth(new Date(Date.UTC(visibleMonth.getUTCFullYear(), visibleMonth.getUTCMonth() - 1, 1)))}
              disabled={startOfMonthUtc(visibleMonth) <= startOfMonthUtc(blockStart)}
            >
              Previous
            </button>
            <strong>{monthLabel(visibleMonth)}</strong>
            <button
              type="button"
              onClick={() => setVisibleMonth(new Date(Date.UTC(visibleMonth.getUTCFullYear(), visibleMonth.getUTCMonth() + 1, 1)))}
              disabled={startOfMonthUtc(visibleMonth) >= startOfMonthUtc(blockEnd)}
            >
              Next
            </button>
            <label className="build-calendar-physician-filter">
              <span>Physician</span>
              <select
                value={calendarPhysicianId ?? ''}
                onChange={(event) => setCalendarPhysicianId(Number(event.target.value) || null)}
              >
                <option value="">All physicians</option>
                {calendarPhysicians.map((physician) => (
                  <option key={physician.id} value={physician.id}>{physician.name}</option>
                ))}
              </select>
            </label>
          </div>

          {calendarPhysicianId && (
            <div className="build-calendar-filter-summary">
              <span>
                {isCalendarViolationLoading
                  ? 'Loading violations and requests…'
                  : `${selectedCalendarViolationUser?.display_name ?? 'Selected physician'} · ${selectedCalendarViolationUser?.violations.length ?? 0} violation(s) · ${calendarRequests.length} active request(s)`}
              </span>
              {calendarViolationError && <span className="build-calendar-filter-error">{calendarViolationError}</span>}
              <button
                type="button"
                className="build-calendar-unlock-button"
                onClick={() => void unlockSelectedPhysicianShifts()}
                disabled={!canEditAssignments || isMutatingBuild || selectedPhysicianLockedShiftCount === 0}
                title={selectedPhysicianLockedShiftCount === 0 ? 'This physician has no locked shifts in the current schedule.' : undefined}
              >
                {isUnlockingPhysicianShifts
                  ? 'Unlocking…'
                  : `Unlock all locked shifts (${selectedPhysicianLockedShiftCount})`}
              </button>
              <button type="button" onClick={() => setCalendarPhysicianId(null)}>Show all physicians</button>
            </div>
          )}

          <div className="build-calendar">
            <div className="build-calendar-weekdays">
              {['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].map((day) => (
                <div key={day}>{day}</div>
              ))}
            </div>
            <div className="build-calendar-grid">
              {calendarCells.map((cell) => {
                if (!cell.date) {
                  return <div key={cell.key} className="build-day build-day-empty" />
                }
                if (!cell.inRange) {
                  return <div key={cell.key} className="build-day build-day-disabled" />
                }

                const dateKey = toIsoDateUtc(cell.date)
                const instances = (instancesByDate.get(dateKey) ?? []).filter((instance) => (
                  !calendarPhysicianId
                  || instance.assignments.some((assignment) => assignment.physician === calendarPhysicianId)
                ))
                const dateViolations = calendarViolationsByDate.get(dateKey) ?? []
                const dateRequests = calendarRequestsByDate.get(dateKey) ?? []
                return (
                  <div key={cell.key} className="build-day">
                    <div className="build-day-heading">
                      <div className="build-day-number">{cell.date.getUTCDate()}</div>
                      <div className="build-day-markers">
                        {dateRequests.length > 0 && (
                          <div className="build-request-hover">
                            <span
                              className="build-request-icon"
                              role="img"
                              aria-label={`${dateRequests.length} active request${dateRequests.length === 1 ? '' : 's'} on ${formatDate(dateKey)}`}
                            >R
                            </span>
                            <div className="build-request-popover" role="tooltip">
                              <strong>{formatDate(dateKey)} requests</strong>
                              {dateRequests.map((requestItem) => (
                                <div
                                  className={`build-request-item build-request-item-${requestItem.request_scope.toLowerCase()}`}
                                  key={requestItem.id}
                                >
                                  <b>{requestItem.request_scope === 'ADMIN' ? 'Admin request' : 'User request'}</b>
                                  <span>
                                    {readableRequestType(requestItem.request_type)} · {requestItem.weight.charAt(0) + requestItem.weight.slice(1).toLowerCase()}
                                  </span>
                                  <small>
                                    {requestItem.shift_template_details.length
                                      ? requestItem.shift_template_details.map((template) => `${template.name} (${template.facility_name})`).join(', ')
                                      : 'Applies to the full day'}
                                  </small>
                                </div>
                              ))}
                            </div>
                          </div>
                        )}
                        {dateViolations.length > 0 && (
                          <div className="build-violation-hover">
                            <span
                              className="build-violation-icon"
                              role="img"
                              aria-label={`${dateViolations.length} violation${dateViolations.length === 1 ? '' : 's'} on ${formatDate(dateKey)}`}
                            >!
                            </span>
                            <div className="build-violation-popover" role="tooltip">
                              <strong>{formatDate(dateKey)}</strong>
                              {dateViolations.map((violation, index) => (
                                <div className="build-violation-item" key={`${violation.violation_type}-${index}`}>
                                  <b>{violation.violation_type.split('_').map((part) => part.charAt(0) + part.slice(1).toLowerCase()).join(' ')}</b>
                                  <span>{violation.explanation}</span>
                                  <small>
                                    Configured: {violation.configured_limit ?? '-'} · Actual: {violation.actual_value ?? '-'} · Penalty: {violation.penalty_amount.toLocaleString()}
                                  </small>
                                </div>
                              ))}
                            </div>
                          </div>
                        )}
                      </div>
                    </div>
                    {instances.map((instance) => (
                      <button
                        key={instance.id}
                        type="button"
                        className="build-shift-chip"
                        aria-expanded={assignmentTarget?.id === instance.id}
                        onClick={(event) => void openAssignments(instance, event.currentTarget)}
                      >
                        {shiftLabel(instance)}
                      </button>
                    ))}
                  </div>
                )
              })}
            </div>
          </div>
        </>
      )}

      {displayedShift && popoverPosition && (
        <div className="assignment-modal-backdrop"><div
          ref={assignmentPopoverRef}
          className="assignment-popover assignment-modal"
          role="dialog"
          aria-label={`Assignments for ${displayedShift.shift_template_name}`}
        >
          <div className="assignment-popover-header">
            <div>
              <strong>
                {displayedShift.facility_short_name}{' '}
                {formatTime(displayedShift.template_start_time)}-{formatTime(displayedShift.template_end_time)}
              </strong>
              <span>
                {formatDate(displayedShift.date)} · {displayedShift.assigned_count}/{displayedShift.required_staffing} staffed
              </span>
            </div>
            <button
              type="button"
              aria-label="Close assignment popover"
              disabled={isAssignmentSaving}
              onClick={closeAssignments}
            >
              ×
            </button>
          </div>

          {assignmentError && <div className="assignment-popover-error">{assignmentError}</div>}
          {isAssignmentLoading ? (
            <div className="assignment-popover-state">Loading assignments...</div>
          ) : assignmentContext && (
            <>
              <div className="assignment-modal-details">
                <span>Shift</span><strong>{displayedShift.shift_template_name}</strong>
                <span>Facility</span><strong>{displayedShift.facility_short_name}</strong>
                <span>Time</span><strong>{formatTime(displayedShift.template_start_time)}–{formatTime(displayedShift.template_end_time)}</strong>
                <span>Staffing</span><strong>{displayedShift.assigned_count}/{displayedShift.required_staffing}</strong>
                <span>Source</span><strong>{displayedShift.assignments.find((item) => item.id === editingAssignmentId)?.assignment_source ?? 'OPEN'}</strong>
              </div>

              {!canEditAssignments ? (
                <div className="assignment-popover-state">
                  Assignments can only be edited in a BUILD Schedule Version.
                </div>
              ) : (
                <div className="assignment-popover-picker">
                  {displayedShift.assignments.length > 1 && <label>Assignment slot<select value={editingAssignmentId ?? ''} onChange={(event) => {
                    const assignment = displayedShift.assignments.find((item) => item.id === Number(event.target.value))
                    setEditingAssignmentId(assignment?.id ?? null); setSelectedPhysicianId(assignment?.physician ?? null)
                    setLockAssignment(assignment?.is_locked ?? false)
                  }}>{displayedShift.assignments.map((assignment) => <option key={assignment.id} value={assignment.id}>{assignment.physician_name}</option>)}</select></label>}
                  <label>Assigned physician<select value={selectedPhysicianId ?? ''} onChange={(event) => setSelectedPhysicianId(Number(event.target.value) || null)}>
                    <option value="">Select physician</option>
                    {assignmentContext.eligible_physicians.filter((physician) => physician.can_assign || physician.id === selectedPhysicianId).map((physician) => <option key={physician.id} value={physician.id}>{physician.name}</option>)}
                  </select></label>
                  <label className="assignment-lock-option"><input type="checkbox" checked={lockAssignment} onChange={(event) => setLockAssignment(event.target.checked)} />
                    Lock this assignment during optimizer runs
                  </label>
                  <label className="assignment-lock-option"><input type="checkbox" checked={lockOpen} onChange={(event) => setLockOpen(event.target.checked)} />Lock open during optimizer runs</label>
                  <div className="assignment-modal-actions">
                    <button type="button" className="primary-action" disabled={!selectedPhysicianId || isAssignmentSaving} onClick={() => void saveAssignment()}>Save Assignment</button>
                    <button type="button" className="secondary" disabled={isAssignmentSaving} onClick={() => void markOpen()}>Mark Open</button>
                    <button type="button" className="secondary" disabled={isAssignmentSaving} onClick={closeAssignments}>Cancel</button>
                  </div>
                </div>
              )}
            </>
          )}
        </div></div>
      )}
      </>}
    </div>
  )
}
