import React from 'react'
import { API_BASE } from '../api'

type Organization = { id: number; name: string }
type Notice = { code: string; message: string }
type PreviewRow = {
  row_number: number
  email: string
  desired_display_name: string
  action_label: string
  warnings: Notice[]
  errors: Notice[]
  domain_actions: Array<{ region_name: string; domain_name: string; access: string; outcome: string }>
}
type ImportBatch = {
  id: number
  organization_name: string
  status: 'validated' | 'applied' | 'undone'
  source_filename: string
  created_at: string
  preview: {
    counts: Record<string, number>
    has_errors: boolean
    has_warnings: boolean
    rows: PreviewRow[]
  }
  result?: { counts?: Record<string, number> }
}

type UserOnboardingViewProps = { preferredOrganizationId?: number | null }

export default function UserOnboardingView({ preferredOrganizationId = null }: UserOnboardingViewProps) {
  const [organizations, setOrganizations] = React.useState<Organization[]>([])
  const [history, setHistory] = React.useState<ImportBatch[]>([])
  const [organizationId, setOrganizationId] = React.useState<number | ''>('')
  const [file, setFile] = React.useState<File | null>(null)
  const [batch, setBatch] = React.useState<ImportBatch | null>(null)
  const [acknowledged, setAcknowledged] = React.useState(false)
  const [busy, setBusy] = React.useState(false)
  const [message, setMessage] = React.useState('')

  const load = React.useCallback(async () => {
    const response = await fetch(`${API_BASE}/support/user-onboarding/`)
    if (!response.ok) throw new Error('User onboarding is not available for this account.')
    const data = await response.json()
    setOrganizations(data.organizations || [])
    setHistory(data.imports || [])
    setOrganizationId((current) => (
      preferredOrganizationId && data.organizations?.some((item: Organization) => item.id === preferredOrganizationId)
        ? preferredOrganizationId
        : current || data.organizations?.[0]?.id || ''
    ))
  }, [preferredOrganizationId])

  React.useEffect(() => { load().catch((error) => setMessage(error.message)) }, [load])

  const download = async (url: string, fallbackName: string) => {
    const response = await fetch(url)
    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).detail || 'Download failed.')
    const blob = await response.blob()
    const disposition = response.headers.get('Content-Disposition') || ''
    const filename = disposition.match(/filename="?([^";]+)"?/)?.[1] || fallbackName
    const href = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = href; anchor.download = filename; anchor.click()
    URL.revokeObjectURL(href)
  }

  const validate = async () => {
    if (!organizationId || !file) { setMessage('Choose an organization and its completed onboarding workbook.'); return }
    setBusy(true); setMessage('')
    try {
      const body = new FormData(); body.append('organization_id', String(organizationId)); body.append('file', file)
      const response = await fetch(`${API_BASE}/support/user-onboarding/validate/`, { method: 'POST', body })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || 'Validation failed.')
      setBatch(data); setAcknowledged(false); setMessage('Validation complete. Review every warning before applying.')
      await load()
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Validation failed.') }
    finally { setBusy(false) }
  }

  const apply = async () => {
    if (!batch) return
    setBusy(true); setMessage('')
    try {
      const response = await fetch(`${API_BASE}/support/user-onboarding/${batch.id}/apply/`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ acknowledge_warnings: acknowledged }),
      })
      const data = await response.json()
      if (!response.ok) { if (data.import) setBatch(data.import); throw new Error(data.detail || 'Import failed.') }
      setBatch(data); setMessage('Import applied. No invitations or passwords were sent or created.')
      await load()
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Import failed.') }
    finally { setBusy(false) }
  }

  const undo = async (item: ImportBatch) => {
    if (!window.confirm('Undo only the changes created by this onboarding import?')) return
    setBusy(true); setMessage('')
    try {
      const response = await fetch(`${API_BASE}/support/user-onboarding/${item.id}/undo/`, { method: 'POST' })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || 'Undo is blocked.')
      if (batch?.id === item.id) setBatch(data)
      setMessage('Import changes were undone.'); await load()
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Undo failed.') }
    finally { setBusy(false) }
  }

  return <section className="onboarding-page">
    <div className="onboarding-card">
      <div className="onboarding-heading">
        <div><h2>User onboarding</h2><p>Support-only, organization-specific import. Contracts, passwords, and emails are not created.</p></div>
        {organizationId && <button type="button" onClick={() => download(`${API_BASE}/support/user-onboarding/template/${organizationId}/`, 'atlas-user-onboarding.xlsx')}>Download template</button>}
      </div>
      {message && <div className="onboarding-message" role="status">{message}</div>}
      <div className="onboarding-controls">
        <label>Organization<select value={organizationId} onChange={(event) => { setOrganizationId(Number(event.target.value)); setBatch(null) }}>
          {organizations.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}
        </select></label>
        <label>Completed .xlsx<input type="file" accept=".xlsx" onChange={(event) => { setFile(event.target.files?.[0] || null); setBatch(null) }} /></label>
        <button className="primary-button" type="button" disabled={busy || !file || !organizationId} onClick={validate}>Validate and preview</button>
      </div>
    </div>

    {batch?.preview && <div className="onboarding-card">
      <div className="onboarding-summary">
        <strong>Preview #{batch.id}</strong>
        <span>{batch.preview.counts.total || 0} rows</span>
        <span>{batch.preview.counts.create_new_account || 0} new</span>
        <span>{batch.preview.counts.add_existing_account || 0} existing accounts</span>
        <span className={batch.preview.has_warnings ? 'warning-text' : ''}>{batch.preview.counts.warnings || 0} warnings</span>
        <span className={batch.preview.has_errors ? 'error-text' : ''}>{batch.preview.counts.errors || 0} errors</span>
      </div>
      <div className="onboarding-preview-table"><table><thead><tr><th>Row</th><th>User</th><th>Action</th><th>Domain access</th><th>Review</th></tr></thead><tbody>
        {batch.preview.rows.map((row) => <tr key={row.row_number}>
          <td>{row.row_number}</td><td><strong>{row.desired_display_name || '—'}</strong><small>{row.email}</small></td><td>{row.action_label}</td>
          <td>{row.domain_actions.length ? row.domain_actions.map((item) => <small key={`${item.region_name}-${item.domain_name}`}>{item.region_name} · {item.domain_name}: {item.access.replace('_', ' ')}</small>) : 'None'}</td>
          <td>{row.errors.map((item) => <small className="error-text" key={item.code}>{item.message}</small>)}{row.warnings.map((item) => <small className="warning-text" key={item.code}>{item.message}</small>)}{!row.errors.length && !row.warnings.length && 'Ready'}</td>
        </tr>)}
      </tbody></table></div>
      {batch.status === 'validated' && <div className="onboarding-apply-row">
        {batch.preview.has_warnings && <label><input type="checkbox" checked={acknowledged} onChange={(event) => setAcknowledged(event.target.checked)} /> I reviewed and accept all warnings.</label>}
        <button className="primary-button" type="button" disabled={busy || batch.preview.has_errors || (batch.preview.has_warnings && !acknowledged)} onClick={apply}>Apply import</button>
      </div>}
      {batch.status !== 'validated' && <button type="button" onClick={() => download(`${API_BASE}/support/user-onboarding/${batch.id}/results/`, `atlas-onboarding-results-${batch.id}.xlsx`)}>Download results</button>}
    </div>}

    <div className="onboarding-card"><h2>Recent imports</h2><div className="onboarding-history">
      {history.map((item) => <div key={item.id}><span><strong>#{item.id} · {item.organization_name}</strong><small>{item.source_filename} · {new Date(item.created_at).toLocaleString()}</small></span><b>{item.status}</b><span>
        {item.status !== 'validated' && <button type="button" onClick={() => download(`${API_BASE}/support/user-onboarding/${item.id}/results/`, `atlas-onboarding-results-${item.id}.xlsx`)}>Results</button>}
        {item.status === 'applied' && <button type="button" className="danger-outline" disabled={busy} onClick={() => undo(item)}>Undo</button>}
      </span></div>)}
      {!history.length && <p>No onboarding imports yet.</p>}
    </div></div>
  </section>
}
