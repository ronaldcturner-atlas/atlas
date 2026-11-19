import { describe, expect, it } from 'vitest'
import {
  STATISTIC_LIMIT_HOVER_DELAY_MS,
  statisticLimitState,
} from '../src/components/OptimizerRunStatistics'

describe('optimizer statistics limit colors', () => {
  it('marks only values outside an applicable minimum or maximum', () => {
    const limit = { minimum: 10, maximum: 20 }

    expect(statisticLimitState(9, limit)).toBe('under-minimum')
    expect(statisticLimitState(10, limit)).toBeNull()
    expect(statisticLimitState(15, limit)).toBeNull()
    expect(statisticLimitState(20, limit)).toBeNull()
    expect(statisticLimitState(21, limit)).toBe('over-maximum')
    expect(statisticLimitState(100)).toBeNull()
  })

  it('waits for a deliberate hover before showing the rule range', () => {
    expect(STATISTIC_LIMIT_HOVER_DELAY_MS).toBe(500)
  })
})
