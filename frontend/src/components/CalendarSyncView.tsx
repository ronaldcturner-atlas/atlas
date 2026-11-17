import React from 'react'
import { API_BASE } from '../api'

type Connection = {
  id: number
  provider: 'GOOGLE' | 'OUTLOOK' | 'ICLOUD'
  provider_label: string
  status: 'ACTIVE' | 'ERROR'
  account_label: string
  calendar_name: string
  last_synced_at: string | null
  last_error: string
}

type Settings = {
  calendar_name: string
  direction: 'ONE_WAY'
  connections: Connection[]
  providers: Record<'GOOGLE' | 'OUTLOOK' | 'ICLOUD', { configured: boolean }>
  private_ics_url: string
}

async function request(path: string, method = 'GET', body?: Record<string, unknown>) {
  const response = await fetch(`${API_BASE}/calendar-sync/${path}`, {
    method,
    credentials: 'include',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
  const data = response.status === 204 ? null : await response.json().catch(() => ({}))
  if (!response.ok) throw new Error(data?.detail || 'Calendar request failed.')
  return data
}

export default function CalendarSyncView() {
  const [settings, setSettings] = React.useState<Settings | null>(null)
  const [appleId, setAppleId] = React.useState('')
  const [appPassword, setAppPassword] = React.useState('')
  const [busy, setBusy] = React.useState(false)
  const [message, setMessage] = React.useState('')
  const [error, setError] = React.useState('')

  const load = React.useCallback(async () => {
    try { setSettings(await request('')); setError('') } catch (reason) { setError(reason instanceof Error ? reason.message : 'Unable to load calendar settings.') }
  }, [])
  React.useEffect(() => { void load() }, [load])
  React.useEffect(() => {
    const query = new URLSearchParams(window.location.search)
    if (query.get('connected')) setMessage('Calendar connected. Your Atlas Shifts calendar will sync shortly.')
    if (query.get('error')) setError(query.get('error') || 'Calendar authorization failed.')
  }, [])

  const act = async (work: () => Promise<unknown>, success: string) => {
    setBusy(true); setError(''); setMessage('')
    try { await work(); setMessage(success); await load() } catch (reason) { setError(reason instanceof Error ? reason.message : 'Calendar request failed.') } finally { setBusy(false) }
  }
  const connectOAuth = (provider: 'google' | 'outlook') => act(async () => {
    const result = await request(`oauth/${provider}/start/`, 'POST')
    window.location.assign(result.authorization_url)
  }, 'Opening calendar authorization…')

  if (!settings) return <section className="calendar-sync-page"><p role="status">{error || 'Loading calendar sync…'}</p></section>
  return <section className="calendar-sync-page">
    <p>Atlas copies your current live assignments one way into a separate <strong>Atlas Shifts</strong> calendar. Calendar edits do not change Atlas.</p>
    {error && <p className="calendar-sync-error" role="alert">{error}</p>}
    {message && <p className="calendar-sync-success" role="status">{message}</p>}
    <div className="calendar-sync-grid">
      {(['GOOGLE', 'OUTLOOK'] as const).map(provider => {
        const connection = settings.connections.find(item => item.provider === provider)
        return <article className="calendar-sync-card" key={provider}>
          <h2>{provider === 'GOOGLE' ? 'Google Calendar' : 'Outlook'}</h2>
          {connection ? <ConnectionStatus connection={connection} busy={busy} onDisconnect={() => act(() => request(`connections/${connection.id}/`, 'DELETE'), `${connection.provider_label} disconnected.`)} /> : <button type="button" disabled={busy || !settings.providers[provider].configured} onClick={() => void connectOAuth(provider.toLowerCase() as 'google' | 'outlook')}>Connect {provider === 'GOOGLE' ? 'Google Calendar' : 'Outlook'}</button>}
          {!connection && !settings.providers[provider].configured && <p>Provider credentials are not configured for this Atlas installation.</p>}
        </article>
      })}
      <article className="calendar-sync-card">
        <h2>iCloud</h2>
        {settings.connections.find(item => item.provider === 'ICLOUD') ? (() => { const connection = settings.connections.find(item => item.provider === 'ICLOUD')!; return <ConnectionStatus connection={connection} busy={busy} onDisconnect={() => act(() => request(`connections/${connection.id}/`, 'DELETE'), 'iCloud disconnected.')} /> })() : <>
          <p>Use an Apple app-specific password. Atlas never stores your primary Apple Account password.</p>
          <label>Apple Account email<input type="email" autoComplete="username" value={appleId} onChange={event => setAppleId(event.target.value)} /></label>
          <label>App-specific password<input type="password" autoComplete="new-password" value={appPassword} onChange={event => setAppPassword(event.target.value)} /></label>
          <button type="button" disabled={busy || !appleId.trim() || !appPassword.trim()} onClick={() => void act(() => request('icloud/connect/', 'POST', { apple_id: appleId, app_password: appPassword }), 'iCloud connected. Your Atlas Shifts calendar will sync shortly.')}>Connect iCloud</button>
        </>}
      </article>
    </div>
    <section className="calendar-sync-card calendar-feed-card">
      <h2>Private calendar subscription</h2>
      <p>Your private read-only .ics subscription remains available. Anyone with this URL can see your shifts.</p>
      <div className="calendar-feed-row"><input aria-label="Private calendar subscription URL" readOnly value={settings.private_ics_url} /><button type="button" onClick={() => void navigator.clipboard.writeText(settings.private_ics_url).then(() => setMessage('Private calendar URL copied.'))}>Copy URL</button></div>
      <button type="button" className="secondary" disabled={busy} onClick={() => { if (window.confirm('Rotate the private calendar URL? The previous subscription URL will stop working.')) void act(async () => { const result = await request('feed/rotate/', 'POST'); setSettings(current => current ? { ...current, private_ics_url: result.private_ics_url } : current) }, 'Private calendar URL rotated.') }}>Rotate private URL</button>
    </section>
    {settings.connections.length > 0 && <button type="button" disabled={busy} onClick={() => void act(() => request('sync/', 'POST'), 'Calendar sync queued.')}>{busy ? 'Working…' : 'Sync now'}</button>}
  </section>
}

function ConnectionStatus({ connection, busy, onDisconnect }: { connection: Connection, busy: boolean, onDisconnect: () => void }) {
  return <div>
    <p><strong>{connection.status === 'ACTIVE' ? 'Connected' : 'Needs attention'}</strong>{connection.account_label ? ` · ${connection.account_label}` : ''}</p>
    <p>Calendar: {connection.calendar_name}</p>
    {connection.last_synced_at && <p>Last synced {new Date(connection.last_synced_at).toLocaleString()}</p>}
    {connection.last_error && <p className="calendar-sync-error" role="alert">{connection.last_error}</p>}
    <button type="button" className="secondary" disabled={busy} onClick={() => { if (window.confirm(`Disconnect ${connection.provider_label}? Atlas will stop updating its Atlas Shifts calendar.`)) onDisconnect() }}>Disconnect</button>
  </div>
}
