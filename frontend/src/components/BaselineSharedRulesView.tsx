import { Fragment, useEffect, useMemo, useState, type CSSProperties } from 'react'
import { API_BASE } from '../api'
import { readSessionString, writeSessionSelection } from '../utils/sessionSelection'

type Domain = { id: number; name: string; region: number; region_name: string }
type Facility = { id: number; name: string; region: number; color?: string }
type PeriodRule = Record<string, unknown> & { id?: string; period_type?: string; units?: string }
type FacilityRule = Record<string, unknown> & { facility_id: number; period_rules?: PeriodRule[] }
type Contract = {
  id: number; name: string; domain: number; domain_name: string; region: number; region_name: string; active: boolean
  facility_ids: number[]
  facility_settings: { rules?: FacilityRule[] }
  workload_settings: Record<string, unknown> & { period_rules?: PeriodRule[] }
  shift_settings: { rules?: Array<Record<string, unknown> & { id?: string; label?: string; period_rules?: PeriodRule[] }> }
  night_settings: Record<string, unknown> & { period_rules?: PeriodRule[] }
  weekend_settings: Record<string, unknown> & { period_rules?: PeriodRule[] }
  request_settings: Record<string, unknown>
  request_penalty_shared_fields: RequestPenaltyField[]
}
type Family = 'workload' | 'facilities' | 'shifts' | 'nights' | 'weekends' | 'requests'
type RequestPenaltyField = 'weight_fixed' | 'weight_high' | 'weight_medium' | 'weight_low'
type RuleField = {
  key: string
  label: string
  kind?: 'number' | 'checkbox'
  startsGroup?: boolean
  width?: 'wide'
}
type RuleRow = { contractId: number; contractName: string; path: Array<string | number>; value: Record<string, unknown> }
type FacilityRuleRow = RuleRow & { facilityId: number; facilityName: string }

const families: Array<{ id: Family; label: string }> = [
  { id: 'workload', label: 'Workload' }, { id: 'facilities', label: 'Facilities' },
  { id: 'shifts', label: 'Shifts' }, { id: 'nights', label: 'Nights' },
  { id: 'weekends', label: 'Weekends' }, { id: 'requests', label: 'Requests' },
]
const periodLabel = (value: unknown) => value === 'SCHEDULE_BLOCK' ? 'Schedule Block' : value === 'MONTH' ? 'Month' : value === 'WEEK' ? 'Rolling 7 days' : String(value || 'Rule')
const unitsLabel = (value: unknown) => value === 'HOURS' ? 'Hours' : value === 'SHIFTS' ? 'Shifts' : ''
const clone = <T,>(value: T): T => JSON.parse(JSON.stringify(value))

function isConfiguredContractShiftRule(rule: Record<string, unknown> & { period_rules?: PeriodRule[] }) {
  const shiftTemplateIds = Array.isArray(rule.shift_template_ids) ? rule.shift_template_ids : []
  if (!shiftTemplateIds.length) return false

  const configuredLimit = (rule.period_rules || []).some((periodRule) => (
    ['min_value', 'max_value'].some((key) => String(periodRule[key] ?? '').trim() !== '')
  ))
  return configuredLimit || String(rule.max_same_shifts_in_row ?? '').trim() !== ''
}

async function errorMessage(response: Response) {
  try { const body = await response.json(); return body.detail || Object.values(body)[0] || '' } catch { return '' }
}

function getAtPath(source: unknown, path: Array<string | number>): unknown {
  return path.reduce<unknown>((current, key) => current && typeof current === 'object' ? (current as Record<string | number, unknown>)[key] : undefined, source)
}

function setAtPath(source: Contract, path: Array<string | number>, nextValue: unknown): Contract {
  const result = clone(source)
  let cursor: unknown = result
  path.slice(0, -1).forEach((key) => { cursor = (cursor as Record<string | number, unknown>)[key] })
  ;(cursor as Record<string | number, unknown>)[path[path.length - 1]] = nextValue
  return result
}

function CompactFields({ row, fields, onChange }: { row: RuleRow; fields: RuleField[]; onChange: (path: Array<string | number>, value: unknown) => void }) {
  return <div className="baseline-rule-fields">{fields.map((field, index) => {
    const startsMaximumGroup = field.key.startsWith('max_') && !fields[index - 1]?.key.startsWith('max_')
    const className = [
      'baseline-rule-field',
      startsMaximumGroup || field.startsGroup ? 'starts-rule-group' : '',
      field.width === 'wide' ? 'wide' : '',
    ].filter(Boolean).join(' ')
    return <Fragment key={field.key}>
      {field.kind === 'checkbox'
        ? <label className={`${className} baseline-rule-check`}><input type="checkbox" checked={Boolean(row.value[field.key])} onChange={(event) => onChange([...row.path, field.key], event.target.checked)} /><span>{field.label}</span></label>
        : <label className={className}><span>{field.label}</span><input type="number" min="0" inputMode="numeric" value={String(row.value[field.key] ?? '')} onChange={(event) => onChange([...row.path, field.key], event.target.value)} /></label>}
    </Fragment>
  })}</div>
}

function RuleGroup({ title, rows, fields, onChange }: { title: string; rows: RuleRow[]; fields: RuleField[]; onChange: (contractId: number, path: Array<string | number>, value: unknown) => void }) {
  const dense = fields.length > 6
  const rowIds = useMemo(() => Array.from(new Set(rows.map((row) => row.contractId))), [rows])
  const rowIdKey = rowIds.join(',')
  const [selectedContractIds, setSelectedContractIds] = useState<number[]>(rowIds)
  useEffect(() => setSelectedContractIds(rowIds), [rowIdKey])
  if (!rows.length) return null
  const numericFields = fields.filter((field) => field.kind !== 'checkbox')
  const pairedField: Record<string, string> = {
    min_value: 'max_value', max_value: 'min_value',
    min_shifts: 'max_shifts', max_shifts: 'min_shifts',
    min_volume: 'max_volume', max_volume: 'min_volume',
    min_consecutive_night_shifts: 'max_consecutive_night_shifts',
    max_consecutive_night_shifts: 'min_consecutive_night_shifts',
  }
  const adjustSelected = (field: RuleField, delta: number) => {
    rows.filter((row) => selectedContractIds.includes(row.contractId)).forEach((row) => {
      const raw = row.value[field.key]
      if (raw === '' || raw === null || raw === undefined) return
      const current = Number(raw)
      if (!Number.isFinite(current)) return
      const next = Math.max(0, current + delta)
      const pairedKey = pairedField[field.key]
      const pairedRaw = pairedKey ? row.value[pairedKey] : undefined
      const paired = pairedRaw === '' || pairedRaw === null || pairedRaw === undefined ? null : Number(pairedRaw)
      if (paired !== null && Number.isFinite(paired)) {
        if (field.key.startsWith('min_') && next > paired) return
        if (field.key.startsWith('max_') && next < paired) return
      }
      onChange(row.contractId, [...row.path, field.key], String(next))
    })
  }
  return <section className={`baseline-rule-group${dense ? ' dense' : ''}`}>
    <div className="baseline-rule-bulk-controls"><div className="baseline-rule-bulk-heading"><h3>{title}</h3><small>{selectedContractIds.length} of {rowIds.length} Contracts selected</small><div><button type="button" onClick={() => setSelectedContractIds(rowIds)}>Select All</button><button type="button" onClick={() => setSelectedContractIds([])}>Clear All</button></div></div><div className="baseline-rule-bulk-controls-inner">{numericFields.map((field, index) => {
      const step = field.key.includes('penalty') ? 1000 : 1
      const startsMaximumGroup = field.key.startsWith('max_') && !numericFields[index - 1]?.key.startsWith('max_')
      const className = [
        'baseline-rule-bulk-control',
        startsMaximumGroup || field.startsGroup ? 'starts-rule-group' : '',
        field.width === 'wide' ? 'wide' : '',
      ].filter(Boolean).join(' ')
      return <Fragment key={field.key}>
        <div className={className}><span>{field.label}{step === 1000 ? ' · ±1k' : ''}</span><button type="button" disabled={!selectedContractIds.length} onClick={() => adjustSelected(field, -step)}>−</button><button type="button" disabled={!selectedContractIds.length} onClick={() => adjustSelected(field, step)}>+</button></div>
      </Fragment>
    })}</div></div>
    <div className="baseline-rule-rows">{rows.map((row, index) => { const selected = selectedContractIds.includes(row.contractId); return <div className={`baseline-rule-row${selected ? ' selected' : ''}`} key={`${row.contractId}-${index}`}><input type="checkbox" checked={selected} aria-label={`Select ${row.contractName}`} onChange={(event) => setSelectedContractIds((ids) => event.target.checked ? Array.from(new Set([...ids, row.contractId])) : ids.filter((id) => id !== row.contractId))} /><strong>{row.contractName}</strong><CompactFields row={row} fields={fields} onChange={(path, value) => onChange(row.contractId, path, value)} /></div> })}</div>
  </section>
}

export default function BaselineSharedRulesView({ onShowContracts, onShowCustomSharedRules, onShowUserOverrides }: {
  onShowContracts: () => void; onShowCustomSharedRules: () => void; onShowUserOverrides: () => void
}) {
  const [domains, setDomains] = useState<Domain[]>([])
  const [facilities, setFacilities] = useState<Facility[]>([])
  const [contracts, setContracts] = useState<Contract[]>([])
  const [drafts, setDrafts] = useState<Contract[]>([])
  const [region, setRegion] = useState(() => readSessionString('atlas.contracts.region'))
  const [domain, setDomain] = useState(() => readSessionString('atlas.contracts.domain'))
  const [family, setFamily] = useState<Family>('workload')
  const [dirtyIds, setDirtyIds] = useState<number[]>([])
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [selectedRequestContractIds, setSelectedRequestContractIds] = useState<number[]>([])

  useEffect(() => { (async () => {
    try {
      setLoading(true)
      const [domainResponse, facilityResponse] = await Promise.all([
        fetch(`${API_BASE}/domains/?active=true&permission=manage_build_workspace`, { credentials: 'include' }),
        fetch(`${API_BASE}/facilities/?active=true`, { credentials: 'include' }),
      ])
      if (!domainResponse.ok || !facilityResponse.ok) throw new Error('Unable to load Shared Rules options.')
      const domainRows = await domainResponse.json() as Domain[]
      setDomains(domainRows)
      setFacilities(await facilityResponse.json())
      const validRegion = domainRows.some((row) => String(row.region) === region) ? region : String(domainRows[0]?.region ?? '')
      const regionDomains = domainRows.filter((row) => String(row.region) === validRegion)
      const validDomain = regionDomains.some((row) => String(row.id) === domain) ? domain : String(regionDomains[0]?.id ?? '')
      setRegion(validRegion); setDomain(validDomain)
    } catch (loadError) { setError(loadError instanceof Error ? loadError.message : 'Unable to load Shared Rules.') }
    finally { setLoading(false) }
  })() }, [])

  useEffect(() => {
    if (!domain) return
    setLoading(true); setError(null)
    fetch(`${API_BASE}/contracts/?domain=${domain}`, { credentials: 'include' }).then(async (response) => {
      if (!response.ok) throw new Error((await errorMessage(response)) || 'Unable to load Contracts.')
      const rows = (await response.json() as Contract[]).filter((row) => row.active).sort((a, b) => a.name.localeCompare(b.name))
      setContracts(rows); setDrafts(clone(rows)); setDirtyIds([]); setSelectedRequestContractIds(rows.map((row) => row.id))
    }).catch((loadError) => setError(loadError.message)).finally(() => setLoading(false))
  }, [domain])
  useEffect(() => writeSessionSelection('atlas.contracts.region', region), [region])
  useEffect(() => writeSessionSelection('atlas.contracts.domain', domain), [domain])

  const regions = useMemo(() => Array.from(new Map(domains.map((row) => [row.region, row.region_name])).entries()), [domains])
  const domainOptions = useMemo(() => domains.filter((row) => !region || String(row.region) === region).sort((a, b) => a.name.localeCompare(b.name)), [domains, region])
  const visibleFacilities = useMemo(() => facilities.filter((row) => !region || String(row.region) === region).sort((a, b) => a.name.localeCompare(b.name)), [facilities, region])
  const markChanged = (contractId: number, next: Contract) => { setDrafts((rows) => rows.map((row) => row.id === contractId ? next : row)); setDirtyIds((ids) => ids.includes(contractId) ? ids : [...ids, contractId]); setNotice(null) }
  const updatePath = (contractId: number, path: Array<string | number>, value: unknown) => {
    const current = drafts.find((row) => row.id === contractId); if (current) markChanged(contractId, setAtPath(current, path, value))
  }
  const toggleFacility = (contractId: number, facilityId: number) => {
    const current = drafts.find((row) => row.id === contractId); if (!current) return
    const wasSelected = current.facility_ids.includes(facilityId)
    const ids = wasSelected ? current.facility_ids.filter((id) => id !== facilityId) : [...current.facility_ids, facilityId]
    const rules = current.facility_settings?.rules || []
    const nextRules = wasSelected
      ? rules.filter((rule) => Number(rule.facility_id) !== facilityId)
      : rules.some((rule) => Number(rule.facility_id) === facilityId)
        ? rules
        : [...rules, { facility_id: facilityId, period_rules: [] }]
    markChanged(contractId, { ...current, facility_ids: ids, facility_settings: { ...current.facility_settings, rules: nextRules } })
  }
  const updateRequestValue = (contractId: number, key: string, value: unknown) => {
    const current = drafts.find((row) => row.id === contractId); if (!current) return
    let next = setAtPath(current, ['request_settings', key], value)
    if (key.startsWith('weight_')) {
      next = { ...next, request_penalty_shared_fields: (next.request_penalty_shared_fields || []).filter((field) => field !== key) }
    }
    markChanged(contractId, next)
  }
  const adjustSelectedRequestValues = (key: string, delta: number) => {
    selectedRequestContractIds.forEach((contractId) => {
      const current = drafts.find((row) => row.id === contractId); if (!current) return
      const raw = current.request_settings[key]
      if (raw === '' || raw === null || raw === undefined) return
      const parsed = Number(raw)
      if (!Number.isFinite(parsed)) return
      updateRequestValue(contractId, key, String(Math.max(0, parsed + delta)))
    })
  }
  const reset = () => { setDrafts(clone(contracts)); setDirtyIds([]); setNotice(null); setError(null) }
  const save = async () => {
    if (!dirtyIds.length) return
    try {
      setSaving(true); setError(null)
      const changed = drafts.filter((row) => dirtyIds.includes(row.id)).map((row) => ({ id: row.id, facility_ids: row.facility_ids, facility_settings: row.facility_settings, workload_settings: row.workload_settings, shift_settings: row.shift_settings, night_settings: row.night_settings, weekend_settings: row.weekend_settings, request_settings: row.request_settings, request_penalty_shared_fields: row.request_penalty_shared_fields }))
      const response = await fetch(`${API_BASE}/contract-baseline-rules/`, { method: 'PATCH', credentials: 'include', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ domain: Number(domain), contracts: changed }) })
      if (!response.ok) throw new Error((await errorMessage(response)) || 'Unable to save Shared Rules.')
      const saved = await response.json() as Contract[]
      const rows = [...drafts].map((row) => saved.find((item) => item.id === row.id) || row)
      setContracts(clone(rows)); setDrafts(clone(rows)); setDirtyIds([]); setNotice('Shared Rules saved.')
    } catch (saveError) { setError(saveError instanceof Error ? saveError.message : 'Unable to save Shared Rules.') }
    finally { setSaving(false) }
  }

  const periodRows = (settings: 'workload_settings' | 'night_settings' | 'weekend_settings') => drafts.flatMap((contract) => ((contract[settings].period_rules || []) as PeriodRule[]).map((value, index) => ({ contractId: contract.id, contractName: contract.name, path: [settings, 'period_rules', index], value })))
  const groupedPeriods = (settings: 'workload_settings' | 'night_settings' | 'weekend_settings') => Array.from(new Map(periodRows(settings).map((row) => [`${row.value.period_type}-${row.value.units || ''}`, [] as RuleRow[]])).entries()).map(([key]) => ({ key, rows: periodRows(settings).filter((row) => `${row.value.period_type}-${row.value.units || ''}` === key) }))
  const scalarRows = (settings: 'workload_settings' | 'night_settings' | 'weekend_settings' | 'request_settings') => drafts.map((contract) => ({ contractId: contract.id, contractName: contract.name, path: [settings], value: contract[settings] as Record<string, unknown> }))
  const facilityPeriodRows = drafts.flatMap((contract) => ((contract.facility_settings?.rules || []) as FacilityRule[]).flatMap((facilityRule, facilityRuleIndex) => {
    const facilityId = Number(facilityRule.facility_id)
    const facilityName = visibleFacilities.find((facility) => facility.id === facilityId)?.name || `Facility ${facilityId}`
    return (facilityRule.period_rules || []).map((value, periodRuleIndex): FacilityRuleRow => ({
      contractId: contract.id,
      contractName: contract.name,
      path: ['facility_settings', 'rules', facilityRuleIndex, 'period_rules', periodRuleIndex],
      value,
      facilityId,
      facilityName,
    }))
  }))
  const groupedFacilityPeriods = Array.from(new Map(facilityPeriodRows.map((row) => [`${row.facilityId}-${row.value.period_type}-${row.value.units || ''}`, [] as FacilityRuleRow[]])).entries()).map(([key]) => ({
    key,
    rows: facilityPeriodRows.filter((row) => `${row.facilityId}-${row.value.period_type}-${row.value.units || ''}` === key),
  }))
  const workloadFields: RuleField[] = [{ key: 'min_value', label: 'Min' }, { key: 'min_penalty_weight', label: 'Penalty' }, { key: 'max_value', label: 'Max' }, { key: 'max_penalty_weight', label: 'Penalty' }, { key: 'spread_violations', label: 'Spread', kind: 'checkbox' }]
  const nightFields: RuleField[] = [{ key: 'min_shifts', label: 'Min' }, { key: 'min_penalty_weight', label: 'Penalty' }, { key: 'max_shifts', label: 'Max' }, { key: 'max_penalty_weight', label: 'Penalty' }, { key: 'spread_violations', label: 'Spread', kind: 'checkbox' }]
  const weekendFields: RuleField[] = [{ key: 'min_volume', label: 'Min' }, { key: 'min_penalty_weight', label: 'Penalty' }, { key: 'max_volume', label: 'Max' }, { key: 'max_penalty_weight', label: 'Penalty' }, { key: 'spread_violations', label: 'Spread', kind: 'checkbox' }]

  return <div className="facilities-view-card baseline-shared-rules-view">
    <div className="contract-page-tabs" role="tablist"><button type="button" onClick={onShowContracts}>Contracts</button><button type="button" className="active">Shared Rules</button><button type="button" onClick={onShowCustomSharedRules}>Custom Shared Rules</button><button type="button" onClick={onShowUserOverrides}>User Overrides</button></div>
    <div className="facilities-header contracts-header"><div><h2>Shared Rules</h2><p className="section-help">Baseline Contract rules grouped for compact review and editing.</p></div><div className="contracts-toolbar">
      {regions.length > 1 && <label className="facility-field contracts-domain-filter"><span>Region</span><select value={region} onChange={(event) => { const value = event.target.value; setRegion(value); setDomain(String(domains.find((row) => String(row.region) === value)?.id || '')) }}>{regions.map(([id, name]) => <option key={id} value={id}>{name}</option>)}</select></label>}
      <label className="facility-field contracts-domain-filter"><span>Domain</span><select value={domain} onChange={(event) => setDomain(event.target.value)}>{domainOptions.map((row) => <option key={row.id} value={row.id}>{row.name}</option>)}</select></label>
      <button type="button" onClick={reset} disabled={!dirtyIds.length || saving}>Discard</button><button type="button" className="primary-action" onClick={save} disabled={!dirtyIds.length || saving}>{saving ? 'Saving...' : `Save Shared Rules${dirtyIds.length ? ` (${dirtyIds.length})` : ''}`}</button>
    </div></div>
    {error && <div className="facilities-error">{String(error)}</div>}{notice && <div className="contract-saved-banner">{notice}</div>}
    <div className="baseline-family-tabs" role="tablist">{families.map((item) => <button type="button" key={item.id} className={family === item.id ? 'active' : ''} onClick={() => setFamily(item.id)}>{item.label}</button>)}</div>
    {loading ? <div className="scheduler-loading">Loading Shared Rules...</div> : <div className="baseline-rule-content">
      {family === 'facilities' && <>
        <section className="baseline-facility-matrix"><div className="baseline-facility-heading"><strong>Contract</strong><span>Eligible facilities</span></div>{drafts.map((contract) => <div className="baseline-facility-row" key={contract.id}><strong>{contract.name}</strong><div className="baseline-facility-bubbles">{visibleFacilities.map((facility) => { const active = contract.facility_ids.includes(facility.id); return <button type="button" key={facility.id} className={active ? 'active' : ''} style={{ '--facility-color': facility.color || '#4f46e5' } as CSSProperties} onClick={() => toggleFacility(contract.id, facility.id)} aria-pressed={active}>{facility.name}</button> })}</div></div>)}</section>
        {groupedFacilityPeriods.map((group) => <RuleGroup key={group.key} title={`${group.rows[0].facilityName} · ${periodLabel(group.rows[0].value.period_type)} · ${unitsLabel(group.rows[0].value.units)}`} rows={group.rows} fields={workloadFields} onChange={updatePath} />)}
        {!groupedFacilityPeriods.length && <div className="empty-state">There are no Facility minimum or maximum rules configured. Add one inside an individual Contract.</div>}
      </>}
      {family === 'workload' && <>{groupedPeriods('workload_settings').map((group) => <RuleGroup key={group.key} title={`${periodLabel(group.rows[0].value.period_type)} · ${unitsLabel(group.rows[0].value.units)}`} rows={group.rows} fields={workloadFields} onChange={updatePath} />)}<RuleGroup title="Additional Workload Rules" rows={scalarRows('workload_settings')} fields={[{ key: 'min_time_off_hours', label: 'Min rest hrs', width: 'wide' }, { key: 'min_time_off_penalty_weight', label: 'Penalty', width: 'wide' }, { key: 'max_days_in_row', label: 'Max days in row', startsGroup: true, width: 'wide' }, { key: 'max_days_in_row_penalty_weight', label: 'Penalty', width: 'wide' }, { key: 'max_same_shifts_in_row', label: 'Same shift max', startsGroup: true, width: 'wide' }, { key: 'max_same_shifts_in_row_penalty_weight', label: 'Penalty', width: 'wide' }]} onChange={updatePath} /></>}
      {family === 'nights' && <>{groupedPeriods('night_settings').map((group) => <RuleGroup key={group.key} title={`${periodLabel(group.rows[0].value.period_type)} · Night shifts`} rows={group.rows} fields={nightFields} onChange={updatePath} />)}<RuleGroup title="Night Streak and Recovery" rows={scalarRows('night_settings')} fields={[
        { key: 'min_consecutive_night_shifts', label: 'Min streak' },
        { key: 'min_consecutive_night_shifts_penalty_weight', label: 'Penalty' },
        { key: 'max_consecutive_night_shifts', label: 'Max streak' },
        { key: 'max_consecutive_night_shifts_penalty_weight', label: 'Penalty' },
        { key: 'days_off_after_night_block', label: 'Non-night days', startsGroup: true, width: 'wide' },
        { key: 'days_off_after_night_block_penalty_weight', label: 'Penalty', width: 'wide' },
        { key: 'days_off_before_next_night_shift', label: 'Next-night days', startsGroup: true, width: 'wide' },
        { key: 'days_off_before_next_night_shift_penalty_weight', label: 'Penalty', width: 'wide' },
        { key: 'night_block_recovery_spread_violations', label: 'Spread', kind: 'checkbox', startsGroup: true },
      ]} onChange={updatePath} /></>}
      {family === 'weekends' && <>{groupedPeriods('weekend_settings').map((group) => <RuleGroup key={group.key} title={`${periodLabel(group.rows[0].value.period_type)} · Weekend shifts`} rows={group.rows} fields={weekendFields} onChange={updatePath} />)}<RuleGroup title="Weekend Sequences" rows={scalarRows('weekend_settings')} fields={[{ key: 'max_consecutive_weekends', label: 'Max weekends' }, { key: 'max_consecutive_weekends_penalty_weight', label: 'Penalty' }, { key: 'max_consecutive_weekend_shifts', label: 'Max adjacent shifts' }, { key: 'max_consecutive_weekend_shifts_penalty_weight', label: 'Penalty' }, { key: 'block_friday_night_before_weekend_off', label: 'Protect weekend off', kind: 'checkbox' }]} onChange={updatePath} /></>}
      {family === 'requests' && <section className="baseline-request-matrix">
        <div className="baseline-request-toolbar">
          <div><strong>Request limits and penalties</strong><small>{selectedRequestContractIds.length} of {drafts.length} Contracts selected</small></div>
          <div className="baseline-request-selection"><button type="button" onClick={() => setSelectedRequestContractIds(drafts.map((row) => row.id))}>Select All</button><button type="button" onClick={() => setSelectedRequestContractIds([])}>Clear All</button></div>
        </div>
        <div className="baseline-request-bulk-controls">
          <span aria-hidden="true" /><span aria-hidden="true" /><span aria-hidden="true" />
          {[
            ['High', [['Limit', 'high_request_limit', 1], ['Penalty · ±1k', 'weight_high', 1000]]],
            ['Medium', [['Limit', 'medium_request_limit', 1], ['Penalty · ±1k', 'weight_medium', 1000]]],
            ['Low', [['Limit', 'low_request_limit', 1], ['Penalty · ±1k', 'weight_low', 1000]]],
            ['Weekend', [['Limit', 'weekend_request_limit', 1]]],
            ['Fixed · Admin only', [['Penalty · ±1k', 'weight_fixed', 1000]]],
          ].map(([groupLabel, controls]) => <div className={`baseline-request-bulk-group${(controls as (string | number)[][]).length > 1 ? ' request-priority-pair' : ''}`} key={String(groupLabel)}><strong>{String(groupLabel)}</strong><div>{(controls as (string | number)[][]).map(([label, key, step]) => <div className="baseline-request-bulk-control" key={String(key)}><span>{String(label)}</span><button type="button" disabled={!selectedRequestContractIds.length} onClick={() => adjustSelectedRequestValues(String(key), -Number(step))}>−</button><button type="button" disabled={!selectedRequestContractIds.length} onClick={() => adjustSelectedRequestValues(String(key), Number(step))}>+</button></div>)}</div></div>)}
        </div>
        <div className="baseline-request-heading"><span></span><strong>Contract</strong><span>Allowed types</span><span>High</span><span>Medium</span><span>Low</span><span>Weekend</span><span>Fixed · Admin only</span></div>
        {drafts.map((contract) => { const settings = contract.request_settings; const selected = selectedRequestContractIds.includes(contract.id); return <div className={`baseline-request-row${selected ? ' selected' : ''}`} key={contract.id}>
          <input type="checkbox" checked={selected} aria-label={`Select ${contract.name}`} onChange={(event) => setSelectedRequestContractIds((ids) => event.target.checked ? [...ids, contract.id] : ids.filter((id) => id !== contract.id))} />
          <strong>{contract.name}</strong>
          <div className="baseline-request-types">{[['allow_day_off', 'Day Off'], ['allow_shift_off', 'Shift Off'], ['allow_day_on', 'Day On'], ['allow_shift_on', 'Shift On']].map(([key, label]) => <label key={key}><input type="checkbox" checked={Boolean(settings[key])} onChange={(event) => updateRequestValue(contract.id, key, event.target.checked)} /><span>{label}</span></label>)}</div>
          {[
            ['high_request_limit', 'weight_high'], ['medium_request_limit', 'weight_medium'], ['low_request_limit', 'weight_low'],
          ].map(([limitKey, penaltyKey]) => <div className="baseline-request-pair" key={limitKey}><label><span>Limit</span><input type="number" min="0" inputMode="numeric" value={String(settings[limitKey] ?? '')} onChange={(event) => updateRequestValue(contract.id, limitKey, event.target.value)} /></label><label><span>Penalty</span><input type="number" min="0" inputMode="numeric" value={String(settings[penaltyKey] ?? '')} onChange={(event) => updateRequestValue(contract.id, penaltyKey, event.target.value)} /></label></div>)}
          <label className="baseline-request-single"><span>Limit</span><input type="number" min="0" inputMode="numeric" value={String(settings.weekend_request_limit ?? '')} onChange={(event) => updateRequestValue(contract.id, 'weekend_request_limit', event.target.value)} /></label>
          <label className="baseline-request-single baseline-request-fixed"><span>Penalty</span><input type="number" min="0" inputMode="numeric" value={String(settings.weight_fixed ?? '')} onChange={(event) => updateRequestValue(contract.id, 'weight_fixed', event.target.value)} /></label>
        </div> })}
      </section>}
      {family === 'shifts' && (() => {
        const contractShiftRules = drafts.flatMap((contract) => (contract.shift_settings.rules || [])
          .map((rule, ruleIndex) => ({ contract, rule, ruleIndex }))
    .filter(({ rule }) => !rule.shared_rule_id && isConfiguredContractShiftRule(rule)))
        return contractShiftRules.length
          ? <>{contractShiftRules.map(({ contract, rule, ruleIndex }) => <section className="baseline-rule-group contract-shift-baseline-rule" key={`${contract.id}-${ruleIndex}`}><h3>{String(rule.label || 'Shift group')} <small>· {contract.name}</small></h3>{((rule.period_rules || []) as PeriodRule[]).map((value, periodIndex) => <div className="baseline-rule-row baseline-rule-row-static" key={periodIndex}><strong>{periodLabel(value.period_type)} · {unitsLabel(value.units)}</strong><CompactFields row={{ contractId: contract.id, contractName: contract.name, path: ['shift_settings', 'rules', ruleIndex, 'period_rules', periodIndex], value }} fields={workloadFields} onChange={(path, next) => updatePath(contract.id, path, next)} /></div>)}</section>)}</>
          : <div className="empty-state">There are no Contract-specific Shift Rules. Check Custom Shared Rules.</div>
      })()}
    </div>}
  </div>
}
