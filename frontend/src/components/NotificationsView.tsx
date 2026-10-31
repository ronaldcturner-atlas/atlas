import React from 'react'
import { API_BASE } from '../api'
import './NotificationsView.css'

type Config = { can_manage_global: boolean; can_manage: boolean; live_runtime: boolean; effective_status: string;
  mode: string; product_name: string; sender_name: string; sender_email: string; application_url: string;
  beta_label: boolean; logo_url: string; support_url: string; footer_text: string; domains: { id: number; name: string }[]; required_categories: string[]; all_users_approved: boolean }
type Message = { id: string; kind: string; email: string; status: string; reason: string; created_at: string;
  reviewed_at: string | null; attempt_count: number; notify: boolean; urgent: boolean;
  attempts: { number: number; outcome: string; reason: string }[] }
type Approval = { user_id: number; email: string; active: boolean }
type DomainConfig = { timezone: string; approver_ids: number[]; candidates: { id: number; name: string }[] }

async function api<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const response = await fetch(`${API_BASE}/notifications/${path}`, { method, credentials: 'include',
    headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body) })
  const data = await response.json()
  if (!response.ok) throw new Error(data.detail || 'Unable to save notification settings. Check the entered values.')
  return data
}

export default function NotificationsView() {
  const [config, setConfig] = React.useState<Config | null>(null)
  const [messages, setMessages] = React.useState<Message[]>([])
  const [failed, setFailed] = React.useState<Message[]>([])
  const [audits, setAudits] = React.useState<{ id: number; action: string; details: unknown; created_at: string }[]>([])
  const [approvals, setApprovals] = React.useState<Approval[]>([])
  const [domainId, setDomainId] = React.useState('')
  const [domain, setDomain] = React.useState<DomainConfig | null>(null)
  const [userId, setUserId] = React.useState('')
  const [email, setEmail] = React.useState('')
  const [preview, setPreview] = React.useState<{ from: string; to: string[]; subject: string; text: string } | null>(null)
  const [testUserId, setTestUserId] = React.useState('')
  const [error, setError] = React.useState('')
  const [feedback, setFeedback] = React.useState('')
  const [busy, setBusy] = React.useState(false)
  const refresh = async () => {
    const next = await api<Config>('settings/')
    setConfig(next)
    if (next.can_manage) {
      setMessages(await api<Message[]>('history/'))
      setFailed(await api<Message[]>('history/?failed=true'))
      setAudits(await api('audit/'))
    }
    if (next.can_manage_global) setApprovals(await api<Approval[]>('allowlist/'))
  }
  React.useEffect(() => { refresh().catch(e => setError(e.message)) }, [])
  React.useEffect(() => {
    setDomain(null)
    if (!domainId) return
    let current = true
    api<DomainConfig>(`domains/${domainId}/`).then(data => { if (current) setDomain(data) }).catch(e => setError(e.message))
    return () => { current = false }
  }, [domainId])
  const act = async (work: () => Promise<unknown>, message: string) => {
    setBusy(true); setError(''); setFeedback('')
    try { await work(); await refresh(); setFeedback(message) } catch (e) { setError(e instanceof Error ? e.message : 'Unable to complete action.') }
    finally { setBusy(false) }
  }
  if (!config) return <div role="status">{error || 'Loading notifications…'}</div>
  const outstanding = failed
  return <section className="notifications-page">
    {error && <p role="alert" className="notification-error">{error}</p>}
    {feedback && <p role="status">{feedback}</p>}
    <div className="notification-banner"><strong>{config.effective_status}</strong><p>{config.live_runtime ? 'Delivery requires both safety controls and approved recipients.' : 'Previews and simulations only. This installation cannot contact the email provider.'}</p></div>
    <section className="notification-card"><h2>Your notification rules</h2><p>Required messages cannot be disabled. Scheduler edits send email only when the scheduler chooses to notify you.</p><ul>{config.required_categories.map(c => <li key={c}>{c} <span className="notification-tag">Required</span></li>)}</ul></section>
    {config.can_manage && <>
      <section className="notification-card"><h2>Delivery controls</h2>
        {!config.can_manage_global && <p>Global controls and the beta list require the explicitly designated notification owner.</p>}
        <button type="button" className="notification-stop" disabled={busy || !config.can_manage_global} onClick={() => act(() => api('settings/', 'PATCH', { mode: 'OFF' }), 'All pending delivery disabled.')}>Disable all email notifications</button>
        <label>Delivery mode<select disabled={!config.can_manage_global || busy} value={config.mode} onChange={e => {
          const mode = e.target.value
          if (mode === 'OFF' || window.confirm(`Change delivery mode to ${mode === 'BETA' ? 'Beta testers only' : 'All eligible users'}? Previously suppressed messages will not be released.`))
            act(() => api('settings/', 'PATCH', { mode }), 'Delivery mode saved. Environment restrictions still apply.')
        }}><option value="OFF">Off</option><option value="BETA">Beta testers only</option><option value="ALL" disabled={!config.all_users_approved}>All eligible users — explicit approval required</option></select></label>
      </section>
      {config.can_manage_global && <>
        <section className="notification-card"><h2>Branding and sender</h2><p>Changing a sender domain requires separate provider verification.</p>
          {(['product_name', 'sender_name', 'sender_email', 'application_url', 'logo_url', 'support_url', 'footer_text'] as const).map(key => <label key={key}>{({ product_name: 'Product name', sender_name: 'Sender display name', sender_email: 'Sender address', application_url: 'Application URL', logo_url: 'Logo URL (optional)', support_url: 'Support URL (optional)', footer_text: 'Footer text (optional)' })[key]}<input value={config[key]} onChange={e => setConfig({ ...config, [key]: e.target.value })} /></label>)}
          <label><input type="checkbox" checked={config.beta_label} onChange={e => setConfig({ ...config, beta_label: e.target.checked })} /> Mark all messages as beta tests</label>
          <button disabled={busy} onClick={() => act(() => api('settings/', 'PATCH', { product_name: config.product_name, sender_name: config.sender_name, sender_email: config.sender_email, application_url: config.application_url, logo_url: config.logo_url, support_url: config.support_url, footer_text: config.footer_text, beta_label: config.beta_label }), 'Branding saved.')}>Save branding</button>
        </section>
        <section className="notification-card"><h2>Approved beta recipients · {approvals.filter(a => a.active).length}</h2><p>Approval applies to this exact account and address. Existing profile addresses do not grant approval.</p>
          <label>Account ID<input type="number" min="1" value={userId} onChange={e => setUserId(e.target.value)} /></label>
          <label>Exact current email<input type="email" value={email} onChange={e => setEmail(e.target.value)} /></label>
          <button disabled={busy || !userId || !email} onClick={() => { if (window.confirm(`Approve ${email} for beta notifications?`)) act(() => api('allowlist/', 'POST', { user_id: Number(userId), email, active: true }), 'Beta approval recorded.') }}>Approve recipient</button>
          <ul>{approvals.map(a => <li key={a.user_id}>{a.email} · {a.active ? 'Approved' : 'Revoked'} {a.active && <button disabled={busy} onClick={() => act(() => api('allowlist/', 'POST', { ...a, active: false }), 'Approval revoked; pending messages suppressed.')}>Revoke</button>}</li>)}</ul>
        </section>
        <section className="notification-card"><h2>Test preview</h2><select aria-label="Test recipient" value={testUserId} onChange={e => { setTestUserId(e.target.value); setPreview(null) }}><option value="">Choose an approved recipient</option>{approvals.filter(a => a.active).map(a => <option key={a.user_id} value={a.user_id}>{a.email}</option>)}</select>
          <button disabled={busy || !testUserId} onClick={() => act(async () => setPreview(await api('test/', 'POST', { user_id: Number(testUserId), action: 'preview' })), 'Preview only; no email sent.')}>Preview</button>
          {preview && <><dl><dt>From</dt><dd>{preview.from}</dd><dt>To</dt><dd>{preview.to.join(', ')}</dd><dt>Subject</dt><dd>{preview.subject}</dd></dl><pre>{preview.text}</pre><button disabled={busy} onClick={() => act(() => api('test/', 'POST', { user_id: Number(testUserId), action: 'simulate' }), 'Simulation recorded. No email sent.')}>Record simulation</button>{config.live_runtime && <button disabled={busy} onClick={() => { if (window.confirm(`Send this beta test to ${preview.to.join(', ')}?`)) act(() => api('test/', 'POST', { user_id: Number(testUserId), action: 'send' }), 'Test processed under current delivery controls.') }}>Send test email</button>}</>}
        </section>
      </>}
      <section className="notification-card"><h2>Approval recipients and timezone</h2><select aria-label="Notification Domain" value={domainId} onChange={e => setDomainId(e.target.value)}><option value="">Choose Domain</option>{config.domains.map(d => <option value={d.id} key={d.id}>{d.name}</option>)}</select>
        {domain && <><label>Request-window timezone<input value={domain.timezone} onChange={e => setDomain({ ...domain, timezone: e.target.value })} /></label><p>Select only the people who should receive approval-request emails.</p>{domain.candidates.map(u => <label key={u.id}><input type="checkbox" checked={domain.approver_ids.includes(u.id)} onChange={e => setDomain({ ...domain, approver_ids: e.target.checked ? [...domain.approver_ids, u.id] : domain.approver_ids.filter(id => id !== u.id) })} />{u.name}</label>)}{!domain.approver_ids.length && <p role="status">No approval recipients designated.</p>}<button disabled={busy} onClick={() => act(() => api(`domains/${domainId}/`, 'PATCH', { timezone: domain.timezone, approver_ids: domain.approver_ids }), 'Domain notification settings saved.')}>Save Domain settings</button></>}
      </section>
      <section className="notification-card"><h2>Failed sends</h2>{outstanding.length === 0 ? <p>No outstanding failed sends.</p> : outstanding.map(m => <div key={m.id}><strong>{m.email}</strong> · {m.kind} · {m.reason}<button disabled={busy} onClick={() => act(() => api(`history/${m.id}/review/`, 'POST', {}), 'Marked reviewed. No resend requested.')}>Mark reviewed</button></div>)}</section>
      <section className="notification-card"><h2>Notification history</h2><button disabled={busy} onClick={() => act(async () => {}, 'History refreshed.')}>Refresh</button><p>Six-month retention. Submitted does not mean delivered.</p>{messages.map(m => <details key={m.id}><summary>{new Date(m.created_at).toLocaleString()} · {m.email} · {m.status}</summary><p>{m.kind} {m.urgent && '· URGENT'} · {m.reason || 'No delivery error'} · {m.attempt_count} attempts</p>{m.attempts.map((a, i) => <p key={i}>Attempt {a.number}: {a.outcome} {a.reason}</p>)}</details>)}</section>
<section className="notification-card"><h2>Settings audit</h2>{audits.map(a => <details key={a.id}><summary>{new Date(a.created_at).toLocaleString()} · {a.action}</summary><pre>{JSON.stringify(a.details, null, 2)}</pre></details>)}</section>
    </>}
  </section>
}
