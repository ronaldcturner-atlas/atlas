import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const mobileSource = readFileSync(
  new URL('../src/components/MobileNavigationPreview.tsx', import.meta.url),
  'utf8',
)
const mobileStyles = readFileSync(
  new URL('../src/components/MobileNavigationPreview.css', import.meta.url),
  'utf8',
)
const appSource = readFileSync(
  new URL('../src/App.tsx', import.meta.url),
  'utf8',
)
const manifestSource = readFileSync(
  new URL('../public/manifest.webmanifest', import.meta.url),
  'utf8',
)
const mainSource = readFileSync(
  new URL('../src/main.tsx', import.meta.url),
  'utf8',
)
const serviceWorkerSource = readFileSync(
  new URL('../public/sw.js', import.meta.url),
  'utf8',
)

describe('mobile published schedule actions', () => {
  it('loads the responsive mobile application from the normal installed Atlas entry point', () => {
    expect(appSource).toContain("'(max-width: 820px), (display-mode: standalone)'")
    expect(appSource).toContain("location.pathname === '/mobile-preview' || isMobileApplication")
    expect(mobileStyles).toContain('@media(max-width:820px),(display-mode:standalone)')
    expect(JSON.parse(manifestSource).start_url).toBe('/')
  })

  it('never substitutes fictional shifts when the published schedule is unavailable', () => {
    expect(mobileSource).toContain("setScheduleDataState('error')")
    expect(mobileSource).toContain('<strong>Schedule unavailable</strong>')
    expect(mobileSource).toContain('onClick={() => void loadPublishedSchedule()}')
    expect(mobileSource).not.toContain('sampleShiftsByDay')
    expect(mobileSource).not.toContain('fallbackShifts')
    expect(mobileSource).not.toContain('Demo schedule shown')
    expect(mobileStyles).toContain('.mobile-data-unavailable')
  })

  it('blocks mobile mutations offline and refreshes authoritative data after reconnecting', () => {
    expect(mobileSource).toContain('navigator.onLine')
    expect(mobileSource).toContain("window.addEventListener('online', handleOnline)")
    expect(mobileSource).toContain("window.addEventListener('offline', handleOffline)")
    expect(mobileSource).toContain('Reconnect to Atlas before changing this shift.')
    expect(mobileSource).toContain('void loadPublishedSchedule()')
    expect(mobileSource).toContain('void loadTradeRequests()')
    expect(mobileStyles).toContain('.mobile-system-banner.offline')
  })

  it('offers controlled installed-app updates without caching API responses', () => {
    expect(mainSource).toContain("new Event('atlas:pwa-update-available')")
    expect(mainSource).toContain("register(`/sw.js?build=${encodeURIComponent(buildId || 'atlas')}`)")
    expect(mobileSource).toContain("registration.waiting.postMessage({ type: 'SKIP_WAITING' })")
    expect(serviceWorkerSource).toContain("if (event.data?.type === 'SKIP_WAITING') self.skipWaiting()")
    expect(serviceWorkerSource).toContain("const CACHE_NAME = `atlas-app-shell-${BUILD_ID}`")
    expect(serviceWorkerSource).toContain("url.pathname.startsWith('/api/')")
    const installHandler = serviceWorkerSource.slice(
      serviceWorkerSource.indexOf("self.addEventListener('install'"),
      serviceWorkerSource.indexOf("self.addEventListener('message'"),
    )
    expect(installHandler).not.toContain('self.skipWaiting()')
  })

  it('offers supported PWA installation and iOS Home Screen guidance only when needed', () => {
    expect(mobileSource).toContain("window.addEventListener('beforeinstallprompt', handleInstallPrompt)")
    expect(mobileSource).toContain("window.addEventListener('appinstalled', handleInstalled)")
    expect(mobileSource).toContain("window.matchMedia('(display-mode: standalone)').matches")
    expect(mobileSource).toContain('await installPrompt.prompt()')
    expect(mobileSource).toContain('Install Atlas')
    expect(mobileSource).toContain('Choose Add to Home Screen, then tap Add.')
    expect(mobileStyles).toContain('.mobile-install-instructions')
  })

  it('uses the authoritative pickup workflows for open and posted shifts', () => {
    expect(mobileSource).toContain('shift-instances/${selectedShift.instanceId}/pickup/')
    expect(mobileSource).toContain("`${API_BASE}/shift-trades/`")
    expect(mobileSource).toContain('target_assignment_id: selectedShift.assignmentId')
    expect(mobileSource).toContain('selectedShift.assignmentId == null && selectedShift.canPickUp === false')
    expect(mobileSource).toContain("selectedShift.tone === 'open' && selectedShift.canPickUp === false")
  })

  it('supports explicit conflict confirmation and reloads published ownership', () => {
    expect(mobileSource).toContain('data.requires_confirmation')
    expect(mobileSource).toContain('pickupRequiresForce')
    expect(mobileSource).toContain("fetch(`${API_BASE}/published-schedule/`, { credentials: 'include', cache: 'no-store' })")
    expect(mobileSource).toContain('Shift picked up and added to My schedule.')
  })

  it('creates, updates, and removes an owned shift posting through the shared endpoint', () => {
    expect(mobileSource).toContain('schedule-assignments/${selectedShift.assignmentId}/posting/')
    expect(mobileSource).toContain("savePosting(postingMode === 'pickup' ? 'PICKUP' : 'TRADE_ONLY')")
    expect(mobileSource).toContain("savePosting('CLOSE')")
    expect(mobileSource).toContain('comment: postComment')
    expect(mobileSource).toContain('shiftHasStarted(selectedShift.startDateTime)')
  })

  it('splits an owned shift through the same published-assignment endpoint as desktop', () => {
    expect(mobileSource).toContain('schedule-assignments/${selectedShift.assignmentId}/split/')
    expect(mobileSource).toContain('split_time: splitTime')
    expect(mobileSource).toContain("data.detail || 'Shift split successfully.'")
    expect(mobileSource).not.toContain('Preview complete — this would split the shift.</button>')
  })

  it('supports scheduler split and backend-directed unsplit workflows', () => {
    expect(mobileSource).toContain("onClick={() => showWorkflow('split')}")
    expect(mobileSource).toContain('schedule-assignments/${selectedShift.assignmentId}/unsplit/')
    expect(mobileSource).toContain('data.requires_physician_selection')
    expect(mobileSource).toContain('data.requires_confirmation')
    expect(mobileSource).toContain('body.physician_id = unsplitUserId')
    expect(mobileSource).toContain('body.force = true')
  })

  it('changes the scheduled user through the desktop reassignment endpoint', () => {
    expect(mobileSource).toContain("showWorkflow('reassign')")
    expect(mobileSource).toContain('schedule-assignments/${selectedShift.assignmentId}/reassign/')
    expect(mobileSource).toContain('physician_id: reassignUserId')
    expect(mobileSource).toContain('setReassignRequiresForce(true)')
    expect(mobileSource).toContain("data.detail || 'Scheduled user changed.'")
  })

  it('adjusts actual times through the desktop shift-instance endpoint', () => {
    expect(mobileSource).toContain("showWorkflow('times')")
    expect(mobileSource).toContain('shift-instances/${selectedShift.instanceId}/times/')
    expect(mobileSource).toContain("method: 'PATCH'")
    expect(mobileSource).toContain('start_time: actualStartTime, end_time: actualEndTime')
    expect(mobileSource).toContain('setTimesRequireForce(true)')
    expect(mobileSource).toContain("data.detail || 'Actual shift times updated.'")
  })

  it('swaps scheduled users through the desktop trade-options and swap endpoints', () => {
    expect(mobileSource).toContain("showWorkflow('swap')")
    expect(mobileSource).toContain('schedule-assignments/${selectedShift.assignmentId}/trade-options/?purpose=scheduler_swap')
    expect(mobileSource).toContain('schedule-assignments/${selectedShift.assignmentId}/swap/')
    expect(mobileSource).toContain('target_assignment_id: swapTargetId')
    expect(mobileSource).toContain('setSwapRequiresForce(true)')
    expect(mobileSource).toContain("data.detail || 'Scheduled users swapped.'")
  })

  it('opens an assigned shift through the desktop published-assignment endpoint', () => {
    expect(mobileSource).toContain('schedule-assignments/${selectedShift.assignmentId}/open/')
    expect(mobileSource).toContain('onClick={openScheduledShift}')
    expect(mobileSource).toContain("data.detail || 'Shift opened.'")
  })

  it('assigns an open shift through the desktop shift-instance endpoint', () => {
    expect(mobileSource).toContain("showWorkflow('assign')")
    expect(mobileSource).toContain('shift-instances/${selectedShift.instanceId}/assign/')
    expect(mobileSource).toContain('physician_id: assignUserId')
    expect(mobileSource).toContain('setAssignRequiresForce(true)')
    expect(mobileSource).toContain("data.detail || 'Open shift assigned.'")
  })

  it('manages trade requests using backend action flags and endpoints', () => {
    expect(mobileSource).toContain("fetch(personalTradeUrl(API_BASE, window.location.search), { credentials: 'include', cache: 'no-store' })")
    expect(mobileSource).toContain('shift-trades/mark-seen/')
    expect(mobileSource).toContain('shift-trades/${tradeId}/${action}/')
    expect(mobileSource).toContain('trade.can_accept')
    expect(mobileSource).toContain('trade.can_cancel')
    expect(mobileSource).toContain('trade.can_review')
    expect(mobileSource).toContain('setTradeActionConfirmation({ tradeId, action })')
    expect(mobileStyles).toContain('.mobile-trade-card')
  })

  it('signs out through the shared authentication context without clearing view preferences', () => {
    expect(mobileSource).toContain('const { user, logout } = useAuth()')
    expect(mobileSource).toContain('await logout()')
    expect(mobileSource).toContain('setApiShifts([])')
    expect(mobileSource).toContain('setTradeRequests([])')
    expect(mobileSource).not.toContain("localStorage.removeItem('atlas.mobile-preview")
  })

  it('shows only monthly personal statistics in the mobile Stats view', () => {
    expect(mobileSource).toContain('<strong>My Stats</strong>')
    expect(mobileSource).toContain('aria-label="Stats month"')
    expect(mobileSource).toContain('aria-label="Stats year"')
    expect(mobileSource).toContain('shift.physician === user?.physician_id')
    expect(mobileSource).toContain('myStatsTotalHours')
    expect(mobileSource).toContain('myStatsNightHours')
    expect(mobileSource).not.toContain('Account settings')
    expect(mobileSource).not.toContain('Group Stats')
    expect(mobileStyles).toContain('.mobile-stats-page')
  })

  it('uses the permission-filtered directory endpoint for a read-only mobile Users tab', () => {
    expect(mobileSource).toContain('`${API_BASE}/user-directory/${query}`')
    expect(mobileSource).toContain('aria-label="Directory domain"')
    expect(mobileSource).toContain('aria-label="Search users"')
    expect(mobileSource).toContain('selectedDirectoryUser.phone_number')
    expect(mobileSource).toContain('selectedDirectoryUser.email')
    expect(mobileSource).not.toContain('Change password')
    expect(mobileStyles).toContain('.mobile-users-page')
  })

  it('restores the last permitted Users directory Domain after an app restart', () => {
    expect(mobileSource).toContain("const DIRECTORY_DOMAIN_STORAGE_KEY = 'atlas.mobile-preview.directory-domain-id'")
    expect(mobileSource).toContain('window.localStorage.getItem(DIRECTORY_DOMAIN_STORAGE_KEY)')
    expect(mobileSource).toContain('window.localStorage.setItem(DIRECTORY_DOMAIN_STORAGE_KEY, String(nextDomainId))')
    expect(mobileSource).toContain('if (domainId && response.status === 403)')
    expect(mobileSource).toContain('window.localStorage.removeItem(DIRECTORY_DOMAIN_STORAGE_KEY)')
  })

  it('loads authoritative trade-only offers and submits the selected exchange', () => {
    expect(mobileSource).toContain('schedule-assignments/${candidate.id}/trade-options/')
    expect(mobileSource).toContain('option.id === selectedShift.assignmentId')
    expect(mobileSource).toContain('offered_assignment_id: tradeOfferAssignmentId')
    expect(mobileSource).toContain('target_assignment_id: selectedShift.assignmentId')
    expect(mobileSource).toContain('note: tradeOfferNote')
    expect(mobileSource).toContain('Trade request sent successfully.')
  })

  it('loads and submits authoritative trade proposals from an owned shift', () => {
    expect(mobileSource).toContain('schedule-assignments/${selectedShift.assignmentId}/trade-options/')
    expect(mobileSource).toContain('offered_assignment_id: selectedShift.assignmentId')
    expect(mobileSource).toContain('target_assignment_id: tradeTarget')
    expect(mobileSource).toContain('note: tradeNote')
    expect(mobileSource).toContain('Trade proposal sent successfully.')
    expect(mobileSource).toContain('selectedPartnerTradeOptions')
  })

  it('shows personal and scheduler shift actions together according to permissions', () => {
    expect(mobileSource).toContain("hasSelectedShiftPermission('propose_trade')")
    expect(mobileSource).toContain("hasSelectedShiftPermission('manage_any_shift_posting')")
    expect(mobileSource).toContain("hasSelectedShiftPermission('split_any_published_shift')")
    expect(mobileSource).toContain("hasSelectedShiftPermission('manage_published_assignments')")
    expect(mobileSource).toContain('<strong>Scheduler actions</strong>')
    expect(mobileSource).not.toContain('user?.can_manage_schedules && !testUserView && selectedShift')
  })

  it('keeps selected-day priority highlights scoped to the month calendar', () => {
    expect(mobileSource).toContain('prioritizeCalendarShifts')
    expect(mobileStyles).toContain('.mobile-month-preview .mobile-day-schedule>button.calendar-own-highlight')
    expect(mobileStyles).toContain('.mobile-month-preview .mobile-day-schedule>button.calendar-available-highlight')
  })

  it('keeps past week dates visibly distinct while preserving today and selection states', () => {
    expect(mobileSource).toContain("isPast ? 'past ' : ''")
    expect(mobileSource).toContain("key === dateKey(today) ? 'today ' : ''")
    expect(mobileStyles).toContain('.mobile-week-navigator button.past:not(.active):not(.today){background:#f1f5f9;color:#64748b}')
    expect(mobileStyles).toContain('.mobile-week-navigator button.active{background:#cbd5e1;color:#172033}')
  })

  it('uses configured facility colors on the strong left edge and subtle other three sides, and groups Physician shifts before APP shifts', () => {
    expect(mobileSource).toContain("fetch(`${API_BASE}/facilities/?active=true`")
    expect(mobileSource).toContain('facilityColor: facilityColorById.get(shift.facility)')
    expect(mobileSource).toContain("style={{ '--facility-color': shift.facilityColor } as React.CSSProperties}")
    expect(mobileSource).toContain('<i style={{ backgroundColor: shift.facilityColor }} />')
    expect(mobileStyles).toContain('.mobile-day-schedule>button::after')
    expect(mobileStyles).toContain('border-top:1px solid color-mix')
    expect(mobileStyles).toContain('border-right:1px solid color-mix')
    expect(mobileStyles).toContain('border-bottom:1px solid color-mix')
    expect(mobileSource).toContain("shift.domain.trim().toLowerCase() === 'physician' ? 0")
    expect(mobileSource).toContain("shift.domain.trim().toLowerCase() === 'app' ? 1 : 2")
  })
})
