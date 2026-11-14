import React, { useEffect, useMemo, useState } from 'react'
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

function apiError(data: unknown, fallback: string) {
  if (data && typeof data === 'object' && 'detail' in data && typeof data.detail === 'string') return data.detail
  return fallback
}

function displayHours(value: number) {
  return Number.isInteger(value) ? value.toLocaleString() : value.toFixed(1)
}

export default function OptimizerRunStatistics({ activeRunId }: Props) {
  const [activeTab, setActiveTab] = useState<'summary' | 'shifts'>('summary')
  const [data, setData] = useState<StatisticsResponse | null>(null)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)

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
                <td>{displayHours(user.total_hours)}</td>
                {data.month_columns.map((month) => <td key={month.key}>{displayHours(user.monthly_hours[month.key] ?? 0)}</td>)}
                <td>{user.total_shifts}</td>
                <td>{user.weekend_shifts}</td>
                <td>{user.night_shifts}</td>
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
                  ...facility.columns.map((shift) => <td key={shift.id}>{user.shift_counts[String(shift.id)] ?? 0}</td>),
                  <td key={`facility-${facility.id}-total`} className="optimizer-statistics-total-cell">
                    {facility.columns.reduce((total, shift) => total + (user.shift_counts[String(shift.id)] ?? 0), 0)}
                  </td>,
                ])}
              </tr>)}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
