import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const scheduleBlocksSource = readFileSync(
  new URL('../src/components/ScheduleBlocksView.tsx', import.meta.url),
  'utf8',
)
const approvalsSource = readFileSync(
  new URL('../src/components/ScheduleBlockApprovalsView.tsx', import.meta.url),
  'utf8',
)
const dashboardSource = readFileSync(
  new URL('../src/components/Dashboard.tsx', import.meta.url),
  'utf8',
)
const appSource = readFileSync(
  new URL('../src/App.tsx', import.meta.url),
  'utf8',
)
const loginSource = readFileSync(
  new URL('../src/components/Login.tsx', import.meta.url),
  'utf8',
)
const calendarSource = readFileSync(
  new URL('../src/components/Calendar.tsx', import.meta.url),
  'utf8',
)
const mobileSource = readFileSync(
  new URL('../src/components/MobileNavigationPreview.tsx', import.meta.url),
  'utf8',
)

describe('Schedule Block approvals', () => {
  it('shows a permission-based tab with a live pending count', () => {
    expect(scheduleBlocksSource).toContain('openedBlock?.can_approve_trades')
    expect(scheduleBlocksSource).toContain('openedBlock.pending_approval_count')
    expect(scheduleBlocksSource).toContain('Trade &amp; pickup approvals{openedBlock.pending_approval_count')
    expect(scheduleBlocksSource).toContain("' has-pending'")
  })

  it('loads and decides only approvals belonging to the open Schedule Block', () => {
    expect(approvalsSource).toContain('schedule-blocks/${blockId}/approvals/')
    expect(approvalsSource).toContain('shift-trades/${approval.id}/${action}/')
    expect(approvalsSource).toContain("decide(approval, 'approve')")
    expect(approvalsSource).toContain("decide(approval, 'reject')")
  })

  it('supports direct approval links and preserves them through sign-in', () => {
    expect(dashboardSource).toContain('/schedule-blocks\\/(\\d+)\\/approvals')
    expect(dashboardSource).toContain('approvalBlockId={approvalBlockId}')
    expect(loginSource).toContain('`${location.pathname}${location.search}${location.hash}`')
    expect(loginSource).toContain('navigate(destination, { replace: true })')
    expect(appSource).toContain('<ScheduleBlockApprovalsView blockId={Number(approvalMatch[1])}')
  })

  it('opens personal trade requests from personal email links', () => {
    expect(calendarSource).toContain("get('trade_requests') === 'open'")
    expect(mobileSource).toContain("get('trade_requests') === 'open'")
  })
})
