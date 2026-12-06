export class StatusHttpError extends Error {
  constructor(readonly status: number, message: string) {
    super(message)
  }
}

export function startOptimizerStatusPolling(
  refresh: (signal: AbortSignal) => Promise<void>,
  showError: (message: string | null) => void,
) {
  const controller = new AbortController()
  let timer: ReturnType<typeof setTimeout> | undefined
  let consecutiveFailures = 0

  const poll = async () => {
    try {
      await refresh(controller.signal)
      if (controller.signal.aborted) return
      consecutiveFailures = 0
      showError(null)
    } catch (error) {
      if (controller.signal.aborted) return
      consecutiveFailures += 1
      const temporary = error instanceof TypeError || (
        error instanceof StatusHttpError
        && (error.status >= 500 || error.status === 408 || error.status === 429)
      )
      if (!temporary || consecutiveFailures >= 3) {
        showError(error instanceof Error ? error.message : 'Unable to refresh optimizer status.')
      }
    }
    if (!controller.signal.aborted) timer = setTimeout(poll, 3000)
  }

  void poll()
  return () => {
    controller.abort()
    clearTimeout(timer)
  }
}
