import React from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { RequestFeasibilityNotice } from '../src/components/ScheduleBuildWorkspace'

describe('request feasibility notice', () => {
  it('shows both dates of an overnight conflict, the physician, and the affected request', () => {
    const html = renderToStaticMarkup(<RequestFeasibilityNotice review={{
      complete: true,
      conflicts: [{
        dates: ['2026-07-06', '2026-07-07'],
        reason: 'The listed shifts rule out every eligible placement for this request.',
        requests: [{ id: 31, date: '2026-07-07', physician: 'Casey', type: 'Shift On', weight: 'High', shifts: ['North 7am–4pm'] }],
        related_shifts: [{ date: '2026-07-06', shift: 'North 7pm–8am', detail: 'Overlaps Casey’s requested shift' }],
      }],
    }} />)
    expect(html).toContain('role="alert"')
    expect(html).toContain('Jul 6, 2026 · Jul 7, 2026')
    expect(html).toContain('High Shift On')
    expect(html).toContain('#31')
    expect(html).toContain('Overlaps Casey’s requested shift')
  })

  it('distinguishes a completed check from one that ran out of time', () => {
    const render = (complete: boolean) =>
      renderToStaticMarkup(<RequestFeasibilityNotice review={{ complete, conflicts: [] }} />)
    expect(render(true)).toBe('')
    expect(render(false)).toContain('could not finish')
  })
})
