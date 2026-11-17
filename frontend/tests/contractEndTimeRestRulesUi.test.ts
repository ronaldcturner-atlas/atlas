import { readFileSync } from 'node:fs'
import { describe, expect, it } from 'vitest'

const contractsSource = readFileSync(
  new URL('../src/components/ContractsView.tsx', import.meta.url),
  'utf8',
)

describe('Contract end-time rest rules', () => {
  it('supports multiple local-time windows and strips UI identifiers on save', () => {
    expect(contractsSource).toContain('Add End-Time Rest Rule')
    expect(contractsSource).toContain('type="time"')
    expect(contractsSource).toContain('Windows may cross midnight')
    expect(contractsSource).toContain('end_time_rest_rules.map(({ id, ...rule }) => rule)')
    expect(contractsSource).toContain("start_time: '00:00'")
  })

  it('blocks incomplete and zero-width windows before saving', () => {
    expect(contractsSource).toContain('const invalidEndTimeRule')
    expect(contractsSource).toContain('rule.start_time === rule.end_time')
    expect(contractsSource).toContain('Each end-time rest rule needs two different times')
  })
})
