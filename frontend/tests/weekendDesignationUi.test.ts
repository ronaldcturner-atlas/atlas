import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const shiftsSource = readFileSync(
  new URL('../src/components/ShiftsView.tsx', import.meta.url),
  'utf8',
)

describe('Shift Builder weekend designations', () => {
  it('offers Monday alongside Friday, Saturday, and Sunday', () => {
    expect(shiftsSource).toContain(
      "type WeekendDay = 'Friday' | 'Saturday' | 'Sunday' | 'Monday'",
    )
    expect(shiftsSource).toContain(
      "const WEEKEND_DAY_OPTIONS: WeekendDay[] = ['Friday', 'Saturday', 'Sunday', 'Monday']",
    )
  })

  it('provides an optional inclusive availability window', () => {
    expect(shiftsSource).toContain('Availability Window (Optional)')
    expect(shiftsSource).toContain('Leave both dates blank for immediate, ongoing availability. Dates are inclusive.')
    expect(shiftsSource).toContain('availability_start_date: formState.availability_start_date || null')
    expect(shiftsSource).toContain('availability_end_date: formState.availability_end_date || null')
  })
})
