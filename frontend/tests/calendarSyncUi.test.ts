import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const syncSource = readFileSync(
  new URL('../src/components/CalendarSyncView.tsx', import.meta.url),
  'utf8',
)
const dashboardSource = readFileSync(
  new URL('../src/components/Dashboard.tsx', import.meta.url),
  'utf8',
)

describe('Personal calendar sync UI', () => {
  it('offers each direct provider and explains one-way Atlas Shifts behavior', () => {
    expect(syncSource).toContain('Google Calendar')
    expect(syncSource).toContain('Outlook')
    expect(syncSource).toContain('Connect iCloud')
    expect(syncSource).toContain('Atlas Shifts')
    expect(syncSource).toContain('one way')
  })

  it('retains the private ICS subscription and exposes status errors', () => {
    expect(syncSource).toContain('Private calendar subscription')
    expect(syncSource).toContain('private_ics_url')
    expect(syncSource).toContain('connection.last_error')
    expect(dashboardSource).toContain("'calendar-sync': '/calendar-sync'")
  })
})
