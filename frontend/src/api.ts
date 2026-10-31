const configuredApiBase = import.meta.env.VITE_API_BASE_URL?.trim()

export const API_BASE = (configuredApiBase || '/api').replace(/\/$/, '')

const SAFE_METHODS = new Set(['GET', 'HEAD', 'OPTIONS', 'TRACE'])
let currentCsrfToken = ''

function csrfToken(): string {
  if (currentCsrfToken) return currentCsrfToken
  const token = document.cookie
    .split(';')
    .map(value => value.trim())
    .find(value => value.startsWith('csrftoken='))
  return token ? decodeURIComponent(token.slice('csrftoken='.length)) : ''
}
export function setCsrfToken(token: string): void {
  currentCsrfToken = token
}

function isAtlasApiRequest(input: RequestInfo | URL): boolean {
  const requestUrl = new URL(
    input instanceof Request ? input.url : String(input),
    window.location.origin,
  )
  const apiUrl = new URL(`${API_BASE}/`, window.location.origin)
  return requestUrl.origin === apiUrl.origin && requestUrl.pathname.startsWith(apiUrl.pathname)
}

export function installApiRequestSecurity(): void {
  const originalFetch = window.fetch.bind(window)
  window.fetch = async (input: RequestInfo | URL, init: RequestInit = {}) => {
    if (!isAtlasApiRequest(input)) {
      return originalFetch(input, init)
    }

    const requestMethod = input instanceof Request ? input.method : 'GET'
    const method = (init.method || requestMethod).toUpperCase()
    const headers = new Headers(input instanceof Request ? input.headers : undefined)
    new Headers(init.headers).forEach((value, key) => headers.set(key, value))
    if (!SAFE_METHODS.has(method)) {
      const token = csrfToken()
      if (token) headers.set('X-CSRFToken', token)
    }

    const secured = { ...init, credentials: init.credentials || 'include', headers }
    const response = await originalFetch(input, secured)
    if (response.status !== 428 || typeof init.body !== 'string') return response
    const choice = await response.clone().json().catch(() => ({}))
    if (!choice.requires_notification_choice) return response
    const decision = await chooseNotification(choice.can_mark_urgent === true)
    if (decision === null) return response
    return originalFetch(input, { ...secured, body: JSON.stringify({ ...JSON.parse(init.body), ...decision }) })
  }
}


function chooseNotification(canMarkUrgent: boolean): Promise<{ notify: boolean; urgent: boolean } | null> {
  return new Promise(resolve => {
    const dialog = document.createElement('dialog')
    dialog.style.cssText = 'max-width:480px;border:1px solid #b7c9da;border-radius:12px;padding:24px;color:#172b43'
    const heading = document.createElement('h2'); heading.textContent = 'Notify affected users?'
    const explanation = document.createElement('p'); explanation.textContent = 'Choose whether to send an email about this published shift change. Delivery safety controls still apply.'
    dialog.append(heading, explanation)
    const complete = (choice: { notify: boolean; urgent: boolean } | null) => { dialog.close(); dialog.remove(); resolve(choice) }
    for (const [label, value] of [['Send email', { notify: true, urgent: false }], ['Do not send email', { notify: false, urgent: false }], ...(canMarkUrgent ? [['Send URGENT email', { notify: true, urgent: true }]] : []), ['Cancel change', null]] as [string, { notify: boolean; urgent: boolean } | null][]) {
      const button = document.createElement('button'); button.type = 'button'; button.textContent = label
      button.style.cssText = 'padding:10px;margin:6px;border-radius:6px;cursor:pointer'
      button.addEventListener('click', () => complete(value)); dialog.append(button)
    }
    dialog.addEventListener('cancel', event => { event.preventDefault(); complete(null) })
    document.body.append(dialog); dialog.showModal()
  })
}
