import { describe, expect, it } from 'vitest'
import { adjustSelectedContractSettings } from '../src/components/SharedRulesView'

const setting = (contractId: number, minimum: string, maximum: string) => ({
  contract_id: contractId,
  enabled: true,
  min_value: minimum,
  max_value: maximum,
  min_penalty_weight: '10000',
  max_penalty_weight: '10000',
  max_same_shifts_in_row: '',
  max_same_shifts_in_row_penalty_weight: '',
  spread_violations: true,
})

describe('Custom Shared Rule bulk adjustments', () => {
  it('changes eligible maximums on the first click and skips only invalid ranges', () => {
    const result = adjustSelectedContractSettings(
      [setting(1, '1', '2'), setting(2, '3', '3'), setting(3, '1', '2')],
      [1, 2, 3],
      'max_value',
      -1,
    )

    expect(result.settings.map((row) => row.max_value)).toEqual(['1', '3', '1'])
    expect(result.changedCount).toBe(2)
    expect(result.skippedCount).toBe(1)
  })

  it('still applies penalty adjustments to every selected contract', () => {
    const result = adjustSelectedContractSettings(
      [setting(1, '1', '2'), setting(2, '3', '3')],
      [1, 2],
      'max_penalty_weight',
      -1000,
    )

    expect(result.settings.map((row) => row.max_penalty_weight)).toEqual(['9000', '9000'])
    expect(result.changedCount).toBe(2)
    expect(result.skippedCount).toBe(0)
  })
})
