import { useEffect, useMemo, useState } from 'react'
import { readSessionString, writeSessionSelection } from '../utils/sessionSelection'
import { API_BASE } from '../api'


type Contract = { id: number; domain: number; domain_name: string; region: number; region_name: string; name: string; active: boolean; facility_ids: number[] }
type Domain = { id: number; name: string; region: number; region_name: string }
type ShiftTemplate = { id: number; domain: number; region: number; facility: number; name: string; facility_name: string; active: boolean }
type ShiftTemplateRow = Omit<ShiftTemplate, 'active'> & { active: boolean | 0 | 1 }
type ContractSetting = { id: number; name: string; active: boolean; enabled: boolean; min_value: string; max_value: string; min_penalty_weight: string; max_penalty_weight: string; max_same_shifts_in_row: string; max_same_shifts_in_row_penalty_weight: string; spread_violations: boolean }
type SharedRule = {
  id: number; domain: number; domain_name: string; region: number; region_name: string; name: string; active: boolean
  period_type: 'WEEK' | 'MONTH' | 'SCHEDULE_BLOCK'; units: 'HOURS' | 'SHIFTS'; shift_template_ids: number[]
  shift_templates: Array<{ id: number; name: string; facility_id: number; facility_name: string }>
  contracts: ContractSetting[]
  reference_contract_settings?: Array<{ contract_name: string; enabled: boolean; min_value: number | null; max_value: number | null; min_penalty_weight: number | null; max_penalty_weight: number | null; max_same_shifts_in_row: number | null; max_same_shifts_in_row_penalty_weight: number | null; spread_violations: boolean }>
  reference_shift_templates?: string[]
  setup_required?: boolean
}
type SettingDraft = { contract_id: number; enabled: boolean; min_value: string; max_value: string; min_penalty_weight: string; max_penalty_weight: string; max_same_shifts_in_row: string; max_same_shifts_in_row_penalty_weight: string; spread_violations: boolean }
type BulkSettingField = 'min_value' | 'max_value' | 'min_penalty_weight' | 'max_penalty_weight'
type FormState = {
  name: string; active: boolean; contract_settings: SettingDraft[]; shift_template_ids: number[]
  period_type: 'WEEK' | 'MONTH' | 'SCHEDULE_BLOCK'; units: 'HOURS' | 'SHIFTS'; spread_violations: boolean
}

const emptyForm = (): FormState => ({ name: '', active: true, contract_settings: [], shift_template_ids: [], period_type: 'SCHEDULE_BLOCK', units: 'SHIFTS', spread_violations: true })

export function adjustSelectedContractSettings(settings: SettingDraft[], selectedContractIds: number[], field: BulkSettingField, delta: number) {
  const selectedIds = new Set(selectedContractIds)
  let changedCount = 0
  let skippedCount = 0
  const nextSettings = settings.map((setting) => {
    if (!selectedIds.has(setting.contract_id) || setting[field] === '') return setting
    const nextValue = Math.max(0, Number(setting[field]) + delta)
    const minimum = field === 'min_value' ? nextValue : setting.min_value === '' ? null : Number(setting.min_value)
    const maximum = field === 'max_value' ? nextValue : setting.max_value === '' ? null : Number(setting.max_value)
    if (minimum !== null && maximum !== null && minimum > maximum) {
      skippedCount += 1
      return setting
    }
    if (nextValue === Number(setting[field])) return setting
    changedCount += 1
    return { ...setting, [field]: String(nextValue) }
  })
  return { settings: nextSettings, changedCount, skippedCount }
}

function formSignature(form: FormState) {
  return JSON.stringify({
    ...form,
    shift_template_ids: [...form.shift_template_ids].sort((left, right) => left - right),
    contract_settings: [...form.contract_settings].sort((left, right) => left.contract_id - right.contract_id),
  })
}

async function apiError(response: Response) {
  try {
    const payload = await response.json()
    if (typeof payload?.detail === 'string') return payload.detail
    const first = Object.values(payload || {})[0]
    return Array.isArray(first) ? String(first[0]) : String(first || '')
  } catch { return '' }
}

export default function SharedRulesView({ onShowContracts, onShowSharedRules, onShowUserOverrides }: { onShowContracts: () => void; onShowSharedRules: () => void; onShowUserOverrides: () => void }) {
  const [rules, setRules] = useState<SharedRule[]>([])
  const [contracts, setContracts] = useState<Contract[]>([])
  const [domainRows, setDomainRows] = useState<Domain[]>([])
  const [templates, setTemplates] = useState<ShiftTemplate[]>([])
  const [view, setView] = useState<'active' | 'inactive'>('active')
  const [regionFilter, setRegionFilter] = useState(() => readSessionString('atlas.contracts.region'))
  const [domainFilter, setDomainFilter] = useState(() => readSessionString('atlas.contracts.domain'))
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [editingId, setEditingId] = useState<number | null>(null)
  const [editingRule, setEditingRule] = useState<SharedRule | null>(null)
  const [modalOpen, setModalOpen] = useState(false)
  const [form, setForm] = useState<FormState>(emptyForm)
  const [initialFormSignature, setInitialFormSignature] = useState(() => formSignature(emptyForm()))
  const [closeConfirmationOpen, setCloseConfirmationOpen] = useState(false)
  const [bulkSelectedContractIds, setBulkSelectedContractIds] = useState<number[]>([])
  const [bulkAdjustmentNotice, setBulkAdjustmentNotice] = useState<string | null>(null)
  const [copySource, setCopySource] = useState<SharedRule | null>(null)
  const [copyRegionId, setCopyRegionId] = useState('')
  const [copyDomainId, setCopyDomainId] = useState('')
  const [copying, setCopying] = useState(false)

  const regions = useMemo(() => Array.from(new Map(domainRows.map((domain) => [domain.region, domain.region_name])).entries()), [domainRows])
  const domains = useMemo(() => {
    const rows = new Map<number, { name: string; region: number }>()
    domainRows.forEach((domain) => rows.set(domain.id, { name: domain.name, region: domain.region }))
    return [...rows.entries()].filter(([, row]) => !regionFilter || String(row.region) === regionFilter).sort((a, b) => a[1].name.localeCompare(b[1].name))
  }, [domainRows, regionFilter])
  const selectedContracts = useMemo(() => form.contract_settings.map((setting) => contracts.find((contract) => contract.id === setting.contract_id)).filter((contract): contract is Contract => Boolean(contract)), [contracts, form.contract_settings])
  const selectedDomain = editingRule?.domain ?? selectedContracts[0]?.domain ?? null
  const availableTemplates = useMemo(() => {
    if (!selectedDomain || selectedContracts.length < 1) return []
    const facilities = new Set(selectedContracts.flatMap((contract) => contract.facility_ids))
    return templates.filter((template) => template.active && template.domain === selectedDomain && facilities.has(template.facility))
  }, [selectedContracts, selectedDomain, templates])
  const compatibility = useMemo(() => {
    const selected = templates.filter((template) => form.shift_template_ids.includes(template.id))
    return selectedContracts.map((contract) => ({
      contract,
      eligibleCount: selected.filter((template) => contract.facility_ids.includes(template.facility)).length,
      totalCount: selected.length,
    }))
  }, [form.shift_template_ids, selectedContracts, templates])

  const loadRules = async (nextView = view, nextDomain = domainFilter, nextRegion = regionFilter) => {
    const params = new URLSearchParams({ status: nextView })
    if (nextDomain) params.set('domain', nextDomain)
    else if (nextRegion) params.set('region', nextRegion)
    const response = await fetch(`${API_BASE}/shared-rules/?${params}`, { credentials: 'include' })
    if (!response.ok) throw new Error((await apiError(response)) || 'Unable to load Shared Rules.')
    setRules(await response.json())
  }
  const loadAll = async () => {
    try {
      setLoading(true); setError(null)
      const [contractsResponse, templatesResponse, domainsResponse] = await Promise.all([
        fetch(`${API_BASE}/contracts/?include_inactive=true`, { credentials: 'include' }),
        fetch(`${API_BASE}/shift-templates/?active=true&permission=manage_build_workspace`, { credentials: 'include' }),
        fetch(`${API_BASE}/domains/?permission=manage_build_workspace`, { credentials: 'include' }),
      ])
      if (!contractsResponse.ok || !templatesResponse.ok || !domainsResponse.ok) throw new Error('Unable to load Shared Rule options.')
      const [contractRows, templateRows, loadedDomains] = await Promise.all([contractsResponse.json(), templatesResponse.json(), domainsResponse.json()])
      setContracts(contractRows)
      setDomainRows(loadedDomains)
      const availableRegions = Array.from(new Set((loadedDomains as Domain[]).map((domain) => domain.region)))
      setRegionFilter((current) => availableRegions.includes(Number(current)) ? current : String(availableRegions[0] ?? ''))
      setTemplates(templateRows.map((template: ShiftTemplateRow) => ({
        ...template,
        id: Number(template.id),
        facility: Number(template.facility),
        active: template.active === true || template.active === 1,
      })))
      await loadRules()
    } catch (loadError) { setError(loadError instanceof Error ? loadError.message : 'Unable to load Shared Rules.') }
    finally { setLoading(false) }
  }
  useEffect(() => { loadAll() }, [])
  useEffect(() => { if (!loading) loadRules(view, domainFilter, regionFilter).catch((loadError) => setError(loadError.message)) }, [view, domainFilter, regionFilter])
  useEffect(() => { if (domainRows.length && domainFilter && !domains.some(([id]) => String(id) === domainFilter)) setDomainFilter('') }, [domainFilter, domainRows.length, domains])
  useEffect(() => writeSessionSelection('atlas.contracts.region', regionFilter), [regionFilter])
  useEffect(() => writeSessionSelection('atlas.contracts.domain', domainFilter), [domainFilter])

  const toggleContract = (contract: Contract) => {
    if (editingRule && contract.domain !== editingRule.domain) return
    const exists = form.contract_settings.some((row) => row.contract_id === contract.id)
    if (exists) {
      setBulkSelectedContractIds((selected) => selected.filter((id) => id !== contract.id))
      setForm({ ...form, contract_settings: form.contract_settings.filter((row) => row.contract_id !== contract.id), shift_template_ids: [] })
      return
    }
    const currentDomain = contracts.find((row) => row.id === form.contract_settings[0]?.contract_id)?.domain
    if (currentDomain && currentDomain !== contract.domain) return
    setBulkSelectedContractIds((selected) => selected.includes(contract.id) ? selected : [...selected, contract.id])
    setForm({ ...form, contract_settings: [...form.contract_settings, { contract_id: contract.id, enabled: true, min_value: '', max_value: '', min_penalty_weight: '', max_penalty_weight: '', max_same_shifts_in_row: '', max_same_shifts_in_row_penalty_weight: '', spread_violations: form.spread_violations }], shift_template_ids: [] })
  }
  const updateSetting = (contractId: number, values: Partial<SettingDraft>) => setForm((current) => ({ ...current, contract_settings: current.contract_settings.map((row) => row.contract_id === contractId ? { ...row, ...values } : row) }))
  const adjustSelectedSettings = (field: BulkSettingField, delta: number) => {
    if (!bulkSelectedContractIds.length) return
    setError(null)
    const result = adjustSelectedContractSettings(form.contract_settings, bulkSelectedContractIds, field, delta)
    setForm((current) => ({ ...current, contract_settings: result.settings }))
    setBulkAdjustmentNotice(result.skippedCount
      ? `${result.changedCount} Contract${result.changedCount === 1 ? '' : 's'} changed; ${result.skippedCount} left unchanged because Minimum may not exceed Maximum.`
      : null)
  }
  const openCreate = () => {
    const draft = emptyForm()
    setEditingId(null); setEditingRule(null); setForm(draft); setInitialFormSignature(formSignature(draft)); setCloseConfirmationOpen(false); setBulkSelectedContractIds([]); setBulkAdjustmentNotice(null); setError(null); setNotice(null); setModalOpen(true)
  }
  const openEdit = (rule: SharedRule) => {
    const draft: FormState = { name: rule.name, active: rule.active, period_type: rule.period_type, units: rule.units, shift_template_ids: rule.shift_templates.map((template) => template.id), spread_violations: rule.contracts.every((contract) => contract.spread_violations), contract_settings: rule.contracts.map((contract) => ({ contract_id: contract.id, enabled: contract.enabled, min_value: contract.min_value, max_value: contract.max_value, min_penalty_weight: contract.min_penalty_weight, max_penalty_weight: contract.max_penalty_weight, max_same_shifts_in_row: contract.max_same_shifts_in_row || '', max_same_shifts_in_row_penalty_weight: contract.max_same_shifts_in_row_penalty_weight || '', spread_violations: contract.spread_violations })) }
    setEditingId(rule.id)
    setEditingRule(rule)
    setForm(draft)
    setInitialFormSignature(formSignature(draft))
    setCloseConfirmationOpen(false)
    setBulkSelectedContractIds(rule.contracts.map((contract) => contract.id))
    setBulkAdjustmentNotice(null)
    setError(null); setNotice(null); setModalOpen(true)
  }
  const closeEditorWithoutSaving = () => {
    setCloseConfirmationOpen(false)
    setModalOpen(false)
    setError(null)
  }
  const requestEditorClose = () => {
    if (saving || closeConfirmationOpen) return
    if (formSignature(form) !== initialFormSignature) {
      setCloseConfirmationOpen(true)
      return
    }
    closeEditorWithoutSaving()
  }
  const copyRule = async () => {
    if (!copySource || !copyDomainId) return
    try {
      setCopying(true); setError(null)
      const response = await fetch(`${API_BASE}/shared-rules/${copySource.id}/duplicate/`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'include',
        body: JSON.stringify({ domain: Number(copyDomainId) }),
      })
      if (!response.ok) throw new Error((await apiError(response)) || 'Unable to copy Shared Rule.')
      const copied = await response.json() as SharedRule
      const destination = domainRows.find((domain) => domain.id === Number(copyDomainId))
      if (destination) setRegionFilter(String(destination.region))
      setDomainFilter(copyDomainId)
      setCopySource(null)
      openEdit(copied)
      setNotice(`Copied from ${copySource.name}. Select destination contracts and shifts to finish setup.`)
      await loadRules(view, copyDomainId, destination ? String(destination.region) : '')
    } catch (copyError) { setError(copyError instanceof Error ? copyError.message : 'Unable to copy Shared Rule.') }
    finally { setCopying(false) }
  }
  const save = async () => {
    if (form.contract_settings.length < 1) return setError('Select at least one contract first.')
    if (!form.name.trim()) return setError('Enter a Shared Rule name.')
    if (!form.shift_template_ids.length) return setError('Select at least one shift.')
    const incompatible = compatibility.filter((row) => row.eligibleCount === 0)
    if (incompatible.length) return setError(`The selected shifts contradict: ${incompatible.map((row) => row.contract.name).join(', ')}.`)
    try {
      setSaving(true); setError(null)
      const response = await fetch(editingId ? `${API_BASE}/shared-rules/${editingId}/` : `${API_BASE}/shared-rules/`, {
        method: editingId ? 'PUT' : 'POST', headers: { 'Content-Type': 'application/json' }, credentials: 'include',
        body: JSON.stringify({ domain: selectedDomain, name: form.name.trim(), active: form.active, period_type: form.period_type, units: form.units, shift_template_ids: form.shift_template_ids, contract_settings: form.contract_settings }),
      })
      if (!response.ok) throw new Error((await apiError(response)) || 'Unable to save Shared Rule.')
      setCloseConfirmationOpen(false); setModalOpen(false); setNotice(editingId ? 'Shared Rule updated.' : 'Shared Rule created.'); await loadRules()
    } catch (saveError) { setError(saveError instanceof Error ? saveError.message : 'Unable to save Shared Rule.') }
    finally { setSaving(false) }
  }
  const setActive = async (rule: SharedRule, active: boolean) => {
    if (!active) {
      const names = rule.contracts.map((contract) => contract.name)
      const confirmed = window.confirm(`Deactivate "${rule.name}"?\n\nAffected Contracts:\n${names.map((name) => `• ${name}`).join('\n')}\n\nThe rule will stop applying to every listed Contract. Acknowledge to proceed.`)
      if (!confirmed) return
    }
    const acknowledgement = active ? '' : '?acknowledge_affected_contracts=true'
    const response = await fetch(`${API_BASE}/shared-rules/${rule.id}/${acknowledgement}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, credentials: 'include', body: JSON.stringify({ active }) })
    if (!response.ok) return setError((await apiError(response)) || 'Unable to update Shared Rule.')
    setNotice(active ? `${rule.name} reactivated.` : `${rule.name} deactivated.`); await loadRules()
  }
  const deleteRule = async (rule: SharedRule) => {
    const names = rule.contracts.map((contract) => contract.name).join(', ')
    if (!window.confirm(`Delete "${rule.name}"?\n\nIt will be removed from: ${names}.\n\nThis cannot be undone.`)) return
    const response = await fetch(`${API_BASE}/shared-rules/${rule.id}/?acknowledge_affected_contracts=true`, { method: 'DELETE', credentials: 'include' })
    if (!response.ok) return setError((await apiError(response)) || 'Unable to delete Shared Rule.')
    setNotice(`Deleted ${rule.name}.`); await loadRules()
  }

  return <div className="facilities-view-card">
    <div className="contract-page-tabs" role="tablist"><button type="button" onClick={onShowContracts}>Contracts</button><button type="button" onClick={onShowSharedRules}>Shared Rules</button><button type="button" className="active" aria-selected="true">Custom Shared Rules</button><button type="button" onClick={onShowUserOverrides}>User Overrides</button></div>
    <div className="facilities-header contracts-header"><div><h2>Custom Shared Rules</h2><p className="section-help">Named shift rules used across multiple contracts.</p></div><div className="contracts-toolbar">
      <div className="shared-rule-status-filter" role="radiogroup" aria-label="Shared Rule status"><label><input type="radio" checked={view === 'active'} onChange={() => setView('active')} /> Active</label><label><input type="radio" checked={view === 'inactive'} onChange={() => setView('inactive')} /> Inactive</label></div>
      {regions.length > 1 ? <label className="facility-field contracts-domain-filter"><span>Region</span><select value={regionFilter} onChange={(event) => { setRegionFilter(event.target.value); setDomainFilter('') }}>{regions.map(([id, name]) => <option key={id} value={id}>{name}</option>)}</select></label> : <div className="context-static-field contracts-domain-filter"><span>Region</span><strong>{regions[0]?.[1] ?? '—'}</strong></div>}
      {domains.length > 1 ? <label className="facility-field contracts-domain-filter"><span>Domain</span><select value={domainFilter} onChange={(event) => setDomainFilter(event.target.value)}><option value="">All domains</option>{domains.map(([id, row]) => <option key={id} value={id}>{row.name}</option>)}</select></label> : <div className="context-static-field contracts-domain-filter"><span>Domain</span><strong>{domains[0]?.[1].name ?? '—'}</strong></div>}
      <button type="button" className="primary-action" onClick={openCreate}>Add Custom Shared Rule</button>
    </div></div>
    {error && <div className="facilities-error">{error}</div>}{notice && <div className="contract-saved-banner">{notice}</div>}
    {loading ? <div className="scheduler-loading">Loading Shared Rules...</div> : <div className="scheduler-table-wrap"><table className="scheduler-table"><thead><tr><th>Rule</th>{regions.length > 1 && <th>Region</th>}<th>Domain</th><th>Period</th><th>Contracts using rule</th><th>Actions</th></tr></thead><tbody>{rules.map((rule) => <tr key={rule.id}>
      <td><strong>{rule.name}</strong>{rule.setup_required && <div className="table-subtext">Setup needed</div>}<div className="table-subtext">{rule.shift_templates.map((row) => row.name).join(', ')}</div></td>{regions.length > 1 && <td>{rule.region_name}</td>}<td>{rule.domain_name}</td><td>{rule.period_type === 'SCHEDULE_BLOCK' ? 'Schedule Block' : rule.period_type === 'MONTH' ? 'Month' : 'Rolling 7 days'} · {rule.units === 'HOURS' ? 'Hours' : 'Shifts'}</td>
      <td><div className="shared-rule-contract-chips">{rule.contracts.map((contract) => <span key={contract.id}>{contract.name}</span>)}</div></td><td><div className="facility-actions"><button type="button" onClick={() => openEdit(rule)}>Edit</button><button type="button" onClick={() => { setCopySource(rule); setCopyRegionId(String(rule.region)); setCopyDomainId(String(rule.domain)) }}>Copy</button><button type="button" onClick={() => setActive(rule, !rule.active)}>{rule.active ? 'Deactivate' : 'Reactivate'}</button><button type="button" className="danger" onClick={() => deleteRule(rule)}>Delete</button></div></td>
    </tr>)}</tbody></table>{!rules.length && <div className="empty-state">No {view} Shared Rules</div>}</div>}

    {copySource && <div className="shift-modal-overlay" onClick={() => setCopySource(null)}><div className="shift-modal" onClick={(event) => event.stopPropagation()}>
      <div className="shift-modal-header"><h2>Copy Shared Rule</h2></div><div className="shift-modal-body">
        <div className="request-existing-note">Copying <strong>{copySource.name}</strong> as a reference. Destination contracts and shifts are selected during setup.</div>
        <label className="facility-field"><span>Destination Region</span><select value={copyRegionId} onChange={(event) => { const nextRegion = event.target.value; setCopyRegionId(nextRegion); setCopyDomainId(String(domainRows.find((domain) => String(domain.region) === nextRegion)?.id ?? '')) }}>{regions.map(([id, name]) => <option key={id} value={id}>{name}</option>)}</select></label>
        <label className="facility-field"><span>Destination Domain</span><select value={copyDomainId} onChange={(event) => setCopyDomainId(event.target.value)}>{domainRows.filter((domain) => String(domain.region) === copyRegionId).map((domain) => <option key={domain.id} value={domain.id}>{domain.name}</option>)}</select></label>
      </div><div className="shift-modal-actions"><button type="button" className="secondary" onClick={() => setCopySource(null)}>Cancel</button><button type="button" disabled={!copyDomainId || copying} onClick={copyRule}>{copying ? 'Copying...' : 'Copy Shared Rule'}</button></div>
    </div></div>}

    {modalOpen && <div className="shift-modal-overlay contract-modal-overlay" onClick={requestEditorClose}><div className="shift-modal schedule-block-modal shared-rule-modal" onClick={(event) => event.stopPropagation()}>
      <div className="shift-modal-header"><h2>{editingId ? 'Edit Shared Rule' : 'Add Shared Rule'}</h2></div>{error && <div className="facilities-error">{error}</div>}
      {editingId && (editingRule?.setup_required || form.contract_settings.length < 1) && <div className="contract-setup-banner">Setup required. Select at least one destination Contract and one or more destination shifts before saving this Shared Rule.</div>}
      {editingId && (editingRule?.reference_shift_templates?.length || editingRule?.reference_contract_settings?.length) ? <section className="shared-rule-step"><h3>Source reference</h3><p className="section-help">Source shifts: {editingRule?.reference_shift_templates?.join(', ') || 'None'}</p>{editingRule?.reference_contract_settings?.map((row) => <div key={row.contract_name} className="request-existing-note"><strong>{row.contract_name}</strong>: min {row.min_value ?? 'none'}, max {row.max_value ?? 'none'}, penalties {row.min_penalty_weight ?? 0}/{row.max_penalty_weight ?? 0}{row.max_same_shifts_in_row ? `, same-shift maximum ${row.max_same_shifts_in_row} at penalty ${row.max_same_shifts_in_row_penalty_weight ?? 0}` : ''}</div>)}</section> : null}
      <section className="shared-rule-step"><h3>1. Select contracts</h3><p className="section-help">Select one or more Contracts that will use this rule. Additional Contracts can be added later.</p><div className="shared-rule-contract-grid">{contracts.filter((contract) => contract.active && (!editingRule || contract.domain === editingRule.domain)).map((contract) => {
        const selected = form.contract_settings.some((row) => row.contract_id === contract.id); const disabled = Boolean(selectedDomain && selectedDomain !== contract.domain)
        return <label key={contract.id} className={disabled ? 'disabled' : ''}><input type="checkbox" checked={selected} disabled={disabled} onChange={() => toggleContract(contract)} /><span><strong>{contract.name}</strong><small>{contract.region_name} / {contract.domain_name}</small></span></label>
      })}</div></section>
      <section className="shared-rule-step"><h3>2. Define the shared rule</h3><div className="shared-rule-definition-grid">
        <label className="facility-field"><span>Rule name</span><input value={form.name} disabled={selectedContracts.length < 1} onChange={(event) => setForm((current) => ({ ...current, name: event.target.value }))} /></label>
        <label className="facility-field"><span>Period</span><select value={form.period_type} disabled={selectedContracts.length < 1} onChange={(event) => setForm((current) => ({ ...current, period_type: event.target.value as FormState['period_type'] }))}><option value="WEEK">Rolling 7 days</option><option value="MONTH">Month</option><option value="SCHEDULE_BLOCK">Schedule Block</option></select></label>
        <label className="facility-field"><span>Units</span><select value={form.units} disabled={selectedContracts.length < 1} onChange={(event) => setForm((current) => ({ ...current, units: event.target.value as FormState['units'] }))}><option value="SHIFTS">Shifts</option><option value="HOURS">Hours</option></select></label>
        <p className="section-help">Spread violations can be set independently for each participating contract below.</p>
      </div><div className="shared-rule-template-grid">{availableTemplates.map((template) => <label key={template.id}><input type="checkbox" checked={form.shift_template_ids.includes(template.id)} onChange={(event) => setForm((current) => ({ ...current, shift_template_ids: event.target.checked ? [...current.shift_template_ids, template.id] : current.shift_template_ids.filter((id) => id !== template.id) }))} /><span><strong>{template.name}</strong><small>{template.facility_name}</small></span></label>)}</div>
      {form.shift_template_ids.length > 0 && <div className="shared-rule-compatibility">{compatibility.map((row) => <div key={row.contract.id} className={row.eligibleCount ? (row.eligibleCount === row.totalCount ? 'compatible' : 'partial') : 'incompatible'}><strong>{row.contract.name}</strong><span>{row.eligibleCount === 0 ? 'Incompatible' : row.eligibleCount === row.totalCount ? 'Compatible' : `Compatible with ${row.eligibleCount} of ${row.totalCount} shifts`}</span></div>)}</div>}</section>
      {selectedContracts.length >= 1 && <section className="shared-rule-step"><div className="shared-rule-limit-heading"><h3>3. Contract limits</h3><div className="shared-rule-selection-actions"><button type="button" onClick={() => setBulkSelectedContractIds(form.contract_settings.map((setting) => setting.contract_id))}>Select All</button><button type="button" onClick={() => setBulkSelectedContractIds([])}>Deselect All</button></div></div><div className="shared-rule-bulk-controls" aria-label="Adjust selected Contract limits"><div><span>Minimum</span><button type="button" disabled={!bulkSelectedContractIds.length} onClick={() => adjustSelectedSettings('min_value', -1)} aria-label="Decrease selected minimums by 1">−1</button><button type="button" disabled={!bulkSelectedContractIds.length} onClick={() => adjustSelectedSettings('min_value', 1)} aria-label="Increase selected minimums by 1">+1</button></div><div><span>Maximum</span><button type="button" disabled={!bulkSelectedContractIds.length} onClick={() => adjustSelectedSettings('max_value', -1)} aria-label="Decrease selected maximums by 1">−1</button><button type="button" disabled={!bulkSelectedContractIds.length} onClick={() => adjustSelectedSettings('max_value', 1)} aria-label="Increase selected maximums by 1">+1</button></div><div><span>Minimum penalty</span><button type="button" disabled={!bulkSelectedContractIds.length} onClick={() => adjustSelectedSettings('min_penalty_weight', -1000)} aria-label="Decrease selected minimum penalties by 1,000">−1,000</button><button type="button" disabled={!bulkSelectedContractIds.length} onClick={() => adjustSelectedSettings('min_penalty_weight', 1000)} aria-label="Increase selected minimum penalties by 1,000">+1,000</button></div><div><span>Maximum penalty</span><button type="button" disabled={!bulkSelectedContractIds.length} onClick={() => adjustSelectedSettings('max_penalty_weight', -1000)} aria-label="Decrease selected maximum penalties by 1,000">−1,000</button><button type="button" disabled={!bulkSelectedContractIds.length} onClick={() => adjustSelectedSettings('max_penalty_weight', 1000)} aria-label="Increase selected maximum penalties by 1,000">+1,000</button></div></div>{bulkAdjustmentNotice && <div className="shared-rule-bulk-notice" role="status">{bulkAdjustmentNotice}</div>}<div className="shared-rule-limit-list">{form.contract_settings.map((setting) => {
        const contract = contracts.find((row) => row.id === setting.contract_id)
        const bulkSelected = bulkSelectedContractIds.includes(setting.contract_id)
        return <div key={setting.contract_id} className={`shared-rule-limit-card${bulkSelected ? ' bulk-selected' : ''}`}><label className="shared-rule-limit-contract-select"><input type="checkbox" checked={bulkSelected} onChange={(event) => setBulkSelectedContractIds((selected) => event.target.checked ? [...selected, setting.contract_id] : selected.filter((id) => id !== setting.contract_id))} /><strong>{contract?.name}</strong></label><div className="shared-rule-contract-limits"><div className="contract-value-penalty-columns"><div className="contract-minmax-stack"><label className="facility-field"><span>Minimum</span><input type="number" min="0" step="1" value={setting.min_value} onChange={(event) => updateSetting(setting.contract_id, { min_value: event.target.value })} /></label><label className="facility-field"><span>Maximum</span><input type="number" min="0" step="1" value={setting.max_value} onChange={(event) => updateSetting(setting.contract_id, { max_value: event.target.value })} /></label></div><div className="contract-minmax-stack"><label className="facility-field"><span>Minimum penalty</span><input type="number" min="0" step="1" value={setting.min_penalty_weight} onChange={(event) => updateSetting(setting.contract_id, { min_penalty_weight: event.target.value })} /></label><label className="facility-field"><span>Maximum penalty</span><input type="number" min="0" step="1" value={setting.max_penalty_weight} onChange={(event) => updateSetting(setting.contract_id, { max_penalty_weight: event.target.value })} /></label></div></div><div className="shared-rule-optional-streak"><div className="shared-rule-optional-heading"><strong>Same shifts in a row</strong><span>Optional</span></div><div className="contract-value-penalty-row"><label className="facility-field"><span>Maximum</span><input type="number" min="1" step="1" value={setting.max_same_shifts_in_row} onChange={(event) => updateSetting(setting.contract_id, { max_same_shifts_in_row: event.target.value })} /></label><label className="facility-field"><span>Maximum penalty</span><input type="number" min="0" step="1" value={setting.max_same_shifts_in_row_penalty_weight} onChange={(event) => updateSetting(setting.contract_id, { max_same_shifts_in_row_penalty_weight: event.target.value })} /></label></div></div><label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={setting.spread_violations} onChange={(event) => updateSetting(setting.contract_id, { spread_violations: event.target.checked })} /></label></div></div>
      })}</div></section>}
      <div className="shift-modal-actions"><button type="button" onClick={requestEditorClose}>Cancel</button><button type="button" className="primary-action" disabled={saving} onClick={save}>{saving ? 'Saving...' : 'Save Shared Rule'}</button></div>
    </div></div>}
    {closeConfirmationOpen && <div className="shift-modal-overlay shared-rule-close-confirmation-overlay"><div className="shift-modal shared-rule-close-confirmation" role="dialog" aria-modal="true" aria-labelledby="shared-rule-unsaved-title" onClick={(event) => event.stopPropagation()}>
      <div className="shift-modal-header"><h2 id="shared-rule-unsaved-title">Unsaved Shared Rule changes</h2></div>
      <div className="shift-modal-body"><p>You have unsaved changes. Save them before closing?</p></div>
      <div className="shift-modal-actions"><button type="button" className="danger" onClick={closeEditorWithoutSaving}>Close without saving</button><button type="button" className="secondary" onClick={() => setCloseConfirmationOpen(false)}>Cancel</button><button type="button" className="primary-action" onClick={() => { setCloseConfirmationOpen(false); void save() }}>Save changes</button></div>
    </div></div>}
  </div>
}
