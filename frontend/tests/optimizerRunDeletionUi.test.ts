import { describe, expect, it } from 'vitest'
import { optimizerRunIdsForDeleteVersion } from '../src/components/ScheduleBuildWorkspace'

describe('optimizer run bulk deletion', () => {
  it('keeps selected run records only for the schedule version where they were selected', () => {
    expect(optimizerRunIdsForDeleteVersion([1977, 1972], 147, 147)).toEqual([1977, 1972])
    expect(optimizerRunIdsForDeleteVersion([1977, 1972], 147, 151)).toEqual([])
  })
})
