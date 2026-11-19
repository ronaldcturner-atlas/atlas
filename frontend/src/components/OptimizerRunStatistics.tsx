import React, { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'
import { API_BASE } from '../api'

type ShiftColumn = {
  id: number
  facility_id: number
  facility_name: string
  facility_short_name: string
  facility_sort_order: number
  name: string
  time_label: string
  start_time: string
  end_time: string
}

type MonthColumn = {
  key: string
  label: string
}

export type StatisticLimit = {
  minimum: number | null
  maximum: number | null
  rules?: Array<{
    name: string
    scope: string
    units: string
    minimum: number | null
    maximum: number | null
  }>
}

type StatisticsLimits = {
  total_hours?: StatisticLimit
  monthly_hours: Record<string, StatisticLimit>
  total_shifts?: StatisticLimit
  weekend_shifts?: StatisticLimit
  night_shifts?: StatisticLimit
  shift_counts: Record<string, StatisticLimit>
  facility_shift_counts: Record<string, StatisticLimit>
}

type StatisticsUser = {
  physician_id: number
  display_name: string
  first_name: string
  last_name: string
  total_hours: number
  monthly_hours: Record<string, number>
  total_shifts: number
  weekend_shifts: number
  night_shifts: number
  shift_counts: Record<string, number>
  limits: StatisticsLimits
}

type StatisticsResponse = {
  optimizer_run: { id: number; run_number: number; final_score: string | number | null }
  schedule_block: { id: number; name: string; start_date: string; end_date: string }
  month_columns: MonthColumn[]
  shift_columns: ShiftColumn[]
  users: StatisticsUser[]
}

type Props = {
  activeRunId: number | null
}

type StatisticLimitHoverCard = {
  value: number
  limit: StatisticLimit
  state: 'over-maximum' | 'under-minimum'
  left: number
  top: number
  above: boolean
}

export const STATISTIC_LIMIT_HOVER_DELAY_MS = 500

function apiError(data: unknown, fallback: string) {
  if (data && typeof data === 'object' && 'detail' in data && typeof data.detail === 'string') return data.detail
  return fallback
}

function displayHours(value: number) {
  return Number.isInteger(value) ? value.toLocaleString() : value.toFixed(1)
}

export function statisticLimitState(value: number, limit?: StatisticLimit) {
  if (limit?.maximum !== null && limit?.maximum !== undefined && value > limit.maximum) return 'over-maximum'
  if (limit?.minimum !== null && limit?.minimum !== undefined && value < limit.minimum) return 'under-minimum'
  return null
}

function statisticValueClassName(value: number, limit?: StatisticLimit) {
  const state = statisticLimitState(value, limit)
  if (state === 'over-maximum') return 'optimizer-statistics-over-maximum'
  if (state === 'under-minimum') return 'optimizer-statistics-under-minimum'
  return undefined
}

function violatedStatisticRules(value: number, limit: StatisticLimit) {
  return (limit.rules ?? []).filter((rule) => statisticLimitState(value, rule))
}

export default function OptimizerRunStatistics({ activeRunId }: Props) {
  const [activeTab, setActiveTab] = useState<'summary' | 'shifts'>('summary')
  const [data, setData] = useState<StatisticsResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [limitHoverCard, setLimitHoverCard] = useState<StatisticLimitHoverCard | null>(null)
  const limitHoverOpenTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  const limitHoverCloseTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  function cancelLimitHoverOpen() {
    if (limitHoverOpenTimer.current) {
      clearTimeout(limitHoverOpenTimer.current)
      limitHoverOpenTimer.current = null
    }
  }

  function cancelLimitHoverClose() {
    if (limitHoverCloseTimer.current) {
      clearTimeout(limitHoverCloseTimer.current)
      limitHoverCloseTimer.current = null
    }
  }

  function closeLimitHoverSoon() {
    cancelLimitHoverOpen()
    cancelLimitHoverClose()
    limitHoverCloseTimer.current = setTimeout(() => {
      setLimitHoverCard(null)
      limitHoverCloseTimer.current = null
    }, 120)
  }

  function closeLimitHoverNow() {
    cancelLimitHoverOpen()
    cancelLimitHoverClose()
    setLimitHoverCard(null)
  }

  function openLimitHover(event: React.MouseEvent<HTMLSpanElement>, value: number, limit?: StatisticLimit) {
    const state = statisticLimitState(value, limit)
    if (!state || !limit) return
    cancelLimitHoverOpen()
    cancelLimitHoverClose()
    setLimitHoverCard(null)
    const anchor = event.currentTarget.getBoundingClientRect()
    const popupWidth = Math.min(245, window.innerWidth - 24)
    const left = Math.max(12, Math.min(anchor.left, window.innerWidth - popupWidth - 12))
    const above = anchor.bottom + 130 > window.innerHeight
    const top = above ? anchor.top - 7 : anchor.bottom + 7
    limitHoverOpenTimer.current = setTimeout(() => {
      setLimitHoverCard({ value, limit, state, left, top, above })
      limitHoverOpenTimer.current = null
    }, STATISTIC_LIMIT_HOVER_DELAY_MS)
  }

  function statisticValue(value: number, limit?: StatisticLimit, label = String(value)) {
    const className = statisticValueClassName(value, limit)
    if (!className) return label
    return (
      <span
        className={`optimizer-statistics-limit-value ${className}`}
        onMouseEnter={(event) => openLimitHover(event, value, limit)}
        onMouseLeave={closeLimitHoverSoon}
      >
        {label}
      </span>
    )
  }

  useEffect(() => {
    if (!activeRunId) {
      setData(null)
      setError(null)
      return
    }
    const controller = new AbortController()
    setLoading(true)
    setError(null)
    fetch(`${API_BASE}/optimizer-runs/${activeRunId}/statistics/`, {
      credentials: 'include',
      signal: controller.signal,
    })
      .then(async (response) => {
        const responseData = await response.json().catch(() => ({}))
        if (!response.ok) throw new Error(apiError(responseData, 'Unable to load optimizer statistics.'))
        setData(responseData)
      })
      .catch((loadError) => {
        if (loadError instanceof DOMException && loadError.name === 'AbortError') return
        setError(loadError instanceof Error ? loadError.message : 'Unable to load optimizer statistics.')
      })
      .finally(() => setLoading(false))
    return () => controller.abort()
  }, [activeRunId])

  useEffect(() => () => {
    cancelLimitHoverOpen()
    cancelLimitHoverClose()
  }, [])

  const facilityGroups = useMemo(() => {
    const groups: Array<{ id: number; name: string; columns: ShiftColumn[] }> = []
    for (const column of data?.shift_columns ?? []) {
      const current = groups[groups.length - 1]
      if (!current || current.id !== column.facility_id) {
        groups.push({ id: column.facility_id, name: column.facility_short_name || column.facility_name, columns: [column] })
      } else {
        current.columns.push(column)
      }
    }
    return groups
  }, [data?.shift_columns])

  if (!activeRunId) {
    return <div className="optimizer-statistics-empty">Complete and activate an optimizer run to view schedule statistics.</div>
  }
  if (loading) return <div className="scheduler-loading">Loading active-run statistics...</div>
  if (error) return <div className="facilities-error">{error}</div>
  if (!data) return null

  const violatedHoverRules = limitHoverCard
    ? violatedStatisticRules(limitHoverCard.value, limitHoverCard.limit)
    : []

  return (
    <section className="optimizer-statistics">
      <div className="optimizer-statistics-heading">
        <div>
          <h3>Active Run {data.optimizer_run.run_number} Statistics</h3>
          <span>{data.users.length} users · final penalty {Number(data.optimizer_run.final_score ?? 0).toLocaleString()}</span>
        </div>
      </div>
      <div className="optimizer-statistics-tabs" role="tablist" aria-label="Optimizer statistics views">
        <button type="button" role="tab" aria-selected={activeTab === 'summary'} className={activeTab === 'summary' ? 'active' : ''} onClick={() => setActiveTab('summary')}>Summary</button>
        <button type="button" role="tab" aria-selected={activeTab === 'shifts'} className={activeTab === 'shifts' ? 'active' : ''} onClick={() => setActiveTab('shifts')}>Shift Distribution</button>
      </div>

      {activeTab === 'summary' ? (
        <div className="optimizer-statistics-table-wrap">
          <table className="scheduler-table optimizer-statistics-summary-table">
            <thead><tr><th>User</th><th>Total hours</th>{data.month_columns.map((month) => <th key={month.key}>{month.label} hours</th>)}<th>Total shifts</th><th>Weekend shifts</th><th>Night shifts</th></tr></thead>
            <tbody>
              {data.users.map((user) => <tr key={user.physician_id}>
                <th scope="row">{user.display_name}</th>
                <td>{statisticValue(user.total_hours, user.limits.total_hours, displayHours(user.total_hours))}</td>
                {data.month_columns.map((month) => {
                  const value = user.monthly_hours[month.key] ?? 0
                  return <td key={month.key}>{statisticValue(value, user.limits.monthly_hours[month.key], displayHours(value))}</td>
                })}
                <td>{statisticValue(user.total_shifts, user.limits.total_shifts)}</td>
                <td>{statisticValue(user.weekend_shifts, user.limits.weekend_shifts)}</td>
                <td>{statisticValue(user.night_shifts, user.limits.night_shifts)}</td>
              </tr>)}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="optimizer-statistics-table-wrap optimizer-shift-distribution-wrap">
          <table className="scheduler-table optimizer-shift-distribution-table">
            <thead>
              <tr><th rowSpan={2} className="optimizer-statistics-sticky-user">User</th>{facilityGroups.map((facility) => <th key={facility.id} colSpan={facility.columns.length + 1} className="optimizer-statistics-facility-heading">{facility.name}</th>)}</tr>
              <tr>{facilityGroups.flatMap((facility) => [
                ...facility.columns.map((shift) => <th key={shift.id} title={shift.name}>{shift.time_label}</th>),
                <th key={`facility-${facility.id}-total`} className="optimizer-statistics-total-heading">Total</th>,
              ])}</tr>
            </thead>
            <tbody>
              {data.users.map((user) => <tr key={user.physician_id}>
                <th scope="row" className="optimizer-statistics-sticky-user">{user.display_name}</th>
                {facilityGroups.flatMap((facility) => [
                  ...facility.columns.map((shift) => {
                    const value = user.shift_counts[String(shift.id)] ?? 0
                    return <td key={shift.id}>{statisticValue(value, user.limits.shift_counts[String(shift.id)])}</td>
                  }),
                  (() => {
                    const value = facility.columns.reduce((total, shift) => total + (user.shift_counts[String(shift.id)] ?? 0), 0)
                    return <td key={`facility-${facility.id}-total`} className="optimizer-statistics-total-cell">
                      {statisticValue(value, user.limits.facility_shift_counts[String(facility.id)])}
                    </td>
                  })(),
                ])}
              </tr>)}
            </tbody>
          </table>
        </div>
      )}
      {limitHoverCard && createPortal(
        <div
          className="optimizer-statistics-limit-popover"
          role="tooltip"
          style={{
            left: limitHoverCard.left,
            top: limitHoverCard.top,
            transform: limitHoverCard.above ? 'translateY(-100%)' : undefined,
          }}
          onMouseEnter={cancelLimitHoverClose}
          onMouseLeave={closeLimitHoverNow}
        >
          <strong>{limitHoverCard.state === 'over-maximum' ? 'Violated maximum rule' : 'Violated minimum rule'}</strong>
          <div className="optimizer-statistics-limit-current"><span>Current value</span><b>{displayHours(limitHoverCard.value)}</b></div>
          {(violatedHoverRules.length ? violatedHoverRules : [limitHoverCard.limit]).map((rule, index) => (
            <section key={`${'name' in rule ? rule.name : 'Rule'}-${index}`}>
              <strong>{'name' in rule ? rule.name : 'Applicable rule'}</strong>
              {'scope' in rule && <small>{rule.scope} · {rule.units}</small>}
              <div><span>Minimum</span><b>{rule.minimum === null ? '—' : displayHours(rule.minimum)}</b></div>
              <div><span>Maximum</span><b>{rule.maximum === null ? '—' : displayHours(rule.maximum)}</b></div>
            </section>
          ))}
        </div>,
        document.body,
      )}
    </section>
  )
}
