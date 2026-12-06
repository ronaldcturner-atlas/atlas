import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { startOptimizerStatusPolling, StatusHttpError } from '../src/utils/optimizerStatusPolling'

describe('Build status refresh', () => {
  beforeEach(() => vi.useFakeTimers())
  afterEach(() => vi.useRealTimers())

  it('recovers from the two missed refreshes in Run 9 without showing a warning', async () => {
    const refresh = vi.fn()
      .mockRejectedValueOnce(new StatusHttpError(500, 'Unable to refresh optimizer status.'))
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValue(undefined)
    const showError = vi.fn()
    const stop = startOptimizerStatusPolling(refresh, showError)
    await vi.advanceTimersByTimeAsync(6000)
    expect(refresh).toHaveBeenCalledTimes(3)
    expect(showError.mock.calls).toEqual([[null]])
    stop()
  })

  it('shows a persistent outage, then clears its warning on a successful refresh', async () => {
    const refresh = vi.fn().mockRejectedValue(new StatusHttpError(503, 'Status unavailable'))
    const showError = vi.fn()
    const stop = startOptimizerStatusPolling(refresh, showError)
    await vi.advanceTimersByTimeAsync(6000)
    expect(showError.mock.calls).toEqual([['Status unavailable']])
    refresh.mockResolvedValueOnce(undefined)
    await vi.advanceTimersByTimeAsync(6000)
    expect(showError.mock.calls).toEqual([['Status unavailable'], [null]])
    stop()
  })

  it('reports denied access on the first refresh and stops on cleanup', async () => {
    const refresh = vi.fn().mockRejectedValue(new StatusHttpError(403, 'Access denied'))
    const showError = vi.fn()
    const stop = startOptimizerStatusPolling(refresh, showError)
    await vi.advanceTimersByTimeAsync(0)
    expect(showError.mock.calls).toEqual([['Access denied']])
    stop()
    await vi.advanceTimersByTimeAsync(6000)
    expect(refresh).toHaveBeenCalledTimes(1)
  })
})
