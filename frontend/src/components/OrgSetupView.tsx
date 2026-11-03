import React from 'react'
import { API_BASE } from '../api'
import UserOnboardingView from './UserOnboardingView'
import ScheduleImportView from './ScheduleImportView'

type Organization = {
  id: number
  name: string
  setup_contact_email: string
  region_count: number
  domain_count: number
  created_at: string
}

export default function OrgSetupView() {
  const [tab, setTab] = React.useState<'organizations' | 'users' | 'schedules'>('organizations')
  const [organizations, setOrganizations] = React.useState<Organization[]>([])
  const [name, setName] = React.useState('')
  const [contactEmail, setContactEmail] = React.useState('')
  const [created, setCreated] = React.useState<Organization | null>(null)
  const [preferredOrganizationId, setPreferredOrganizationId] = React.useState<number | null>(null)
  const [busy, setBusy] = React.useState(false)
  const [message, setMessage] = React.useState('')

  const loadOrganizations = React.useCallback(async () => {
    const response = await fetch(`${API_BASE}/support/user-onboarding/`)
    const data = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(data.detail || 'Unable to load Organization setup.')
    setOrganizations(data.organizations || [])
  }, [])

  React.useEffect(() => { loadOrganizations().catch((error) => setMessage(error.message)) }, [loadOrganizations])

  const createOrganization = async () => {
    setBusy(true); setMessage(''); setCreated(null)
    try {
      const response = await fetch(`${API_BASE}/support/org-setup/organizations/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ name: name.trim(), setup_contact_email: contactEmail.trim() }),
      })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || 'Unable to create Organization.')
      setCreated(data); setPreferredOrganizationId(data.id); setName(''); setContactEmail('')
      setMessage(`${data.name} was created. No users, access, or notifications were created.`)
      await loadOrganizations()
    } catch (error) { setMessage(error instanceof Error ? error.message : 'Unable to create Organization.') }
    finally { setBusy(false) }
  }

  return <section className="org-setup-page">
    <div className="org-setup-tabs" role="tablist" aria-label="Organization setup">
      <button type="button" role="tab" aria-selected={tab === 'organizations'} className={tab === 'organizations' ? 'active' : ''} onClick={() => setTab('organizations')}>Organizations</button>
      <button type="button" role="tab" aria-selected={tab === 'users'} className={tab === 'users' ? 'active' : ''} onClick={() => setTab('users')}>User Onboarding</button>
      <button type="button" role="tab" aria-selected={tab === 'schedules'} className={tab === 'schedules' ? 'active' : ''} onClick={() => setTab('schedules')}>Schedule Import</button>
    </div>

    {tab === 'organizations' && <div className="onboarding-page">
      <div className="onboarding-card">
        <div className="onboarding-heading"><div><h2>Create Organization</h2><p>Create the ATLAS tenant now; onboarding can continue whenever the Organization is ready.</p></div></div>
        {message && <div className="onboarding-message" role="status">{message}</div>}
        <div className="onboarding-controls org-create-controls">
          <label>Organization name<input value={name} onChange={(event) => setName(event.target.value)} maxLength={160} /></label>
          <label>Setup contact email <small>Optional · informational only</small><input type="email" value={contactEmail} onChange={(event) => setContactEmail(event.target.value)} /></label>
          <button type="button" className="primary-button" disabled={busy || !name.trim()} onClick={createOrganization}>Create Organization</button>
        </div>
        <p className="org-setup-note">Creates one Region using the Organization name and one Physician Domain. It does not create accounts, grant access, assign an Org Admin, or send email.</p>
        {created && <div className="org-created-actions"><strong>{created.name} is ready.</strong><button type="button" onClick={() => { setPreferredOrganizationId(created.id); setTab('users') }}>Continue to User Onboarding</button></div>}
      </div>
      <div className="onboarding-card"><h2>Organizations</h2><div className="org-setup-list">
        {organizations.map((item) => <div key={item.id}><span><strong>{item.name}</strong><small>{item.setup_contact_email || 'No setup contact recorded'}</small></span><span>{item.region_count} region{item.region_count === 1 ? '' : 's'}</span><span>{item.domain_count} domain{item.domain_count === 1 ? '' : 's'}</span><span className="org-setup-row-actions"><button type="button" onClick={() => { setPreferredOrganizationId(item.id); setTab('users') }}>Users</button><button type="button" onClick={() => { setPreferredOrganizationId(item.id); setTab('schedules') }}>Schedule</button></span></div>)}
      </div></div>
    </div>}
    {tab === 'users' && <UserOnboardingView preferredOrganizationId={preferredOrganizationId} />}
    {tab === 'schedules' && <ScheduleImportView preferredOrganizationId={preferredOrganizationId} />}
  </section>
}
