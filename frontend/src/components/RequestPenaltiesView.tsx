import { useEffect, useMemo, useState } from 'react'
import { API_BASE } from '../api'
import { readSessionString, writeSessionSelection } from '../utils/sessionSelection'

const penaltyFields = [
  ['weight_fixed', 'Fixed'],
  ['weight_high', 'High'],
  ['weight_medium', 'Medium'],
  ['weight_low', 'Low'],
] as const
type PenaltyField = typeof penaltyFields[number][0]
type Domain = { id: number; name: string; region: number; region_name: string }
type ContractRow = {
  id: number
  name: string
  active: boolean
  shared_fields: PenaltyField[]
  penalties: Record<PenaltyField, string>
}
type PenaltyPayload = {
  domain: number
  domain_name: string
  configured: boolean
  penalties: Record<PenaltyField, string>
  contracts: ContractRow[]
}

async function apiError(response: Response) {
  try {
    const payload = await response.json()
    return String(payload?.detail || 'Unable to save request penalties.')
  } catch { return 'Unable to save request penalties.' }
}

export default function RequestPenaltiesView({
  onShowContracts,
  onShowSharedRules,
  onShowCustomSharedRules,
  onShowUserOverrides,
}: {
  onShowContracts: () => void
  onShowSharedRules: () => void
  onShowCustomSharedRules: () => void
  onShowUserOverrides: () => void
}) {
  const [domains, setDomains] = useState<Domain[]>([])
  const [regionFilter, setRegionFilter] = useState(() => readSessionString('atlas.contracts.region'))
  const [domainFilter, setDomainFilter] = useState(() => readSessionString('atlas.contracts.domain'))
  const [data, setData] = useState<PenaltyPayload | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const regions = useMemo(() => Array.from(new Map(domains.map((row) => [row.region, row.region_name])).entries()), [domains])
  const availableDomains = useMemo(() => domains.filter((row) => !regionFilter || String(row.region) === regionFilter), [domains, regionFilter])

  useEffect(() => {
    fetch(`${API_BASE}/domains/?active=true&permission=manage_build_workspace`, { credentials: 'include' })
      .then(async (response) => {
        if (!response.ok) throw new Error('Unable to load domains.')
        const rows = await response.json() as Domain[]
        setDomains(rows)
        const selected = rows.find((row) => String(row.id) === domainFilter)
          || rows.find((row) => !regionFilter || String(row.region) === regionFilter)
          || rows[0]
        if (selected) {
          setRegionFilter(String(selected.region))
          setDomainFilter(String(selected.id))
        }
      })
      .catch((loadError) => setError(loadError instanceof Error ? loadError.message : 'Unable to load domains.'))
  }, [])

  useEffect(() => {
    if (!domainFilter) return
    setLoading(true); setError(null); setNotice(null)
    fetch(`${API_BASE}/contract-request-penalties/?domain=${domainFilter}`, { credentials: 'include' })
      .then(async (response) => {
        if (!response.ok) throw new Error(await apiError(response))
        setData(await response.json())
      })
      .catch((loadError) => setError(loadError instanceof Error ? loadError.message : 'Unable to load request penalties.'))
      .finally(() => setLoading(false))
  }, [domainFilter])
  useEffect(() => writeSessionSelection('atlas.contracts.region', regionFilter), [regionFilter])
  useEffect(() => writeSessionSelection('atlas.contracts.domain', domainFilter), [domainFilter])

  const updatePenalty = (field: PenaltyField, value: string) => setData((current) => current ? ({ ...current, penalties: { ...current.penalties, [field]: value } }) : current)
  const toggleField = (contractId: number, field: PenaltyField, checked: boolean) => setData((current) => current ? ({
    ...current,
    contracts: current.contracts.map((row) => row.id !== contractId ? row : ({
      ...row,
      shared_fields: checked
        ? [...new Set([...row.shared_fields, field])]
        : row.shared_fields.filter((item) => item !== field),
    })),
  }) : current)
  const setAll = (checked: boolean) => setData((current) => current ? ({
    ...current,
    contracts: current.contracts.map((row) => ({ ...row, shared_fields: checked ? penaltyFields.map(([field]) => field) : [] })),
  }) : current)

  const save = async () => {
    if (!data) return
    const linked = data.contracts.reduce((count, row) => count + row.shared_fields.length, 0)
    const affected = data.contracts.filter((row) => row.shared_fields.length).map((row) => row.name)
    if (!window.confirm(`Apply shared request penalties to ${linked} selected priority setting(s) across ${affected.length} contract(s)?\n\n${affected.map((name) => `• ${name}`).join('\n')}\n\nUnselected priorities will keep their current contract values.`)) return
    try {
      setSaving(true); setError(null); setNotice(null)
      const response = await fetch(`${API_BASE}/contract-request-penalties/`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ domain: data.domain, penalties: data.penalties, contracts: data.contracts.map((row) => ({ id: row.id, shared_fields: row.shared_fields })) }),
      })
      if (!response.ok) throw new Error(await apiError(response))
      setData(await response.json())
      setNotice('Shared request penalties updated. Unselected contract priorities were not changed.')
    } catch (saveError) { setError(saveError instanceof Error ? saveError.message : 'Unable to save request penalties.') }
    finally { setSaving(false) }
  }

  return <div className="facilities-view-card">
    <div className="contract-page-tabs" role="tablist">
      <button type="button" onClick={onShowContracts}>Contracts</button>
      <button type="button" onClick={onShowSharedRules}>Shared Rules</button>
      <button type="button" onClick={onShowCustomSharedRules}>Custom Shared Rules</button>
      <button type="button" className="active" aria-selected="true">Request Penalties</button>
      <button type="button" onClick={onShowUserOverrides}>User Overrides</button>
    </div>
    <div className="facilities-header contracts-header">
      <div><h2>Request Penalties</h2><p className="section-help">Set domain defaults, then choose which priorities each contract follows.</p></div>
      <div className="contracts-toolbar">
        {regions.length > 1 && <label className="facility-field contracts-domain-filter"><span>Region</span><select value={regionFilter} onChange={(event) => { const next = event.target.value; setRegionFilter(next); setDomainFilter(String(domains.find((row) => String(row.region) === next)?.id || '')) }}>{regions.map(([id, name]) => <option key={id} value={id}>{name}</option>)}</select></label>}
        {availableDomains.length > 1 && <label className="facility-field contracts-domain-filter"><span>Domain</span><select value={domainFilter} onChange={(event) => setDomainFilter(event.target.value)}>{availableDomains.map((row) => <option key={row.id} value={row.id}>{row.name}</option>)}</select></label>}
      </div>
    </div>
    {error && <div className="facilities-error">{error}</div>}{notice && <div className="contract-saved-banner">{notice}</div>}
    {loading ? <div className="scheduler-loading">Loading request penalties...</div> : data && <>
      {!data.configured && <div className="request-penalty-intro">Existing contracts will not change until you select priorities and apply these shared values.</div>}
      <section className="request-penalty-values">
        {penaltyFields.map(([field, label]) => <label className="facility-field" key={field}><span>{label}</span><input type="number" min="0" step="1" value={data.penalties[field]} onChange={(event) => updatePenalty(field, event.target.value)} /></label>)}
      </section>
      <div className="request-penalty-actions"><button type="button" onClick={() => setAll(true)}>Select All</button><button type="button" onClick={() => setAll(false)}>Clear All</button><button type="button" className="primary-action" disabled={saving} onClick={save}>{saving ? 'Applying...' : 'Apply Shared Penalties'}</button></div>
      <div className="scheduler-table-wrap"><table className="scheduler-table request-penalty-table"><thead><tr><th>Contract</th>{penaltyFields.map(([field, label]) => <th key={field}>{label}</th>)}</tr></thead><tbody>
        {data.contracts.map((contract) => <tr key={contract.id}><td><strong>{contract.name}</strong>{!contract.active && <span className="table-subtext">Inactive</span>}</td>{penaltyFields.map(([field]) => {
          const shared = contract.shared_fields.includes(field)
          return <td key={field}><label className="request-penalty-choice"><input type="checkbox" checked={shared} onChange={(event) => toggleField(contract.id, field, event.target.checked)} /><span>{shared ? (data.penalties[field] || 'Blank') : `Contract: ${contract.penalties[field] || 'Blank'}`}</span></label></td>
        })}</tr>)}
      </tbody></table></div>
    </>}
  </div>
}
