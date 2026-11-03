import React from 'react'
import { API_BASE } from '../api'

type Domain = { id: number; name: string }
type Region = { id: number; name: string; domains: Domain[] }
type Organization = { id: number; name: string; regions: Region[] }
type Profile = { id: number; organization_id: number; domain_id: number; name: string; source_format: string }
type MappingItem = { source: string; mapped_id: number | string; match_type?: string; occurrences?: number }
type OptionSet = {
  facilities: Array<{ id: number; name: string; short_name: string }>
  shifts: Array<{ id: number; name: string; facility_id: number; facility_name?: string; facility_short_name?: string }>
  users: Array<{ id: number; name: string; full_name: string; email: string; first_name?: string; last_name?: string }>
}
type Preview = {
  has_errors: boolean
  replacement_required: boolean
  errors: Array<{ code: string; message: string }>
  rows: Array<{ row_number: number; source_key?: string; source_cell?: string; date: string; facility: string; shift: string; user: string; errors: string[] }>
  counts: Record<string, number>
}
type Batch = {
  id: number
  organization_id: number
  organization_name: string
  region_id: number
  domain_id: number
  domain_name: string
  schedule_block_name: string
  import_start_date: string
  import_end_date: string
  profile_id: number | null
  status: 'parsed' | 'validated' | 'applied'
  source_filename: string
  source_layout: 'flat_table' | 'calendar_grid'
  headers: string[]
  column_mapping: Record<string, string>
  value_mappings: Record<string, MappingItem[]>
  mapping_values?: Record<string, MappingItem[]>
  options?: OptionSet
  preview: Preview
  result?: Record<string, number | boolean>
  created_at: string
}

const emptyOptions: OptionSet = { facilities: [], shifts: [], users: [] }

export default function ScheduleImportView({ preferredOrganizationId = null }: { preferredOrganizationId?: number | null }) {
  const [organizations, setOrganizations] = React.useState<Organization[]>([])
  const [profiles, setProfiles] = React.useState<Profile[]>([])
  const [history, setHistory] = React.useState<Batch[]>([])
  const [organizationId, setOrganizationId] = React.useState<number | ''>('')
  const [regionId, setRegionId] = React.useState<number | ''>('')
  const [domainId, setDomainId] = React.useState<number | ''>('')
  const [startMonth, setStartMonth] = React.useState('')
  const [endMonth, setEndMonth] = React.useState('')
  const [profileId, setProfileId] = React.useState<number | ''>('')
  const [profileName, setProfileName] = React.useState('')
  const [saveProfile, setSaveProfile] = React.useState(false)
  const [file, setFile] = React.useState<File | null>(null)
  const [batch, setBatch] = React.useState<Batch | null>(null)
  const [columns, setColumns] = React.useState<Record<string, string>>({ date: '', facility: '', shift: '', user: '' })
  const [mappings, setMappings] = React.useState<Record<string, MappingItem[]>>({ facility: [], shift: [], user: [] })
  const [options, setOptions] = React.useState<OptionSet>(emptyOptions)
  const [replaceExisting, setReplaceExisting] = React.useState(false)
  const [busy, setBusy] = React.useState(false)
  const [message, setMessage] = React.useState('')
  const [messageKind, setMessageKind] = React.useState<'info' | 'error'>('info')
  const mappingRef = React.useRef<HTMLDivElement | null>(null)

  const load = React.useCallback(async () => {
    const response = await fetch(`${API_BASE}/support/schedule-import/`)
    const data = await response.json().catch(() => ({}))
    if (!response.ok) throw new Error(data.detail || 'Schedule import is not available for this account.')
    setOrganizations(data.organizations || [])
    setProfiles(data.profiles || [])
    setHistory(data.imports || [])
    setOrganizationId((current) => preferredOrganizationId || current || data.organizations?.[0]?.id || '')
  }, [preferredOrganizationId])

  React.useEffect(() => { load().catch((error) => setMessage(error.message)) }, [load])

  const organization = organizations.find((item) => item.id === organizationId)
  const regions = organization?.regions || []
  const region = regions.find((item) => item.id === regionId)
  const domains = region?.domains || []
  const domain = domains.find((item) => item.id === domainId)
  const availableProfiles = profiles.filter((item) => item.organization_id === organizationId && item.domain_id === domainId)

  React.useEffect(() => {
    if (!regions.some((item) => item.id === regionId)) setRegionId(regions[0]?.id || '')
  }, [organizationId, regionId, regions])
  React.useEffect(() => {
    if (!domains.some((item) => item.id === domainId)) setDomainId(domains[0]?.id || '')
  }, [regionId, domainId, domains])
  React.useEffect(() => {
    if (!availableProfiles.some((item) => item.id === profileId)) { setProfileId(''); setProfileName('') }
  }, [domainId, profileId, availableProfiles])

  const parse = async () => {
    if (!organizationId || !domainId || !startMonth || !endMonth || !file) { setMessageKind('error'); setMessage('Choose the destination, month range, and an .xls, .xlsx, or .csv schedule export.'); return }
    setBusy(true); setMessage(''); setMessageKind('info')
    try {
      const body = new FormData()
      body.append('organization_id', String(organizationId)); body.append('domain_id', String(domainId)); body.append('start_month', startMonth); body.append('end_month', endMonth); body.append('file', file)
      if (profileId) body.append('profile_id', String(profileId))
      const response = await fetch(`${API_BASE}/support/schedule-import/parse/`, { method: 'POST', body })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || 'The schedule could not be read.')
      setBatch(data); setColumns({ date: '', facility: '', shift: '', user: '', ...(data.column_mapping || {}) })
      setMappings(data.mapping_values || data.value_mappings || { facility: [], shift: [], user: [] }); setOptions(data.options || emptyOptions)
      setReplaceExisting(Boolean(data.preview?.replacement_required))
      setMessageKind('info'); setMessage(data.column_mapping && Object.keys(data.column_mapping).length ? 'Saved profile loaded. Review mappings and validation.' : 'File read. Match the four source columns.')
      window.setTimeout(() => mappingRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 0)
    } catch (error) { setMessageKind('error'); setMessage(error instanceof Error ? error.message : 'The schedule could not be read.') }
    finally { setBusy(false) }
  }

  const openImport = async (importId: number) => {
    setBusy(true); setMessage(''); setMessageKind('info')
    try {
      const response = await fetch(`${API_BASE}/support/schedule-import/${importId}/`)
      const data = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(data.detail || 'The schedule import could not be opened.')
      setBatch(data)
      setColumns({ date: '', facility: '', shift: '', user: '', ...(data.column_mapping || {}) })
      setMappings(data.mapping_values || data.value_mappings || { facility: [], shift: [], user: [] })
      setOptions(data.options || emptyOptions)
      setReplaceExisting(Boolean(data.preview?.replacement_required))
      setOrganizationId(data.organization_id || organizationId)
      setRegionId(data.region_id || regionId)
      setDomainId(data.domain_id || domainId)
      setStartMonth(data.import_start_date?.slice(0, 7) || '')
      setEndMonth(data.import_end_date?.slice(0, 7) || '')
      setMessage(data.status === 'applied' ? 'Imported schedule opened for review.' : 'Continue matching this schedule import.')
      window.setTimeout(() => mappingRef.current?.scrollIntoView({ behavior: 'smooth', block: 'start' }), 0)
    } catch (error) {
      setMessageKind('error'); setMessage(error instanceof Error ? error.message : 'The schedule import could not be opened.')
    } finally { setBusy(false) }
  }

  const deleteImport = async (item: Batch) => {
    if (item.status === 'applied') return
    if (!window.confirm(`Delete import #${item.id} (${item.source_filename})? This removes the unused upload and its mappings.`)) return
    setBusy(true); setMessage(''); setMessageKind('info')
    try {
      const response = await fetch(`${API_BASE}/support/schedule-import/${item.id}/`, { method: 'DELETE' })
      if (!response.ok) {
        const data = await response.json().catch(() => ({}))
        throw new Error(data.detail || 'The schedule import could not be deleted.')
      }
      if (batch?.id === item.id) setBatch(null)
      setMessage(`Import #${item.id} deleted.`)
      await load()
    } catch (error) {
      setMessageKind('error'); setMessage(error instanceof Error ? error.message : 'The schedule import could not be deleted.')
    } finally { setBusy(false) }
  }

  const configure = async (save = false) => {
    if (!batch) return
    setBusy(true); setMessage('')
    try {
      const response = await fetch(`${API_BASE}/support/schedule-import/${batch.id}/configure/`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ column_mapping: columns, value_mappings: mappings, save_profile: save && saveProfile, profile_name: profileName.trim() }),
      })
      const data = await response.json()
      if (!response.ok) throw new Error(data.detail || 'Mappings could not be validated.')
      setBatch(data); setMappings(data.mapping_values || {}); setOptions(data.options || emptyOptions)
      setReplaceExisting(Boolean(data.preview?.replacement_required))
      setMessageKind(data.preview?.has_errors ? 'error' : 'info'); setMessage(data.preview?.has_errors ? 'Review and resolve the highlighted mappings.' : 'All rows are mapped and ready for final review.')
      if (save && saveProfile) await load()
    } catch (error) { setMessageKind('error'); setMessage(error instanceof Error ? error.message : 'Mappings could not be validated.') }
    finally { setBusy(false) }
  }

  const setMappedValue = (field: string, source: string, mappedId: string) => {
    setMappings((current) => ({
      ...current,
      [field]: (current[field] || []).map((item) => item.source === source ? { ...item, mapped_id: mappedId, match_type: mappedId ? 'confirmed' : 'unmatched' } : item),
    }))
  }

  const apply = async () => {
    if (!batch || batch.status !== 'validated') return
    const action = batch.preview.replacement_required ? 'replace the currently published assignments' : 'publish these imported assignments'
    if (!window.confirm(`Apply this import and ${action} for ${batch.schedule_block_name}?`)) return
    setBusy(true); setMessage('')
    try {
      const response = await fetch(`${API_BASE}/support/schedule-import/${batch.id}/apply/`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ replace_existing: replaceExisting }),
      })
      const data = await response.json()
      if (!response.ok) { if (data.import) setBatch(data.import); throw new Error(data.detail || 'The import was not applied.') }
      setBatch(data); setMessageKind('info'); setMessage(`Imported ${data.result?.assignment_count || 0} assignments. This is now the published schedule baseline.`); await load()
    } catch (error) { setMessageKind('error'); setMessage(error instanceof Error ? error.message : 'The import was not applied.') }
    finally { setBusy(false) }
  }

  const renderMapping = (field: 'facility' | 'shift' | 'user', label: string) => <div className="schedule-import-map-group">
    <h3>{label}</h3>
    {(mappings[field] || []).map((item) => <label key={item.source} className={!item.mapped_id ? 'schedule-import-unmatched' : ''}><span title={item.source}>{item.source}{item.occurrences ? <small>{item.occurrences} occurrence{item.occurrences === 1 ? '' : 's'}</small> : null}</span><span className={`schedule-import-match ${item.match_type || 'unmatched'}`}>{item.match_type === 'exact' ? 'Exact' : item.match_type === 'probable' ? 'Probable' : item.match_type === 'saved' ? 'Saved' : item.match_type === 'confirmed' ? 'Selected' : 'Needs match'}</span><select value={item.mapped_id || ''} onChange={(event) => setMappedValue(field, item.source, event.target.value)}>
      <option value="">Not mapped</option>
      {field === 'facility' && options.facilities.map((option) => <option key={option.id} value={option.id}>{option.short_name} · {option.name}</option>)}
      {field === 'shift' && options.shifts.map((option) => <option key={option.id} value={option.id}>{option.name}</option>)}
      {field === 'user' && <option value="__OPEN__">Open / Unassigned</option>}
      {field === 'user' && options.users.map((option) => <option key={option.id} value={option.id}>{option.name} · {option.email}</option>)}
    </select></label>)}
    {!(mappings[field] || []).length && <p>No values loaded yet.</p>}
  </div>

  return <section className="onboarding-page schedule-import-page">
    <div className="onboarding-card">
      <div className="onboarding-heading"><div><h2>Schedule import</h2><p>Map a structured export to established ATLAS users, facilities, and shifts.</p></div></div>
      {message && <div className={`onboarding-message${messageKind === 'error' ? ' error' : ''}`} role={messageKind === 'error' ? 'alert' : 'status'}>{message}</div>}
      <div className="schedule-import-destination">
        <label>Organization<select value={organizationId} onChange={(event) => { setOrganizationId(Number(event.target.value)); setBatch(null) }}>{organizations.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
        <label>Region<select value={regionId} onChange={(event) => { setRegionId(Number(event.target.value)); setBatch(null) }}>{regions.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
        <label>Domain<select value={domainId} onChange={(event) => { setDomainId(Number(event.target.value)); setBatch(null) }}>{domains.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
        <label>From month<input type="month" value={startMonth} onChange={(event) => { setStartMonth(event.target.value); setBatch(null) }} /></label>
        <label>Through month<input type="month" min={startMonth || undefined} value={endMonth} onChange={(event) => { setEndMonth(event.target.value); setBatch(null) }} /></label>
        <label>Import profile<select value={profileId} onChange={(event) => { const next = Number(event.target.value) || ''; setProfileId(next); setProfileName(availableProfiles.find((item) => item.id === next)?.name || '') }}><option value="">New mapping</option>{availableProfiles.map((item) => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label>
        <label>Schedule export<input type="file" accept=".xls,.xlsx,.csv" onChange={(event) => { setFile(event.target.files?.[0] || null); setBatch(null); setMessage('') }} /></label>
        <button type="button" className="primary-button" disabled={busy || !file || !startMonth || !endMonth} onClick={parse}>{busy ? 'Reading…' : 'Read file'}</button>
      </div>
    </div>

    {batch && <div ref={mappingRef} className="schedule-import-workflow">
      {batch.source_layout === 'calendar_grid' ? <div className="onboarding-card schedule-import-layout-summary"><strong>Calendar layout detected</strong><span>Dates read across the weekly grid</span><span>Facility comes from the matched ATLAS shift</span><span>Verify the suggested matches below</span></div> : <div className="onboarding-card"><h2>1. Match source columns</h2><div className="schedule-import-columns">
        {(['date', 'facility', 'shift', 'user'] as const).map((field) => <label key={field}>{field[0].toUpperCase() + field.slice(1)}<select value={columns[field] || ''} onChange={(event) => setColumns((current) => ({ ...current, [field]: event.target.value }))}><option value="">Choose column</option>{batch.headers.map((header) => <option key={header} value={header}>{header}</option>)}</select></label>)}
        <button type="button" disabled={busy || Object.values(columns).some((value) => !value)} onClick={() => configure(false)}>Load source values</button>
      </div></div>}

      <div className="onboarding-card"><div className="onboarding-heading"><div><h2>{batch.source_layout === 'calendar_grid' ? '1. Verify shift and user matches' : '2. Match unique values'}</h2><p>Each confirmed match applies to every identical source value.</p></div></div>
        <div className={`schedule-import-mappings${batch.source_layout === 'calendar_grid' ? ' calendar-grid' : ''}`}>{batch.source_layout !== 'calendar_grid' && renderMapping('facility', 'Facilities')}{renderMapping('shift', 'Shifts')}{renderMapping('user', 'Users')}</div>
        <div className="schedule-import-profile-row"><label><input type="checkbox" checked={saveProfile} onChange={(event) => setSaveProfile(event.target.checked)} /> Save for later imports</label>{saveProfile && <label>Profile name<input value={profileName} onChange={(event) => setProfileName(event.target.value)} placeholder="Example: ShiftAdmin calendar export" /></label>}<button type="button" className="primary-button" disabled={busy || !mappings.shift?.length || !mappings.user?.length || (batch.source_layout !== 'calendar_grid' && !mappings.facility?.length) || (saveProfile && !profileName.trim())} onClick={() => configure(true)}>Validate matches</button></div>
      </div>

      {batch.preview && <div className="onboarding-card"><div className="onboarding-summary"><strong>{batch.source_layout === 'calendar_grid' ? '2.' : '3.'} Import preview</strong><span>{batch.preview.counts?.source_rows || 0} entries</span><span>{batch.preview.counts?.assignments || 0} assignments</span><span>{batch.preview.counts?.open_rows || 0} open</span><span className={batch.preview.has_errors ? 'error-text' : ''}>{batch.preview.counts?.errors || 0} errors</span></div>
        {batch.preview.errors?.map((item) => <p className="error-text" key={item.code}>{item.message}</p>)}
        <div className="onboarding-preview-table"><table><thead><tr><th>Source</th><th>Date</th><th>Facility</th><th>Shift</th><th>User</th><th>Review</th></tr></thead><tbody>{batch.preview.rows?.map((row) => <tr key={row.source_key || row.row_number} className={row.errors.length ? 'schedule-import-error-row' : ''}><td>{row.source_cell || row.row_number}</td><td>{row.date}</td><td>{row.facility}</td><td>{row.shift}</td><td>{row.user}</td><td>{row.errors.length ? row.errors.map((error) => <small className="error-text" key={error}>{error}</small>) : 'Ready'}</td></tr>)}</tbody></table></div>
        {batch.status === 'validated' && <div className="onboarding-apply-row">{batch.preview.replacement_required && <label><input type="checkbox" checked={replaceExisting} onChange={(event) => setReplaceExisting(event.target.checked)} /> Replace the {batch.preview.counts.existing_published_assignments || 0} currently published assignments</label>}<button type="button" className="primary-button" disabled={busy || batch.preview.has_errors || (batch.preview.replacement_required && !replaceExisting)} onClick={apply}>Import and publish</button></div>}
        {batch.status === 'applied' && <div className="schedule-import-success">Applied as imported Run {batch.result?.optimizer_run_number}. The imported assignments are the virgin and live published baseline.</div>}
      </div>}
    </div>}

    <div className="onboarding-card"><h2>Recent schedule imports</h2><div className="onboarding-history">{history.map((item) => <div key={item.id}><span><strong>#{item.id} · {item.organization_name}</strong><small>{item.domain_name} · {item.schedule_block_name} · {item.source_filename}</small></span><b>{item.status}</b><span>{new Date(item.created_at).toLocaleString()}</span><span className="schedule-import-history-actions"><button type="button" disabled={busy} onClick={() => openImport(item.id)}>{item.status === 'applied' ? 'View' : 'Continue mapping'}</button>{item.status !== 'applied' && <button type="button" className="danger-outline" disabled={busy} onClick={() => deleteImport(item)}>Delete</button>}</span></div>)}{!history.length && <p>No schedule imports yet.</p>}</div></div>
  </section>
}
