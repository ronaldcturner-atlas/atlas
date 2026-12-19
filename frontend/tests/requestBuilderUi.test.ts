import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'
import { blockedBulkRequestError, removeBulkRequestDate } from '../src/components/RequestBuilderView'

const requestBuilderSource = readFileSync(
  new URL('../src/components/RequestBuilderView.tsx', import.meta.url),
  'utf8',
)

const requestBuilderStyles = readFileSync(
  new URL('../src/index.css', import.meta.url),
  'utf8',
)

describe('Schedule Block request overview', () => {
  it('lets a scheduler remove a date that became blocked after selection or switching from Admin to User', () => {
    const selected = ['2027-07-03', '2027-07-04', '2027-07-05']
    const blocked = new Set(['2027-07-04'])
    expect(blockedBulkRequestError(selected, 'ADMIN', blocked)).toBeNull()
    expect(blockedBulkRequestError(selected, 'USER', blocked)).toContain('2027-07-04')
    const remaining = removeBulkRequestDate(selected, '2027-07-04')
    expect(remaining).toEqual(['2027-07-03', '2027-07-05'])
    expect(blockedBulkRequestError(remaining, 'USER', blocked)).toBeNull()
    expect(removeBulkRequestDate(remaining, '2027-07-04')).toEqual(remaining)
    expect(removeBulkRequestDate(['2027-07-04'], '2027-07-04')).toEqual([])
  })

  it('shows separate User and Admin priority and weekend totals', () => {
    expect(requestBuilderSource).toContain('Schedule Block Request Totals')
    expect(requestBuilderSource).toContain("(['USER', 'ADMIN'] as RequestScope[])")
    expect(requestBuilderSource).toContain("['FIXED', 'HIGH', 'MEDIUM', 'LOW', 'WEEKEND']")
  })

  it('orders User requests before Admin requests within each calendar day', () => {
    expect(requestBuilderSource).toContain("left.request_scope === 'USER' ? 0 : 1")
    expect(requestBuilderSource).toContain("right.request_scope === 'USER' ? 0 : 1")
  })

  it('only offers Fixed priority for permitted Admin requests', () => {
    expect(requestBuilderSource).toContain("option.value !== 'FIXED' || (selectedScope === 'ADMIN' && canManageFixedRequests)")
    expect(requestBuilderSource).toContain("option.value !== 'FIXED' || (bulkScope === 'ADMIN' && canManageFixedRequests)")
    expect(requestBuilderSource).toContain('Fixed (permission required)')
  })

  it('keeps Admin request scope independent from the selected priority', () => {
    expect(requestBuilderSource).toContain("setSelectedScope('ADMIN')")
    expect(requestBuilderSource).toContain("setWeight(canManageFixedRequests ? 'FIXED' : 'MEDIUM')")
    expect(requestBuilderSource).toContain('<select value={weight} onChange={(event) => setWeight(event.target.value as Weight)}')
    expect(requestBuilderSource).toContain('<select value={bulkWeight} onChange={(event) => setBulkWeight(event.target.value as Weight)}')
    expect(requestBuilderSource).toContain('request_scope: selectedScope')
    expect(requestBuilderSource).toContain('request_scope: bulkScope')
  })

  it('visually distinguishes request modes and keeps destructive bulk actions readable', () => {
    expect(requestBuilderSource).toContain('request-mode-user')
    expect(requestBuilderSource).toContain('request-mode-admin')
    expect(requestBuilderSource).toContain('request-mode-nights')
    expect(requestBuilderSource).toContain('Entering an {selectedScope')
    expect(requestBuilderStyles).toContain('.schedule-light-theme .request-scope-toggle button.request-mode-user.active')
    expect(requestBuilderStyles).toContain('.schedule-light-theme .request-scope-toggle button.request-mode-admin.active')
    expect(requestBuilderStyles).toContain('.schedule-light-theme .request-scope-toggle button.request-mode-nights.active')
    expect(requestBuilderStyles).toContain('.schedule-light-theme .request-clear-actions button')
    expect(requestBuilderStyles).toContain('.schedule-light-theme .request-selected-date-summary span')
  })

  it('does not expose Admin requests while using the User request view', () => {
    expect(requestBuilderSource).toContain("data.requests.filter((item) => item.request_scope === 'USER')")
    expect(requestBuilderSource).toContain("data.visible_requests.filter((item) => item.request_scope === 'USER')")
  })

  it('lets the individual request workflow select and save multiple dates', () => {
    expect(requestBuilderSource).toContain('individualSelectedDates.includes(dateKey)')
    expect(requestBuilderSource).toContain("dates: targetDates")
    expect(requestBuilderSource).toContain("'bulk/' : 'upsert/'")
    expect(requestBuilderSource).toContain('Select additional calendar dates before saving.')
    expect(requestBuilderSource).toContain('Save ${individualSelectedDates.length} Requests')
  })

  it('keeps the post-save automatic date advance for a multi-date save', () => {
    expect(requestBuilderSource).toContain('const nextDate = nextIndividualRequestDate(savedDate, block.end_date)')
    expect(requestBuilderSource).toContain('setIndividualSelectedDates([nextDate])')
  })

  it('projects request and weekend allowances while dates are selected', () => {
    expect(requestBuilderSource).toContain('const projectedRequestCounters = useMemo')
    expect(requestBuilderSource).toContain("`${counter.used}/${counter.limit ?? '—'}${showingProjection ? ' projected' : ''}`")
    expect(requestBuilderSource).toContain('projected.WEEKEND.used += 1')
    expect(requestBuilderSource).toContain('request-counter-card-over')
    expect(requestBuilderSource).toContain('Remove ${counter.used - (counter.limit ?? 0)} selected date')
  })

  it('marks scheduler-blocked dates and keeps Admin requests available', () => {
    expect(requestBuilderSource).toContain('Block / Unblock User Request Dates')
    expect(requestBuilderSource).toContain('User requests blocked')
    expect(requestBuilderSource).toContain('Admin requests remain available')
    expect(requestBuilderSource).toContain("selectedScope === 'USER'")
    expect(requestBuilderSource).toContain('requests/blocked-dates/')
    expect(requestBuilderStyles).toContain('.request-day-user-blocked')
    expect(requestBuilderStyles).toContain('.request-date-blocked-label')
  })

  it('lets a scheduler review and save removal of blocked dates, including the last one', () => {
    expect(requestBuilderSource).toContain('current.filter((value) => value !== dateKey)')
    expect(requestBuilderSource).toContain('Will unblock')
    expect(requestBuilderSource).toContain('body: JSON.stringify({ dates: blockedDateDraft })')
    expect(requestBuilderSource).toContain('disabled={isBlockedDateSaving || !hasBlockedDateChanges}')
  })
})
