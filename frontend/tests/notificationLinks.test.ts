import { describe, expect, it } from 'vitest'
import { notificationDate, personalTradeUrl } from '../src/utils/notificationLinks'

describe('notification destinations', () => {
  it('uses the supplied calendar date without interpreting it as UTC midnight', () => {
    const date = notificationDate('?date=2026-12-08')
    expect(date?.getFullYear()).toBe(2026)
    expect(date?.getMonth()).toBe(11)
    expect(date?.getDate()).toBe(8)
    expect(notificationDate('?date=oops')).toBeNull()
    expect(notificationDate('?date=2026-02-31')).toBeNull()
  })
  it('limits request links to a numeric request ID', () => {
    expect(personalTradeUrl('/api', '?trade_id=23')).toBe('/api/shift-trades/?trade_id=23')
    expect(personalTradeUrl('/api', '?trade_id=23&other=secret')).toBe('/api/shift-trades/?trade_id=23')
    expect(personalTradeUrl('/api', '?trade_id=bad')).toBe('/api/shift-trades/')
  })
})
