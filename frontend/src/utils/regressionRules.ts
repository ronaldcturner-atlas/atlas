export const DEFAULT_AUTHENTICATED_PATH = '/'

export type OptimizerStartSelection =
  | 'PREVIOUS_OPTIMIZER_RUN'
  | 'CURRENT_SCHEDULE'
  | 'ORIGINAL_PUBLISHED_SCHEDULE'
  | 'FRESH_FILL'

export type OptimizerStartOption = {
  value: OptimizerStartSelection
  label: string
  disabled?: boolean
}

export function optimizerStartOptions({
  hasCurrentLiveSchedule,
  hasOriginalPublishedSnapshot,
}: {
  hasCurrentLiveSchedule: boolean
  hasOriginalPublishedSnapshot: boolean
}): OptimizerStartOption[] {
  return [
    { value: 'PREVIOUS_OPTIMIZER_RUN', label: 'Previous Optimizer Run' },
    ...(hasCurrentLiveSchedule
      ? [{ value: 'CURRENT_SCHEDULE' as const, label: 'Current Live Schedule' }]
      : []),
    {
      value: 'ORIGINAL_PUBLISHED_SCHEDULE',
      label: 'Original Published Schedule',
      disabled: !hasOriginalPublishedSnapshot,
    },
    { value: 'FRESH_FILL', label: 'Fresh Fill' },
  ]
}

export function optimizerRecalculateTarget<T>(
  startMode: OptimizerStartSelection,
  startingRun: T | null,
  viewedRun: T | null,
) {
  return startMode === 'PREVIOUS_OPTIMIZER_RUN' ? startingRun : viewedRun
}

export function shouldTickOptimizerClock(
  runningRuns: Array<{ started_at?: string | null }>,
) {
  // A newly queued run may not have started_at yet. Polling fills that value
  // without changing the run id, so the clock must already be ticking rather
  // than waiting for a dependency change that will never occur.
  return runningRuns.length > 0
}

type OptimizerPollingRun = {
  id: number
  status: string
  is_internal_lane?: boolean
  live_best_score?: string | number | null
  final_score?: string | number | null
}

export function mergeOptimizerPollResults<T extends OptimizerPollingRun>(
  currentRuns: T[],
  responses: Array<T | null>,
) {
  const hasPublicTerminalRun = responses.some((run) => (
    run !== null && run.status !== 'RUNNING' && !run.is_internal_lane
  ))

  return currentRuns.map((currentRun) => {
    const updatedRun = responses.find((run) => run?.id === currentRun.id)
    if (!updatedRun) return currentRun

    if (
      !hasPublicTerminalRun
      && updatedRun.is_internal_lane
      && updatedRun.status !== 'RUNNING'
    ) {
      // Temporary lanes are deleted only after the group winner is promoted.
      // Keep terminal lane ids in the polling set during that handoff while
      // still accepting fresh scores from every lane that remains active.
      return {
        ...currentRun,
        ...updatedRun,
        status: currentRun.status,
        live_best_score: updatedRun.status === 'COMPLETED'
          ? updatedRun.final_score ?? currentRun.live_best_score ?? null
          : null,
      }
    }

    return { ...currentRun, ...updatedRun }
  })
}

export function assignablePhysicians<T extends { can_assign: boolean; already_assigned: boolean }>(
  physicians: T[],
) {
  return physicians.filter((physician) => physician.can_assign && !physician.already_assigned)
}

export function penaltyContributingRows<
  T extends { total_penalty: number; score_component: string },
>(rows: T[]) {
  return rows.filter((row) => (
    row.total_penalty > 0
    && row.score_component !== 'coverage_score'
    && row.score_component !== 'overlap_score'
  ))
}

type PendingTrade = {
  status: string
  requester_id: number
  recipient_id: number | null
  offered_assignment: { id: number } | null
  requested_assignment: { id: number } | null
}

export function pendingTradeHighlights(trades: PendingTrade[], physicianId: number | null) {
  const sentAssignmentIds = new Set<number>()
  const receivedAssignmentIds = new Set<number>()
  if (physicianId === null) return { sentAssignmentIds, receivedAssignmentIds }

  trades
    .filter((trade) => ['PENDING_RECIPIENT', 'PENDING_SCHEDULER'].includes(trade.status))
    .forEach((trade) => {
      const destination = trade.requester_id === physicianId
        ? sentAssignmentIds
        : trade.recipient_id === physicianId
          ? receivedAssignmentIds
          : null
      if (!destination) return
      if (trade.offered_assignment) destination.add(trade.offered_assignment.id)
      if (trade.requested_assignment) destination.add(trade.requested_assignment.id)
    })

  return { sentAssignmentIds, receivedAssignmentIds }
}

type TradeRequestAttention = {
  status: string
  requester_id: number
  recipient_id: number | null
  can_accept: boolean
  can_cancel: boolean
  can_review: boolean
  is_unseen: boolean
}

export function tradeRequestAttention(
  trades: TradeRequestAttention[],
  physicianId: number | null,
) {
  return {
    pendingCount: trades.filter((trade) => (
      ['PENDING_RECIPIENT', 'PENDING_SCHEDULER'].includes(trade.status)
      && (
        trade.requester_id === physicianId
        || trade.recipient_id === physicianId
        || trade.can_review
      )
    )).length,
    hasUnseenIncoming: trades.some((trade) => trade.is_unseen),
  }
}

export function calendarYearOptions(
  shiftDates: string[],
  todayYear: number,
  viewYear: number,
) {
  const scheduleYears = shiftDates
    .map((date) => Number(date.slice(0, 4)))
    .filter(Number.isInteger)
  const firstYear = Math.min(todayYear - 5, viewYear, ...scheduleYears)
  const lastYear = Math.max(todayYear + 10, viewYear, ...scheduleYears)
  return Array.from({ length: lastYear - firstYear + 1 }, (_, index) => firstYear + index)
}

export function shiftHasStarted(startDateTime: string, nowMs = Date.now()) {
  const startMs = new Date(startDateTime).getTime()
  return Number.isFinite(startMs) && startMs <= nowMs
}

export function isVisibleInAvailableShifts(
  shift: {
    physician: number | null
    start_datetime: string
    posting_mode: 'PICKUP' | 'TRADE_ONLY' | null
    status: string
    can_pick_up: boolean
  },
  physicianId: number,
  nowMs = Date.now(),
) {
  if (shift.physician === physicianId) return true
  if (shiftHasStarted(shift.start_datetime, nowMs)) return false
  if (shift.posting_mode !== null) return true
  return shift.status.toLowerCase() === 'open' && shift.can_pick_up
}
