import React, { useEffect, useMemo, useState } from 'react'
import SharedRulesView from './SharedRulesView'
import BaselineSharedRulesView from './BaselineSharedRulesView'
import UserOverridesView, { UserOverrideModal } from './UserOverridesView'
import { readSessionString, writeSessionSelection } from '../utils/sessionSelection'
import { API_BASE } from '../api'

type Domain = {
  id: number
  region: number
  region_name: string
  organization: number
  organization_name: string
  name: string
  active: boolean
  manual_assignment_only: boolean
}

type Facility = {
  id: number
  region: number
  region_name: string
  name: string
  active: boolean
}

type ShiftTemplate = {
  id: number
  domain: number
  region: number
  region_name: string
  facility: number
  name: string
  facility_name: string
  facility_sort_order: number
  start_time: string
  end_time: string
  active: boolean
}

type Physician = {
  id: number
  first_name: string
  last_name: string
  display_name: string
  active: boolean
  domain_memberships: Array<{
    domain_id: number
    role: string
  }>
}

type ContractRecord = {
  id: number
  domain: number
  domain_name: string
  region: number
  region_name: string
  organization: number
  organization_name: string
  name: string
  active: boolean
  facility_ids: number[]
  facility_settings: FacilitySettings
  workload_settings: WorkloadSettings
  shift_settings: ShiftSettings
  night_settings: NightSettings
  weekend_settings: WeekendSettings
  request_settings: RequestSettings
  request_penalty_shared_fields: Array<keyof Pick<RequestSettings, 'weight_fixed' | 'weight_high' | 'weight_medium' | 'weight_low'>>
  shared_request_penalties: Partial<Record<keyof Pick<RequestSettings, 'weight_fixed' | 'weight_high' | 'weight_medium' | 'weight_low'>, string>>
  assigned_users: Array<{ id: number; assignment_id: number; name: string; has_overrides: boolean; override_count: number }>
  assigned_users_count: number
  shared_rules: SharedContractRule[]
  setup_required?: boolean
}

type PeriodType = 'WEEK' | 'MONTH' | 'SCHEDULE_BLOCK' | 'IN_A_ROW'
type RuleUnits = 'HOURS' | 'SHIFTS'

const workloadPeriodLabels: Record<PeriodType, string> = {
  WEEK: 'Rolling 7 days',
  MONTH: 'Month',
  SCHEDULE_BLOCK: 'Schedule Block',
  IN_A_ROW: 'In a row',
}

function workloadRuleSummary(rule: MinMaxRule) {
  const units = rule.units === 'HOURS' ? 'hours' : 'shifts'
  const period = rule.period_type === 'SCHEDULE_BLOCK' ? 'schedule block' : rule.period_type.toLowerCase()
  const behavior = rule.period_type === 'MONTH'
    ? 'Prorated when schedule block covers partial month'
    : rule.period_type === 'WEEK'
      ? 'Evaluated across every complete rolling seven-day window'
      : 'Not prorated'
  return { units, period, behavior }
}

type MinMaxRule = {
  id: string
  period_type: PeriodType
  units: RuleUnits
  min_value: string
  max_value: string
  min_penalty_weight: string
  max_penalty_weight: string
  spread_violations: boolean
}

type EndTimeRestRule = {
  id: string
  start_time: string
  end_time: string
  minimum_hours: string
}

type FacilityRule = {
  facility_id: number
  period_rules: MinMaxRule[]
}

type FacilitySettings = {
  rules: FacilityRule[]
}

type ShiftRule = {
  id: string
  label: string
  shift_template_ids: number[]
  period_rules: MinMaxRule[]
}

type NightPeriodRule = {
  id: string
  period_type: PeriodType
  min_shifts: string
  max_shifts: string
  min_penalty_weight: string
  max_penalty_weight: string
  spread_violations: boolean
}

type WeekendPeriodRule = {
  id: string
  period_type: 'MONTH' | 'SCHEDULE_BLOCK'
  min_volume: string
  max_volume: string
  min_penalty_weight: string
  max_penalty_weight: string
  spread_violations: boolean
}

type WorkloadSettings = {
  period_rules: MinMaxRule[]
  min_time_off_hours: string
  min_time_off_penalty_weight: string
  min_time_off_spread_violations: boolean
  end_time_rest_rules: EndTimeRestRule[]
  circadian_enabled: boolean
  circadian_penalty_weight: string
  min_days_in_row: string
  min_days_in_row_penalty_weight: string
  max_days_in_row: string
  max_days_in_row_penalty_weight: string
  days_in_row_spread_violations: boolean
  max_same_shifts_in_row: string
  max_same_shifts_in_row_penalty_weight: string
  same_shifts_in_row_spread_violations: boolean
}

type ShiftSettings = {
  rules: ShiftRule[]
}

type SharedContractRule = {
  id: number
  name: string
  active: boolean
  enabled: boolean
  period_type: PeriodType
  units: RuleUnits
  shift_templates: Array<{ id: number; name: string; facility_id: number; facility_name: string }>
  min_value: string
  max_value: string
  min_penalty_weight: string
  max_penalty_weight: string
  max_same_shifts_in_row: string
  max_same_shifts_in_row_penalty_weight: string
  spread_violations: boolean
}

type NightSettings = {
  period_rules: NightPeriodRule[]
  min_consecutive_night_shifts: string
  min_consecutive_night_shifts_penalty_weight: string
  max_consecutive_night_shifts: string
  max_consecutive_night_shifts_penalty_weight: string
  consecutive_night_shifts_spread_violations: boolean
  days_off_after_night_block: string
  days_off_after_night_block_penalty_weight: string
  days_off_before_next_night_shift: string
  days_off_before_next_night_shift_penalty_weight: string
  night_block_recovery_spread_violations: boolean
}

type WeekendSettings = {
  period_rules: WeekendPeriodRule[]
  min_consecutive_weekends: string
  min_consecutive_weekends_penalty_weight: string
  max_consecutive_weekends: string
  max_consecutive_weekends_penalty_weight: string
  consecutive_weekends_spread_violations: boolean
  min_consecutive_weekend_shifts: string
  min_consecutive_weekend_shifts_penalty_weight: string
  max_consecutive_weekend_shifts: string
  max_consecutive_weekend_shifts_penalty_weight: string
  consecutive_weekend_shifts_spread_violations: boolean
  block_friday_night_before_weekend_off: boolean
  block_friday_night_before_weekend_off_penalty_weight: string
  friday_night_before_weekend_off_spread_violations: boolean
}

type RequestSettings = {
  allow_day_off: boolean
  allow_shift_off: boolean
  allow_day_on: boolean
  allow_shift_on: boolean
  high_request_limit: string
  medium_request_limit: string
  low_request_limit: string
  low_request_unlimited: boolean
  weekend_request_limit: string
  weight_low: string
  weight_medium: string
  weight_high: string
  weight_fixed: string
}

type ContractFormState = {
  name: string
  domain: string
  active: boolean
  manual_assignment_only: boolean
  facility_ids: number[]
  facility_settings: FacilitySettings
  assigned_user_ids: number[]
  workload_settings: WorkloadSettings
  shift_settings: ShiftSettings
  shared_rules: SharedContractRule[]
  night_settings: NightSettings
  weekend_settings: WeekendSettings
  request_settings: RequestSettings
  request_penalty_shared_fields: ContractRecord['request_penalty_shared_fields']
  shared_request_penalties: ContractRecord['shared_request_penalties']
}

type ContractTab = 'summary' | 'workload' | 'facilities' | 'shifts' | 'nights' | 'weekends' | 'users'


let idSeed = 0
function makeId(prefix: string) {
  idSeed += 1
  return `${prefix}-${idSeed}`
}

function makeMinMaxRule(defaultPeriod: PeriodType = 'WEEK'): MinMaxRule {
  return {
    id: makeId('rule'),
    period_type: defaultPeriod,
    units: 'HOURS',
    min_value: '',
    max_value: '',
    min_penalty_weight: '',
    max_penalty_weight: '',
    spread_violations: false,
  }
}

function makeNightRule(defaultPeriod: PeriodType = 'WEEK'): NightPeriodRule {
  return {
    id: makeId('night-rule'),
    period_type: defaultPeriod,
    min_shifts: '',
    max_shifts: '',
    min_penalty_weight: '',
    max_penalty_weight: '',
    spread_violations: false,
  }
}

function makeWeekendRule(defaultPeriod: 'MONTH' | 'SCHEDULE_BLOCK' = 'MONTH'): WeekendPeriodRule {
  return {
    id: makeId('weekend-rule'),
    period_type: defaultPeriod,
    min_volume: '',
    max_volume: '',
    min_penalty_weight: '',
    max_penalty_weight: '',
    spread_violations: false,
  }
}

function makeShiftRule(): ShiftRule {
  return {
    id: makeId('shift-group'),
    label: '',
    shift_template_ids: [],
    period_rules: [makeMinMaxRule('WEEK')],
  }
}

function makeFacilityRule(facilityId: number): FacilityRule {
  return {
    facility_id: facilityId,
    period_rules: [],
  }
}

function makeEndTimeRestRule(): EndTimeRestRule {
  return {
    id: makeId('end-time-rest'),
    start_time: '00:00',
    end_time: '',
    minimum_hours: '',
  }
}

function emptyFormState(): ContractFormState {
  return {
    name: '',
    domain: '',
    active: true,
    manual_assignment_only: false,
    facility_ids: [],
    facility_settings: { rules: [] },
    assigned_user_ids: [],
    workload_settings: {
      period_rules: [makeMinMaxRule('WEEK')],
      min_time_off_hours: '',
      min_time_off_penalty_weight: '',
      min_time_off_spread_violations: false,
      end_time_rest_rules: [],
      circadian_enabled: false,
      circadian_penalty_weight: '',
      min_days_in_row: '',
      min_days_in_row_penalty_weight: '',
      max_days_in_row: '',
      max_days_in_row_penalty_weight: '',
      days_in_row_spread_violations: false,
      max_same_shifts_in_row: '',
      max_same_shifts_in_row_penalty_weight: '',
      same_shifts_in_row_spread_violations: false,
    },
    shift_settings: {
      rules: [],
    },
    shared_rules: [],
    night_settings: {
      period_rules: [makeNightRule('WEEK')],
      min_consecutive_night_shifts: '',
      min_consecutive_night_shifts_penalty_weight: '',
      max_consecutive_night_shifts: '',
      max_consecutive_night_shifts_penalty_weight: '',
      consecutive_night_shifts_spread_violations: false,
      days_off_after_night_block: '',
      days_off_after_night_block_penalty_weight: '',
      days_off_before_next_night_shift: '',
      days_off_before_next_night_shift_penalty_weight: '',
      night_block_recovery_spread_violations: false,
    },
    weekend_settings: {
      period_rules: [makeWeekendRule('MONTH')],
      min_consecutive_weekends: '',
      min_consecutive_weekends_penalty_weight: '',
      max_consecutive_weekends: '',
      max_consecutive_weekends_penalty_weight: '',
      consecutive_weekends_spread_violations: false,
      min_consecutive_weekend_shifts: '',
      min_consecutive_weekend_shifts_penalty_weight: '',
      max_consecutive_weekend_shifts: '',
      max_consecutive_weekend_shifts_penalty_weight: '',
      consecutive_weekend_shifts_spread_violations: false,
      block_friday_night_before_weekend_off: false,
      block_friday_night_before_weekend_off_penalty_weight: '',
      friday_night_before_weekend_off_spread_violations: false,
    },
    request_settings: {
      allow_day_off: true,
      allow_shift_off: true,
      allow_day_on: true,
      allow_shift_on: true,
      high_request_limit: '',
      medium_request_limit: '',
      low_request_limit: '',
      low_request_unlimited: false,
      weekend_request_limit: '',
      weight_low: '',
      weight_medium: '',
      weight_high: '',
      weight_fixed: '',
    },
    request_penalty_shared_fields: [],
    shared_request_penalties: {},
  }
}

function cloneRule(rule: MinMaxRule): MinMaxRule {
  return { ...rule, id: makeId('rule') }
}

function normalizeMinMaxRule(rule: Partial<MinMaxRule> & Record<string, unknown>) {
  const legacyPenalty = typeof rule.penalty_weight === 'string' ? rule.penalty_weight : ''
  return {
    ...makeMinMaxRule(),
    ...rule,
    min_penalty_weight:
      typeof rule.min_penalty_weight === 'string' ? rule.min_penalty_weight : legacyPenalty,
    max_penalty_weight:
      typeof rule.max_penalty_weight === 'string' ? rule.max_penalty_weight : legacyPenalty,
    id: makeId('rule'),
  }
}

function normalizeNightRule(rule: Partial<NightPeriodRule> & Record<string, unknown>) {
  const legacyPenalty = typeof rule.penalty_weight === 'string' ? rule.penalty_weight : ''
  return {
    ...makeNightRule(),
    ...rule,
    min_penalty_weight:
      typeof rule.min_penalty_weight === 'string' ? rule.min_penalty_weight : legacyPenalty,
    max_penalty_weight:
      typeof rule.max_penalty_weight === 'string' ? rule.max_penalty_weight : legacyPenalty,
    id: makeId('night-rule'),
  }
}

function normalizeWeekendRule(rule: Partial<WeekendPeriodRule> & Record<string, unknown>) {
  const legacyPenalty = typeof rule.penalty_weight === 'string' ? rule.penalty_weight : ''
  return {
    ...makeWeekendRule(),
    ...rule,
    min_penalty_weight:
      typeof rule.min_penalty_weight === 'string' ? rule.min_penalty_weight : legacyPenalty,
    max_penalty_weight:
      typeof rule.max_penalty_weight === 'string' ? rule.max_penalty_weight : legacyPenalty,
    id: makeId('weekend-rule'),
  }
}

function normalizeContractToForm(contract: ContractRecord): ContractFormState {
  const fallback = emptyFormState()

  const workloadSettings = contract.workload_settings || fallback.workload_settings
  const shiftSettings = contract.shift_settings || fallback.shift_settings
  const nightSettings = contract.night_settings || fallback.night_settings
  const weekendSettings = contract.weekend_settings || fallback.weekend_settings
  const requestSettings = contract.request_settings || fallback.request_settings
  const normalizedRequestSettings = {
    ...fallback.request_settings,
    ...requestSettings,
  } as RequestSettings & { weight_weekend?: string }
  delete normalizedRequestSettings.weight_weekend
  const facilitySettings = contract.facility_settings || fallback.facility_settings
  const legacyNightPenalty = (nightSettings as Record<string, unknown>).consecutive_penalty_weight
  const legacyWeekendPenalty = (weekendSettings as Record<string, unknown>).consecutive_penalty_weight

  const normalizedNightSettings: NightSettings = {
    ...fallback.night_settings,
    ...nightSettings,
    min_consecutive_night_shifts_penalty_weight:
      nightSettings.min_consecutive_night_shifts_penalty_weight || String(legacyNightPenalty || ''),
    max_consecutive_night_shifts_penalty_weight:
      nightSettings.max_consecutive_night_shifts_penalty_weight || String(legacyNightPenalty || ''),
    days_off_after_night_block_penalty_weight:
      nightSettings.days_off_after_night_block_penalty_weight || String(legacyNightPenalty || ''),
    days_off_before_next_night_shift_penalty_weight:
      nightSettings.days_off_before_next_night_shift_penalty_weight || String(legacyNightPenalty || ''),
  }

  const normalizedWeekendSettings: WeekendSettings = {
    ...fallback.weekend_settings,
    ...weekendSettings,
    min_consecutive_weekends_penalty_weight:
      weekendSettings.min_consecutive_weekends_penalty_weight || String(legacyWeekendPenalty || ''),
    max_consecutive_weekends_penalty_weight:
      weekendSettings.max_consecutive_weekends_penalty_weight || String(legacyWeekendPenalty || ''),
    min_consecutive_weekend_shifts_penalty_weight:
      weekendSettings.min_consecutive_weekend_shifts_penalty_weight || String(legacyWeekendPenalty || ''),
    max_consecutive_weekend_shifts_penalty_weight:
      weekendSettings.max_consecutive_weekend_shifts_penalty_weight || String(legacyWeekendPenalty || ''),
    block_friday_night_before_weekend_off_penalty_weight:
      weekendSettings.block_friday_night_before_weekend_off_penalty_weight || String(legacyWeekendPenalty || ''),
  }

  return {
    name: contract.name,
    domain: String(contract.domain),
    active: contract.active,
    manual_assignment_only: Boolean(contract.manual_assignment_only),
    facility_ids: Array.isArray(contract.facility_ids) ? contract.facility_ids : [],
    facility_settings: {
      rules: (Array.isArray(contract.facility_ids) ? contract.facility_ids : [])
        .map((facilityId) => {
          const rule = (Array.isArray(facilitySettings.rules) ? facilitySettings.rules : [])
            .find((candidate) => Number(candidate.facility_id) === facilityId)
          return {
            facility_id: facilityId,
            period_rules: (rule && Array.isArray(rule.period_rules)
              ? rule.period_rules
              : [])
              .map((periodRule) => normalizeMinMaxRule(periodRule as Partial<MinMaxRule> & Record<string, unknown>)),
          }
        }),
    },
    assigned_user_ids: contract.assigned_users.map((user) => user.id),
    workload_settings: {
      ...fallback.workload_settings,
      ...workloadSettings,
      period_rules: ((workloadSettings.period_rules && workloadSettings.period_rules.length)
        ? workloadSettings.period_rules
        : fallback.workload_settings.period_rules).map((rule) => normalizeMinMaxRule(rule as Partial<MinMaxRule> & Record<string, unknown>)),
      end_time_rest_rules: (Array.isArray(workloadSettings.end_time_rest_rules)
        ? workloadSettings.end_time_rest_rules
        : []).map((rule) => ({
          ...makeEndTimeRestRule(),
          ...rule,
          id: makeId('end-time-rest'),
        })),
    },
    shift_settings: {
      rules: (Array.isArray(shiftSettings.rules)
        ? shiftSettings.rules
        : fallback.shift_settings.rules)
        .filter((rule) => !('shared_rule_id' in (rule as unknown as Record<string, unknown>)))
        .map((rule) => {
          const ruleRecord = rule as unknown as Record<string, unknown>
          const periodRules = (Array.isArray(rule.period_rules)
            ? rule.period_rules
            : [makeMinMaxRule('WEEK')])
            .map((periodRule) => normalizeMinMaxRule(periodRule as Partial<MinMaxRule> & Record<string, unknown>))
          const inRowMaximum = ruleRecord.max_same_shifts_in_row
          const inRowPenalty = ruleRecord.max_same_shifts_in_row_penalty_weight
          if (
            !periodRules.some((periodRule) => periodRule.period_type === 'IN_A_ROW')
            && (inRowMaximum !== undefined || inRowPenalty !== undefined)
            && (String(inRowMaximum ?? '') !== '' || String(inRowPenalty ?? '') !== '')
          ) {
            periodRules.push({
              ...makeMinMaxRule('IN_A_ROW'),
              units: 'SHIFTS',
              max_value: String(inRowMaximum ?? ''),
              max_penalty_weight: String(inRowPenalty ?? ''),
              spread_violations: Boolean(ruleRecord.spread_violations),
            })
          }
          return {
            ...makeShiftRule(),
            ...rule,
            id: makeId('shift-group'),
            period_rules: periodRules,
          }
        }),
    },
    shared_rules: Array.isArray(contract.shared_rules)
      ? contract.shared_rules.map((rule) => ({ ...rule }))
      : [],
    night_settings: {
      ...normalizedNightSettings,
      period_rules: ((nightSettings.period_rules && nightSettings.period_rules.length)
        ? nightSettings.period_rules
        : fallback.night_settings.period_rules).map((rule) => normalizeNightRule(rule as Partial<NightPeriodRule> & Record<string, unknown>)),
    },
    weekend_settings: {
      ...normalizedWeekendSettings,
      period_rules: ((weekendSettings.period_rules && weekendSettings.period_rules.length)
        ? weekendSettings.period_rules
        : fallback.weekend_settings.period_rules).map((rule) => normalizeWeekendRule(rule as Partial<WeekendPeriodRule> & Record<string, unknown>)),
    },
    request_settings: normalizedRequestSettings,
    request_penalty_shared_fields: Array.isArray(contract.request_penalty_shared_fields) ? contract.request_penalty_shared_fields : [],
    shared_request_penalties: contract.shared_request_penalties || {},
  }
}

function sanitizeFormPayload(formState: ContractFormState) {
  const workloadSettings = { ...formState.workload_settings } as Record<string, unknown>
  const requestSettings = { ...formState.request_settings } as Record<string, unknown>
  delete workloadSettings.min_same_shifts_in_row
  delete workloadSettings.min_same_shifts_in_row_penalty_weight
  delete workloadSettings.circadian_spread_violations
  delete requestSettings.weight_weekend
  return {
    name: formState.name.trim(),
    domain: Number(formState.domain),
    active: formState.active,
    manual_assignment_only: formState.manual_assignment_only,
    facility_ids: formState.facility_ids,
    facility_settings: {
      rules: formState.facility_settings.rules
        .filter((rule) => formState.facility_ids.includes(rule.facility_id))
        .map((rule) => ({
          facility_id: rule.facility_id,
          period_rules: rule.period_rules.map(({ id, ...periodRule }) => periodRule),
        })),
    },
    assigned_user_ids: formState.assigned_user_ids,
    workload_settings: {
      ...workloadSettings,
      period_rules: formState.workload_settings.period_rules.map(({ id, ...rule }) => rule),
      end_time_rest_rules: formState.workload_settings.end_time_rest_rules.map(({ id, ...rule }) => rule),
    },
    shift_settings: {
      rules: formState.shift_settings.rules.map((rule) => {
        const inRowRule = rule.period_rules.find((periodRule) => periodRule.period_type === 'IN_A_ROW')
        return {
          label: rule.label,
          shift_template_ids: rule.shift_template_ids,
          period_rules: rule.period_rules
            .filter((periodRule) => periodRule.period_type !== 'IN_A_ROW')
            .map(({ id, ...periodRule }) => periodRule),
          max_same_shifts_in_row: inRowRule?.max_value || '',
          max_same_shifts_in_row_penalty_weight: inRowRule?.max_penalty_weight || '',
          spread_violations: inRowRule?.spread_violations || false,
        }
      }),
    },
    shared_rule_settings: formState.shared_rules.map((rule) => ({
      shared_rule_id: rule.id,
      enabled: rule.enabled,
      min_value: rule.min_value,
      max_value: rule.max_value,
      min_penalty_weight: rule.min_penalty_weight,
      max_penalty_weight: rule.max_penalty_weight,
      max_same_shifts_in_row: rule.max_same_shifts_in_row,
      max_same_shifts_in_row_penalty_weight: rule.max_same_shifts_in_row_penalty_weight,
      spread_violations: rule.spread_violations,
    })),
    night_settings: {
      ...formState.night_settings,
      period_rules: formState.night_settings.period_rules.map(({ id, ...rule }) => rule),
    },
    weekend_settings: {
      ...formState.weekend_settings,
      period_rules: formState.weekend_settings.period_rules.map(({ id, ...rule }) => rule),
    },
    request_settings: requestSettings,
  }
}

async function getApiErrorMessage(response: Response) {
  try {
    const data = await response.json()

    if (typeof data === 'string') {
      return data
    }

    if (data?.error && typeof data.error === 'string') {
      return data.error
    }

    if (data?.detail && typeof data.detail === 'string') {
      return data.detail
    }

    if (data && typeof data === 'object') {
      const validationMessages = Object.entries(data)
        .flatMap(([field, value]) => {
          if (Array.isArray(value)) {
            return value.map((message) => `${field}: ${message}`)
          }

          if (typeof value === 'string') {
            return `${field}: ${value}`
          }

          return []
        })

      if (validationMessages.length) {
        return validationMessages.join(' ')
      }
    }
  } catch {
    return null
  }

  return null
}

function physicianLabel(physician: Physician) {
  const fallback = `${physician.first_name} ${physician.last_name}`.trim()
  return physician.display_name || fallback || `User ${physician.id}`
}

function isActiveValue(value: unknown) {
  return value === true || value === 'true' || value === 1 || value === '1'
}

export default function ContractsView() {
  const [pageTab, setPageTab] = useState<'contracts' | 'shared_rules' | 'custom_shared_rules' | 'user_overrides'>('contracts')
  const [contracts, setContracts] = useState<ContractRecord[]>([])
  const [domains, setDomains] = useState<Domain[]>([])
  const [facilities, setFacilities] = useState<Facility[]>([])
  const [shiftTemplates, setShiftTemplates] = useState<ShiftTemplate[]>([])
  const [physicians, setPhysicians] = useState<Physician[]>([])

  const [isLoading, setIsLoading] = useState(true)
  const [isSaving, setIsSaving] = useState(false)
  const [duplicatingContractId, setDuplicatingContractId] = useState<number | null>(null)
  const [deletingContractId, setDeletingContractId] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [saveNotice, setSaveNotice] = useState<string | null>(null)

  const [showInactive, setShowInactive] = useState(false)
  const [regionFilter, setRegionFilter] = useState(() => readSessionString('atlas.contracts.region'))
  const [domainFilter, setDomainFilter] = useState(() => readSessionString('atlas.contracts.domain'))
  const [copySource, setCopySource] = useState<ContractRecord | null>(null)
  const [copyRegionId, setCopyRegionId] = useState('')
  const [copyDomainId, setCopyDomainId] = useState('')

  const [editingContractId, setEditingContractId] = useState<number | null>(null)
  const [isModalOpen, setIsModalOpen] = useState(false)
  const [activeTab, setActiveTab] = useState<ContractTab>('summary')
  const [formState, setFormState] = useState<ContractFormState>(emptyFormState)
  const [overrideAssignmentId, setOverrideAssignmentId] = useState<number | null>(null)

  const loadContracts = async (includeInactive: boolean, selectedRegion: string, selectedDomain: string) => {
    const params = new URLSearchParams()
    if (includeInactive) {
      params.set('include_inactive', 'true')
    }
    if (selectedDomain) {
      params.set('domain', selectedDomain)
    } else if (selectedRegion) {
      params.set('region', selectedRegion)
    }

    const response = await fetch(`${API_BASE}/contracts/?${params.toString()}`, { credentials: 'include' })
    if (!response.ok) {
      const message = await getApiErrorMessage(response)
      throw new Error(message ?? 'Unable to load contracts')
    }

    const data = await response.json()
    setContracts(data)
  }

  const loadReferenceData = async () => {
    const [domainsResponse, facilitiesResponse, templatesResponse, physiciansResponse] = await Promise.all([
      fetch(`${API_BASE}/domains/?active=true&permission=manage_build_workspace`, { credentials: 'include' }),
      fetch(`${API_BASE}/facilities/?active=true`, { credentials: 'include' }),
      fetch(`${API_BASE}/shift-templates/?active=true&permission=manage_build_workspace`, { credentials: 'include' }),
      fetch(`${API_BASE}/physicians/`, { credentials: 'include' }),
    ])

    if (!domainsResponse.ok) {
      const message = await getApiErrorMessage(domainsResponse)
      throw new Error(message ?? 'Unable to load domains')
    }
    if (!facilitiesResponse.ok) {
      const message = await getApiErrorMessage(facilitiesResponse)
      throw new Error(message ?? 'Unable to load facilities')
    }
    if (!templatesResponse.ok) {
      const message = await getApiErrorMessage(templatesResponse)
      throw new Error(message ?? 'Unable to load shift templates')
    }
    if (!physiciansResponse.ok) {
      const message = await getApiErrorMessage(physiciansResponse)
      throw new Error(message ?? 'Unable to load users')
    }

    const [domainsData, facilitiesData, templatesData, physiciansData] = await Promise.all([
      domainsResponse.json(),
      facilitiesResponse.json(),
      templatesResponse.json(),
      physiciansResponse.json(),
    ])

    const normalizedActiveFacilities: Facility[] = facilitiesData
      .map((facility: Facility) => ({
        ...facility,
        id: Number(facility.id),
        active: isActiveValue(facility.active),
      }))
      .filter((facility: Facility) => facility.active)

    const activeFacilityIds = new Set(normalizedActiveFacilities.map((facility) => facility.id))

    const normalizedTemplates: ShiftTemplate[] = templatesData
      .map((template: ShiftTemplate) => ({
        ...template,
        id: Number(template.id),
        facility: Number(template.facility),
        active: isActiveValue(template.active),
      }))
      .filter((template: ShiftTemplate) => template.active && activeFacilityIds.has(template.facility))

    setDomains(
      domainsData.filter((domain: Domain) => isActiveValue(domain.active)),
    )
    setFacilities(normalizedActiveFacilities)
    setShiftTemplates(normalizedTemplates)
    setPhysicians(physiciansData)
  }

  const fetchAllData = async (includeInactive: boolean, selectedRegion: string, selectedDomain: string) => {
    try {
      setIsLoading(true)
      setError(null)
      await Promise.all([loadReferenceData(), loadContracts(includeInactive, selectedRegion, selectedDomain)])
    } catch (loadError) {
      console.error(loadError)
      setError(loadError instanceof Error ? loadError.message : 'Unable to load contract data.')
    } finally {
      setIsLoading(false)
    }
  }

  useEffect(() => {
    fetchAllData(showInactive, regionFilter, domainFilter)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  useEffect(() => {
    loadContracts(showInactive, regionFilter, domainFilter).catch((loadError) => {
      console.error(loadError)
      setError(loadError instanceof Error ? loadError.message : 'Unable to refresh contracts.')
    })
  }, [showInactive, regionFilter, domainFilter])

  const regions = useMemo(() => Array.from(new Map(domains.map((domain) => [
    domain.region, { id: domain.region, name: domain.region_name },
  ])).values()), [domains])

  useEffect(() => {
    if (!regions.length) return
    setRegionFilter((current) => regions.some((region) => String(region.id) === current) ? current : String(regions[0].id))
  }, [regions])

  const domainsForRegion = useMemo(
    () => domains.filter((domain) => !regionFilter || String(domain.region) === regionFilter),
    [domains, regionFilter],
  )

  useEffect(() => {
    if (domains.length && domainFilter && !domainsForRegion.some((domain) => String(domain.id) === domainFilter)) setDomainFilter('')
  }, [domainFilter, domains.length, domainsForRegion])

  useEffect(() => writeSessionSelection('atlas.contracts.region', regionFilter), [regionFilter])
  useEffect(() => writeSessionSelection('atlas.contracts.domain', domainFilter), [domainFilter])

  const visibleContracts = useMemo(
    () => [...contracts].sort((a, b) => a.name.localeCompare(b.name)),
    [contracts],
  )

  const activeFacilities = useMemo(
    () => {
      const selectedDomain = domains.find((domain) => String(domain.id) === formState.domain)
      return facilities.filter((facility) => facility.active && (!selectedDomain || facility.region === selectedDomain.region))
    },
    [domains, facilities, formState.domain],
  )

  const openCreateModal = () => {
    setEditingContractId(null)
    setActiveTab('summary')
    const initialDomain = domainsForRegion[0]
    setFormState({ ...emptyFormState(), domain: initialDomain ? String(initialDomain.id) : '' })
    setError(null)
    setSaveNotice(null)
    setIsModalOpen(true)
  }

  const openEditModal = async (contract: ContractRecord) => {
    try {
      setError(null)
      const response = await fetch(`${API_BASE}/contracts/${contract.id}/`, { credentials: 'include' })
      if (!response.ok) {
        const message = await getApiErrorMessage(response)
        throw new Error(message ?? 'Unable to load the latest Contract settings.')
      }
      const currentContract = await response.json() as ContractRecord
      setEditingContractId(currentContract.id)
      setActiveTab(currentContract.setup_required || !currentContract.facility_ids.length ? 'facilities' : 'summary')
      setFormState(normalizeContractToForm(currentContract))
      setSaveNotice(null)
      setIsModalOpen(true)
    } catch (loadError) {
      setError(loadError instanceof Error ? loadError.message : 'Unable to load the latest Contract settings.')
    }
  }

  const closeModal = () => {
    setIsModalOpen(false)
    setEditingContractId(null)
    setActiveTab('summary')
    setFormState(emptyFormState())
    setSaveNotice(null)
  }

  const saveContract = async () => {
    if (!formState.name.trim() || !formState.domain) {
      setError('Name and domain are required.')
      return
    }

    if (!formState.facility_ids.length) {
      setError('Select at least one facility.')
      return
    }

    const minimumDays = formState.workload_settings.min_days_in_row.trim()
    if (minimumDays && Number(minimumDays) < 2) {
      setActiveTab('workload')
      setError('Minimum days in a row must be left blank or be 2 or greater.')
      return
    }

    const invalidEndTimeRule = formState.workload_settings.end_time_rest_rules.find((rule) => (
      !rule.start_time
      || !rule.end_time
      || !rule.minimum_hours.trim()
      || rule.start_time === rule.end_time
      || Number(rule.minimum_hours) < 0
    ))
    if (invalidEndTimeRule) {
      setActiveTab('workload')
      setError('Each end-time rest rule needs two different times and a nonnegative minimum number of hours.')
      return
    }

    try {
      setIsSaving(true)
      setError(null)
      setSaveNotice(null)

      const isEditing = editingContractId !== null
      const url = isEditing ? `${API_BASE}/contracts/${editingContractId}/` : `${API_BASE}/contracts/`
      const method = isEditing ? 'PATCH' : 'POST'

      const response = await fetch(url, {
        method,
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(sanitizeFormPayload(formState)),
      })

      if (!response.ok) {
        const message = await getApiErrorMessage(response)
        throw new Error(message ?? 'Unable to save contract')
      }

      const savedContract = await response.json()
      if (savedContract?.id) {
        setEditingContractId(savedContract.id)
      }

      if (savedContract) {
        setFormState(normalizeContractToForm(savedContract as ContractRecord))
      }

      await loadContracts(showInactive, regionFilter, domainFilter)
      setSaveNotice('Saved successfully.')
    } catch (saveError) {
      console.error(saveError)
      setError(saveError instanceof Error ? saveError.message : 'Unable to save contract changes.')
      setSaveNotice(null)
    } finally {
      setIsSaving(false)
    }
  }

  const duplicateContract = async (contract: ContractRecord, targetDomainId: string) => {
    try {
      setDuplicatingContractId(contract.id)
      setError(null)
      setSaveNotice(null)
      const response = await fetch(`${API_BASE}/contracts/${contract.id}/duplicate/`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ domain: Number(targetDomainId) }),
      })

      if (!response.ok) {
        const message = await getApiErrorMessage(response)
        throw new Error(message ?? 'Unable to duplicate contract')
      }

      const duplicatedContract = await response.json() as ContractRecord
      await loadContracts(showInactive, regionFilter, domainFilter)
      setCopySource(null)
      openEditModal(duplicatedContract)
      setSaveNotice(
        duplicatedContract.setup_required
          ? `Copied from ${contract.name}. Select at least one Facility for this Region to finish setup.`
          : `Copied from ${contract.name}. The new Contract is active and ready to edit.`,
      )
    } catch (duplicateError) {
      console.error(duplicateError)
      setError(duplicateError instanceof Error ? duplicateError.message : 'Unable to duplicate contract.')
    } finally {
      setDuplicatingContractId(null)
    }
  }

  const toggleActive = async (contract: ContractRecord) => {
    try {
      setError(null)
      const action = contract.active ? 'deactivate' : 'reactivate'
      const response = await fetch(`${API_BASE}/contracts/${contract.id}/${action}/`, {
        method: 'POST',
        credentials: 'include',
      })

      if (!response.ok) {
        const message = await getApiErrorMessage(response)
        throw new Error(message ?? `Unable to ${action} contract`)
      }

      await loadContracts(showInactive, regionFilter, domainFilter)
    } catch (toggleError) {
      console.error(toggleError)
      setError(toggleError instanceof Error ? toggleError.message : 'Unable to update contract status.')
    }
  }

  const deleteContract = async (contract: ContractRecord) => {
    if (contract.assigned_users_count > 0) return
    const confirmed = window.confirm(`Delete "${contract.name}"? This is permanent.`)
    if (!confirmed) return

    try {
      setDeletingContractId(contract.id)
      setError(null)
      setSaveNotice(null)
      const response = await fetch(`${API_BASE}/contracts/${contract.id}/`, {
        method: 'DELETE',
        credentials: 'include',
      })

      if (!response.ok) {
        const message = await getApiErrorMessage(response)
        throw new Error(message ?? 'Unable to delete contract')
      }

      await loadContracts(showInactive, regionFilter, domainFilter)
      setSaveNotice(`Deleted ${contract.name}.`)
    } catch (deleteError) {
      console.error(deleteError)
      setError(deleteError instanceof Error ? deleteError.message : 'Unable to delete contract.')
    } finally {
      setDeletingContractId(null)
    }
  }

  const selectedDomainId = Number(formState.domain) || null

  const usersForSelectedDomain = useMemo(() => {
    if (selectedDomainId === null) return []
    return physicians.filter((physician) => (
      physician.active
      && physician.domain_memberships.some((membership) => (
        membership.domain_id === selectedDomainId && membership.role !== 'view_only'
      ))
    ))
  }, [physicians, selectedDomainId])

  const templatesForSelectedFacilities = useMemo(() => {
    if (!formState.facility_ids.length) {
      return []
    }

    const allowedFacilities = new Set(formState.facility_ids)
    return shiftTemplates.filter((template) => (
      template.domain === selectedDomainId && allowedFacilities.has(template.facility)
    ))
  }, [formState.facility_ids, selectedDomainId, shiftTemplates])

  const summaryLabel = useMemo(() => {
    const selectedDomain = domains.find((domain) => domain.id === selectedDomainId)
    return {
      domainName: selectedDomain?.name || '-',
      regionName: selectedDomain?.region_name || '-',
      facilityCount: formState.facility_ids.length,
      facilityRuleCount: formState.facility_settings.rules.reduce((count, rule) => count + rule.period_rules.length, 0),
      usersCount: formState.assigned_user_ids.length,
      workloadRuleCount: formState.workload_settings.period_rules.length,
      shiftRuleCount: formState.shift_settings.rules.length + formState.shared_rules.filter((rule) => rule.active && rule.enabled).length,
      nightRuleCount: formState.night_settings.period_rules.length,
      weekendRuleCount: formState.weekend_settings.period_rules.length,
    }
  }, [domains, formState, selectedDomainId])

  if (isLoading) {
    return <div className="scheduler-loading">Loading contracts...</div>
  }

  if (pageTab === 'shared_rules') {
    return <BaselineSharedRulesView onShowContracts={() => setPageTab('contracts')} onShowCustomSharedRules={() => setPageTab('custom_shared_rules')} onShowUserOverrides={() => setPageTab('user_overrides')} />
  }

  if (pageTab === 'custom_shared_rules') {
    return <SharedRulesView onShowContracts={() => {
      setPageTab('contracts')
      loadContracts(showInactive, regionFilter, domainFilter).catch((loadError) => {
        setError(loadError instanceof Error ? loadError.message : 'Unable to refresh contracts.')
      })
    }} onShowSharedRules={() => setPageTab('shared_rules')} onShowUserOverrides={() => setPageTab('user_overrides')} />
  }

  if (pageTab === 'user_overrides') {
    return <UserOverridesView onShowContracts={() => setPageTab('contracts')} onShowSharedRules={() => setPageTab('shared_rules')} onShowCustomSharedRules={() => setPageTab('custom_shared_rules')} />
  }

  return (
    <div className="facilities-view-card">
      <div className="contract-page-tabs" role="tablist">
        <button type="button" className="active" aria-selected="true">Contracts</button>
        <button type="button" onClick={() => setPageTab('shared_rules')}>Shared Rules</button>
        <button type="button" onClick={() => setPageTab('custom_shared_rules')}>Custom Shared Rules</button>
        <button type="button" onClick={() => setPageTab('user_overrides')}>User Overrides</button>
      </div>
      <div className="facilities-header contracts-header">
        <h2>Contracts</h2>
        <div className="contracts-toolbar">
          <label className="inline-checkbox-field contracts-inline-checkbox">
            <span>Show inactive</span>
            <input
              type="checkbox"
              checked={showInactive}
              onChange={(event) => setShowInactive(event.target.checked)}
            />
          </label>
          {regions.length > 1 ? <label className="facility-field contracts-domain-filter">
            <span>Region</span>
            <select value={regionFilter} onChange={(event) => { setRegionFilter(event.target.value); setDomainFilter('') }}>
              {regions.map((region) => <option key={region.id} value={region.id}>{region.name}</option>)}
            </select>
          </label> : <div className="context-static-field contracts-domain-filter"><span>Region</span><strong>{regions[0]?.name ?? '—'}</strong></div>}
          {domainsForRegion.length > 1 ? <label className="facility-field contracts-domain-filter">
            <span>Domain</span>
            <select value={domainFilter} onChange={(event) => setDomainFilter(event.target.value)}>
              <option value="">All domains</option>
              {domainsForRegion.map((domain) => (
                <option key={domain.id} value={domain.id}>
                  {domain.name} {domain.active ? '' : '(Inactive)'}
                </option>
              ))}
            </select>
          </label> : <div className="context-static-field contracts-domain-filter"><span>Domain</span><strong>{domainsForRegion[0]?.name ?? '—'}</strong></div>}
          <button type="button" className="primary-action" onClick={openCreateModal}>
            Create Contract
          </button>
        </div>
      </div>

      {error && <div className="facilities-error">{error}</div>}
      {saveNotice && !isModalOpen && <div className="contract-saved-banner">{saveNotice}</div>}

      <div className="scheduler-table-wrap">
        <table className="scheduler-table">
          <thead>
            <tr>
              <th>Name</th>
              {regions.length > 1 && <th>Region</th>}
              <th>Domain</th>
              <th>Status</th>
              <th>Scheduling</th>
              <th>Users Assigned</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {visibleContracts.map((contract) => (
              <tr key={contract.id}>
                <td>{contract.name}</td>
                {regions.length > 1 && <td>{contract.region_name}</td>}
                <td>{contract.domain_name}</td>
                <td>{contract.setup_required ? 'Setup needed' : (contract.active ? 'Active' : 'Inactive')}</td>
                <td>{contract.manual_assignment_only ? 'Manual only' : 'Optimizer'}</td>
                <td>{contract.assigned_users_count}</td>
                <td>
                  <div className="facility-actions">
                    <button type="button" onClick={() => { void openEditModal(contract) }}>
                      Edit
                    </button>
                    <button
                      type="button"
                      disabled={duplicatingContractId !== null}
                      onClick={() => {
                        setCopySource(contract)
                        setCopyRegionId(String(contract.region))
                        setCopyDomainId(String(contract.domain))
                      }}
                    >
                      {duplicatingContractId === contract.id ? 'Copying...' : 'Copy'}
                    </button>
                    <button type="button" onClick={() => toggleActive(contract)}>
                      {contract.active ? 'Deactivate' : 'Reactivate'}
                    </button>
                    <button
                      type="button"
                      className="danger"
                      disabled={contract.assigned_users_count > 0 || deletingContractId !== null}
                      title={contract.assigned_users_count > 0 ? 'Remove all assigned users before deleting this Contract.' : `Delete ${contract.name}`}
                      onClick={() => deleteContract(contract)}
                    >
                      {deletingContractId === contract.id ? 'Deleting...' : 'Delete'}
                    </button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {!visibleContracts.length && <div className="empty-state">No contracts found</div>}

      {copySource && (
        <div className="shift-modal-overlay" onClick={() => setCopySource(null)}>
          <div className="shift-modal" onClick={(event) => event.stopPropagation()}>
            <div className="shift-modal-header"><h2>Copy Contract</h2></div>
            <div className="shift-modal-body">
              <div className="request-existing-note">Copying <strong>{copySource.name}</strong> from {copySource.region_name} / {copySource.domain_name}</div>
              <label className="facility-field"><span>Destination Region</span><select value={copyRegionId} onChange={(event) => { const nextRegion = event.target.value; setCopyRegionId(nextRegion); setCopyDomainId(String(domains.find((domain) => String(domain.region) === nextRegion)?.id ?? '')) }}>{regions.map((region) => <option key={region.id} value={region.id}>{region.name}</option>)}</select></label>
              <label className="facility-field"><span>Destination Domain</span><select value={copyDomainId} onChange={(event) => setCopyDomainId(event.target.value)}>{domains.filter((domain) => String(domain.region) === copyRegionId).map((domain) => <option key={domain.id} value={domain.id}>{domain.name}</option>)}</select></label>
              <div className="request-existing-note">Users and scheduling history are not copied. A copy sent to another Region starts without Facilities or Shared Rules; select the destination Facilities when you first open it.</div>
            </div>
            <div className="shift-modal-actions"><button type="button" className="secondary" onClick={() => setCopySource(null)}>Cancel</button><button type="button" disabled={!copyDomainId || duplicatingContractId !== null} onClick={() => duplicateContract(copySource, copyDomainId)}>{duplicatingContractId ? 'Copying...' : 'Copy Contract'}</button></div>
          </div>
        </div>
      )}

      {isModalOpen && (
        <div className="shift-modal-overlay contract-modal-overlay">
          <div className="shift-modal schedule-block-modal contract-modal" onClick={(event) => event.stopPropagation()}>
            <div className="shift-modal-header">
              <h2>{editingContractId ? 'Edit Contract' : 'Create Contract'}</h2>
            </div>

            {error && <div className="facilities-error">{error}</div>}
            {saveNotice && <div className="contract-saved-banner">{saveNotice}</div>}
            {editingContractId !== null && !formState.facility_ids.length && (
              <div className="contract-setup-banner">
                Facility setup required. Select at least one Facility in this Region before assigning users or saving this Contract.
              </div>
            )}

            <div className="contract-header-grid">
              <label className="facility-field">
                <span>Name</span>
                <input
                  type="text"
                  value={formState.name}
                  onChange={(event) => setFormState((current) => ({ ...current, name: event.target.value }))}
                  placeholder="Full Time 120 Hours"
                />
              </label>

              <label className="facility-field">
                <span>Region</span>
                <select
                  value={String(domains.find((domain) => String(domain.id) === formState.domain)?.region ?? regionFilter)}
                  disabled={editingContractId !== null || regions.length <= 1}
                  onChange={(event) => {
                    const nextDomain = domains.find((domain) => String(domain.region) === event.target.value)
                    setFormState((current) => ({ ...current, domain: nextDomain ? String(nextDomain.id) : '', facility_ids: [], assigned_user_ids: [] }))
                  }}
                >
                  {regions.map((region) => <option key={region.id} value={region.id}>{region.name}</option>)}
                </select>
              </label>

              <label className="facility-field">
                <span>Domain</span>
                <select
                  value={formState.domain}
                  disabled={editingContractId !== null}
                  onChange={(event) => setFormState((current) => ({ ...current, domain: event.target.value, facility_ids: [], assigned_user_ids: [] }))}
                >
                  <option value="">Select domain</option>
                  {domains.filter((domain) => domain.region === (domains.find((item) => String(item.id) === formState.domain)?.region ?? Number(regionFilter))).map((domain) => (
                    <option key={domain.id} value={domain.id}>
                      {domain.name}
                    </option>
                  ))}
                </select>
              </label>

              <div className="contract-header-toggles">
                <label className="contract-toggle-field">
                  <span>Active</span>
                  <input
                    type="checkbox"
                    checked={formState.active}
                    onChange={(event) => setFormState((current) => ({ ...current, active: event.target.checked }))}
                  />
                </label>

                <label className="contract-toggle-field">
                  <span>Manual assignment only</span>
                  <input
                    type="checkbox"
                    checked={formState.manual_assignment_only}
                    onChange={(event) => setFormState((current) => ({ ...current, manual_assignment_only: event.target.checked }))}
                  />
                </label>
              </div>
            </div>

            {formState.manual_assignment_only && (
              <div className="facilities-error">
                Warning: Users assigned to this contract are ignored as optimization candidates. Every one of their shifts must be assigned manually. Their existing shifts remain occupied, are never moved or changed by the optimizer, and the optimizer schedules other users around them.
              </div>
            )}

            <div className="schedule-block-modal-tabs">
              <button type="button" className={activeTab === 'summary' ? 'active' : ''} onClick={() => setActiveTab('summary')}>Summary</button>
              <button type="button" className={activeTab === 'workload' ? 'active' : ''} onClick={() => setActiveTab('workload')}>Workload</button>
              <button type="button" className={activeTab === 'facilities' ? 'active' : ''} onClick={() => setActiveTab('facilities')}>Facilities</button>
              <button type="button" className={activeTab === 'shifts' ? 'active' : ''} onClick={() => setActiveTab('shifts')}>Shifts</button>
              <button type="button" className={activeTab === 'nights' ? 'active' : ''} onClick={() => setActiveTab('nights')}>Nights</button>
              <button type="button" className={activeTab === 'weekends' ? 'active' : ''} onClick={() => setActiveTab('weekends')}>Weekends</button>
              <button type="button" className={activeTab === 'users' ? 'active' : ''} onClick={() => setActiveTab('users')}>Users</button>
            </div>

            <div className="shift-modal-body">
              {activeTab === 'summary' && (
                <div className="contract-summary-grid">
                  <div className="request-existing-note">Region: {summaryLabel.regionName}</div>
                  <div className="request-existing-note">Domain: {summaryLabel.domainName}</div>
                  <div className="request-existing-note">Status: {formState.active ? 'Active' : 'Inactive'}</div>
                  <div className="request-existing-note">Scheduling: {formState.manual_assignment_only ? 'Manual assignment only' : 'Optimizer managed'}</div>
                  <div className="request-existing-note">Facilities selected: {summaryLabel.facilityCount}</div>
                  <div className="request-existing-note">Facility target rules: {summaryLabel.facilityRuleCount}</div>
                  <div className="request-existing-note">Users assigned: {summaryLabel.usersCount}</div>
                  <div className="request-existing-note">Workload period rules: {summaryLabel.workloadRuleCount}</div>
                  <div className="request-existing-note">Shift groups: {summaryLabel.shiftRuleCount}</div>
                  <div className="request-existing-note">Night period rules: {summaryLabel.nightRuleCount}</div>
                  <div className="request-existing-note">Weekend period rules: {summaryLabel.weekendRuleCount}</div>
                </div>
              )}

              {activeTab === 'workload' && (
                <div className="contract-section-stack">
                  <h3>Expected Workload Rules</h3>
                  <div className="request-existing-note">Schedule Block rules apply to the whole schedule block. Month rules are prorated when the schedule block covers only part of a month. Rolling 7 days rules evaluate every complete consecutive seven-day window inside the schedule block.</div>
                  <div className="contract-rule-grid">
                    {formState.workload_settings.period_rules.map((rule, index) => {
                      const summary = workloadRuleSummary(rule)
                      return <div key={rule.id} className="contract-rule-row">
                        <div className="request-existing-note">
                          <div><strong>Period:</strong> {workloadPeriodLabels[rule.period_type]}</div>
                          <div><strong>Units:</strong> {rule.units === 'HOURS' ? 'Hours' : 'Shifts'}</div>
                          <div><strong>Range:</strong> {rule.min_value || 'No min'}–{rule.max_value || 'No max'} {summary.units} per {summary.period}</div>
                          <div><strong>Penalty:</strong> min {rule.min_penalty_weight || '0'} / max {rule.max_penalty_weight || '0'}</div>
                          <div><strong>Effective behavior:</strong> {summary.behavior}</div>
                        </div>
                        <div className="contract-value-penalty-columns">
                          <div className="contract-minmax-stack">
                            <label className="facility-field"><span>Minimum</span><input type="number" value={rule.min_value} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: current.workload_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, min_value: event.target.value } : item) } }))} /></label>
                            <label className="facility-field"><span>Maximum</span><input type="number" value={rule.max_value} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: current.workload_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, max_value: event.target.value } : item) } }))} /></label>
                          </div>
                          <div className="contract-minmax-stack">
                            <label className="facility-field"><span>Minimum penalty</span><input type="number" value={rule.min_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: current.workload_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, min_penalty_weight: event.target.value } : item) } }))} /></label>
                            <label className="facility-field"><span>Maximum penalty</span><input type="number" value={rule.max_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: current.workload_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, max_penalty_weight: event.target.value } : item) } }))} /></label>
                          </div>
                        </div>
                        <div className="contract-rule-controls-grid">
                          <label className="facility-field"><span>Period</span><select value={rule.period_type} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: current.workload_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, period_type: event.target.value as PeriodType } : item) } }))}><option value="WEEK">Rolling 7 days</option><option value="MONTH">Month</option><option value="SCHEDULE_BLOCK">Schedule Block</option></select></label>
                          <label className="facility-field"><span>Units</span><select value={rule.units} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: current.workload_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, units: event.target.value as RuleUnits } : item) } }))}><option value="HOURS">Hours</option><option value="SHIFTS">Shifts</option></select></label>
                          <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={rule.spread_violations} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: current.workload_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, spread_violations: event.target.checked } : item) } }))} /></label>
                        </div>
                        <button type="button" className="contract-remove-button" onClick={() => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: current.workload_settings.period_rules.filter((_, itemIndex) => itemIndex !== index) } }))} disabled={formState.workload_settings.period_rules.length === 1}>Remove</button>
                      </div>
                    } )}
                  </div>
                  <button type="button" className="primary-action" onClick={() => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, period_rules: [...current.workload_settings.period_rules, makeMinMaxRule('MONTH')] } }))}>Add Workload Period Rule</button>

                  <h3>Additional Workload Rules</h3>
                  <div className="contract-additional-workload-grid">
                    <div className="contract-additional-workload-card">
                      <div className="contract-minmax-title">Time off between shifts</div>
                      <div className="contract-value-penalty-row">
                        <label className="facility-field"><span>Minimum hours</span><input type="number" value={formState.workload_settings.min_time_off_hours} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, min_time_off_hours: event.target.value } }))} /></label>
                        <label className="facility-field"><span>Penalty</span><input type="number" value={formState.workload_settings.min_time_off_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, min_time_off_penalty_weight: event.target.value } }))} /></label>
                      </div>
                      <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={formState.workload_settings.min_time_off_spread_violations} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, min_time_off_spread_violations: event.target.checked } }))} /></label>
                      <div className="contract-rule-help">Rest and recovery are soft rules. Each missing half hour adds its proportional share of the configured hourly penalty. The general minimum applies unless a shift ends inside one of the windows below. Windows may cross midnight; if windows overlap, the highest required rest applies.</div>
                      <div className="contract-end-time-rest-rules">
                        {formState.workload_settings.end_time_rest_rules.map((rule, index) => (
                          <div className="contract-end-time-rest-rule" key={rule.id}>
                            <label className="facility-field"><span>Ends from</span><input type="time" value={rule.start_time} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, end_time_rest_rules: current.workload_settings.end_time_rest_rules.map((item, itemIndex) => itemIndex === index ? { ...item, start_time: event.target.value } : item) } }))} /></label>
                            <label className="facility-field"><span>Through</span><input type="time" value={rule.end_time} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, end_time_rest_rules: current.workload_settings.end_time_rest_rules.map((item, itemIndex) => itemIndex === index ? { ...item, end_time: event.target.value } : item) } }))} /></label>
                            <label className="facility-field"><span>Hours off</span><input type="number" min="0" step="1" value={rule.minimum_hours} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, end_time_rest_rules: current.workload_settings.end_time_rest_rules.map((item, itemIndex) => itemIndex === index ? { ...item, minimum_hours: event.target.value } : item) } }))} /></label>
                            <button type="button" className="contract-remove-button" onClick={() => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, end_time_rest_rules: current.workload_settings.end_time_rest_rules.filter((_, itemIndex) => itemIndex !== index) } }))}>Remove</button>
                          </div>
                        ))}
                      </div>
                      <button type="button" className="secondary-action" onClick={() => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, end_time_rest_rules: [...current.workload_settings.end_time_rest_rules, makeEndTimeRestRule()] } }))}>Add End-Time Rest Rule</button>
                    </div>
                    <div className="contract-additional-workload-card">
                      <div className="contract-minmax-title">Circadian rhythm</div>
                      <div className="contract-value-penalty-row">
                        <label className="contract-toggle-field contract-workload-toggle"><span>Enabled</span><input type="checkbox" checked={formState.workload_settings.circadian_enabled} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, circadian_enabled: event.target.checked } }))} /></label>
                        <label className="facility-field"><span>Penalty weight</span><input type="number" value={formState.workload_settings.circadian_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, circadian_penalty_weight: event.target.value } }))} /></label>
                      </div>
                      <div className="contract-rule-help">On consecutive workdays, the next shift may start no more than one hour earlier than the prior day's shift. Minimum time off is evaluated separately.</div>
                    </div>
                    <div className="contract-additional-workload-card">
                      <div className="contract-minmax-title">Days in a row</div>
                      <div className="contract-value-penalty-columns">
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Minimum</span><input type="number" min="2" value={formState.workload_settings.min_days_in_row} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, min_days_in_row: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Maximum</span><input type="number" value={formState.workload_settings.max_days_in_row} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, max_days_in_row: event.target.value } }))} /></label>
                        </div>
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Minimum penalty</span><input type="number" value={formState.workload_settings.min_days_in_row_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, min_days_in_row_penalty_weight: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Maximum penalty</span><input type="number" value={formState.workload_settings.max_days_in_row_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, max_days_in_row_penalty_weight: event.target.value } }))} /></label>
                        </div>
                      </div>
                      <div className="contract-rule-help">Leave Minimum blank to allow solitary shifts. Enter 2 or more to penalize each work streak shorter than the selected minimum once.</div>
                      <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={formState.workload_settings.days_in_row_spread_violations} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, days_in_row_spread_violations: event.target.checked } }))} /></label>
                    </div>
                    <div className="contract-additional-workload-card">
                      <div className="contract-minmax-title">SAME SHIFT IN A ROW</div>
                      <div className="contract-value-penalty-row">
                        <label className="facility-field"><span>Maximum</span><input type="number" value={formState.workload_settings.max_same_shifts_in_row} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, max_same_shifts_in_row: event.target.value } }))} /></label>
                        <label className="facility-field"><span>Maximum penalty</span><input type="number" value={formState.workload_settings.max_same_shifts_in_row_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, max_same_shifts_in_row_penalty_weight: event.target.value } }))} /></label>
                      </div>
                      <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={formState.workload_settings.same_shifts_in_row_spread_violations} onChange={(event) => setFormState((current) => ({ ...current, workload_settings: { ...current.workload_settings, same_shifts_in_row_spread_violations: event.target.checked } }))} /></label>
                    </div>
                  </div>
                </div>
              )}

              {activeTab === 'facilities' && (
                <div className="contract-section-stack">
                  <h3>Facility Eligibility and Targets</h3>
                  <div className="request-existing-note">Selecting a Facility allows these Contract users to work there. Optional target rules guide how many shifts or hours each user should receive at that Facility.</div>
                  <div className="contract-facility-rule-list">
                    {activeFacilities.map((facility) => {
                      const checked = formState.facility_ids.includes(facility.id)
                      const facilityRule = formState.facility_settings.rules.find((rule) => rule.facility_id === facility.id)
                      return (
                        <section key={facility.id} className={`contract-facility-rule-card${checked ? ' selected' : ''}`}>
                          <label className="contract-facility-select">
                            <input
                              type="checkbox"
                              checked={checked}
                              onChange={(event) => {
                                const isSelected = event.target.checked
                                setFormState((current) => ({
                                  ...current,
                                  facility_ids: isSelected
                                    ? [...new Set([...current.facility_ids, facility.id])].sort((a, b) => a - b)
                                    : current.facility_ids.filter((id) => id !== facility.id),
                                  facility_settings: {
                                    rules: isSelected
                                      ? current.facility_settings.rules.some((rule) => rule.facility_id === facility.id)
                                        ? current.facility_settings.rules
                                        : [...current.facility_settings.rules, makeFacilityRule(facility.id)]
                                      : current.facility_settings.rules.filter((rule) => rule.facility_id !== facility.id),
                                  },
                                }))
                              }}
                            />
                            <span>{facility.name}</span>
                            <small>{checked ? 'Eligible' : 'Not eligible'}</small>
                          </label>
                          {checked && facilityRule && <div className="contract-facility-periods">
                            {!facilityRule.period_rules.length && <div className="contract-facility-empty-target">Eligible with no minimum or maximum target.</div>}
                            {facilityRule.period_rules.map((rule, index) => {
                              const updateRule = (changes: Partial<MinMaxRule>) => setFormState((current) => ({
                                ...current,
                                facility_settings: {
                                  rules: current.facility_settings.rules.map((item) => item.facility_id === facility.id
                                    ? { ...item, period_rules: item.period_rules.map((periodRule, periodIndex) => periodIndex === index ? { ...periodRule, ...changes } : periodRule) }
                                    : item),
                                },
                              }))
                              return <div key={rule.id} className="contract-rule-row compact-facility-rule">
                                <div className="contract-facility-target-grid">
                                  <label className="facility-field facility-target-period"><span>Period</span><select value={rule.period_type} onChange={(event) => updateRule({ period_type: event.target.value as PeriodType })}><option value="WEEK">Rolling 7 days</option><option value="MONTH">Month</option><option value="SCHEDULE_BLOCK">Schedule Block</option></select></label>
                                  <label className="facility-field facility-target-units"><span>Units</span><select value={rule.units} onChange={(event) => updateRule({ units: event.target.value as RuleUnits })}><option value="SHIFTS">Shifts</option><option value="HOURS">Hours</option></select></label>
                                  <label className="facility-field facility-target-minimum"><span>Minimum</span><input type="number" min="0" value={rule.min_value} onChange={(event) => updateRule({ min_value: event.target.value })} /></label>
                                  <label className="facility-field facility-target-minimum-penalty"><span>Minimum penalty</span><input type="number" min="0" value={rule.min_penalty_weight} onChange={(event) => updateRule({ min_penalty_weight: event.target.value })} /></label>
                                  <label className="facility-field facility-target-maximum"><span>Maximum</span><input type="number" min="0" value={rule.max_value} onChange={(event) => updateRule({ max_value: event.target.value })} /></label>
                                  <label className="facility-field facility-target-maximum-penalty"><span>Maximum penalty</span><input type="number" min="0" value={rule.max_penalty_weight} onChange={(event) => updateRule({ max_penalty_weight: event.target.value })} /></label>
                                  <label className="inline-checkbox-field facility-target-spread"><span>Spread violations</span><input type="checkbox" checked={rule.spread_violations} onChange={(event) => updateRule({ spread_violations: event.target.checked })} /></label>
                                  <button type="button" className="contract-remove-button" onClick={() => setFormState((current) => ({ ...current, facility_settings: { rules: current.facility_settings.rules.map((item) => item.facility_id === facility.id ? { ...item, period_rules: item.period_rules.filter((_, periodIndex) => periodIndex !== index) } : item) } }))}>Remove</button>
                                </div>
                              </div>
                            })}
                            <button type="button" className="primary-action contract-add-facility-period" onClick={() => setFormState((current) => ({ ...current, facility_settings: { rules: current.facility_settings.rules.map((item) => item.facility_id === facility.id ? { ...item, period_rules: [...item.period_rules, { ...makeMinMaxRule('MONTH'), units: 'SHIFTS' }] } : item) } }))}>Add Period Rule</button>
                          </div>}
                        </section>
                      )
                    })}
                  </div>
                  {!activeFacilities.length && <div className="empty-state">No active facilities found.</div>}
                </div>
              )}

              {activeTab === 'shifts' && (
                <div className="contract-section-stack">
                  <h3>Shift Rules</h3>
                  <div className="request-existing-note contract-shift-rule-guidance"><strong>Before adding a Contract-specific rule:</strong> If this rule may be used by more than one Contract, consider creating it under Custom Shared Rules instead.</div>
                  {!!formState.shared_rules.length && (
                    <div className="contract-section-stack">
                      <h4>Shared Rules used by this contract</h4>
                      {formState.shared_rules.map((sharedRule) => (
                        <div key={sharedRule.id} className="contract-shift-card shared-rule-contract-card">
                          <div className="contract-shift-card-header">
                            <div>
                              <strong>{sharedRule.name}</strong>
                              <div className="table-subtext">
                                {sharedRule.active && sharedRule.enabled ? 'Active' : 'Inactive'} · {sharedRule.period_type === 'SCHEDULE_BLOCK' ? 'Schedule Block' : sharedRule.period_type === 'MONTH' ? 'Month' : 'Rolling 7 days'} · {sharedRule.units === 'HOURS' ? 'Hours' : 'Shifts'} · Spread {sharedRule.spread_violations ? 'on' : 'off'}
                              </div>
                            </div>
                            <div className="shared-rule-contract-actions">
                              <span className="shared-rule-readonly-badge">Shared Rule</span>
                              <button type="button" onClick={() => setFormState((current) => ({
                                ...current,
                                shared_rules: current.shared_rules.map((rule) => rule.id === sharedRule.id
                                  ? { ...rule, enabled: !rule.enabled }
                                  : rule),
                              }))}>{sharedRule.enabled ? 'Disable for this Contract' : 'Enable for this Contract'}</button>
                            </div>
                          </div>
                          <div className="request-existing-note">
                            {sharedRule.shift_templates.length
                              ? sharedRule.shift_templates.map((template) => `${template.name} (${template.facility_name})`).join(', ')
                              : 'No eligible shifts in this contract.'}
                          </div>
                          <div className="shared-rule-contract-limits">
                          <div className="contract-value-penalty-columns">
                            <div className="contract-minmax-stack">
                              <label className="facility-field"><span>Minimum</span><input type="number" min="0" step="1" value={sharedRule.min_value} onChange={(event) => setFormState((current) => ({ ...current, shared_rules: current.shared_rules.map((rule) => rule.id === sharedRule.id ? { ...rule, min_value: event.target.value } : rule) }))} /></label>
                              <label className="facility-field"><span>Maximum</span><input type="number" min="0" step="1" value={sharedRule.max_value} onChange={(event) => setFormState((current) => ({ ...current, shared_rules: current.shared_rules.map((rule) => rule.id === sharedRule.id ? { ...rule, max_value: event.target.value } : rule) }))} /></label>
                            </div>
                            <div className="contract-minmax-stack">
                              <label className="facility-field"><span>Minimum penalty</span><input type="number" min="0" step="1" value={sharedRule.min_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, shared_rules: current.shared_rules.map((rule) => rule.id === sharedRule.id ? { ...rule, min_penalty_weight: event.target.value } : rule) }))} /></label>
                              <label className="facility-field"><span>Maximum penalty</span><input type="number" min="0" step="1" value={sharedRule.max_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, shared_rules: current.shared_rules.map((rule) => rule.id === sharedRule.id ? { ...rule, max_penalty_weight: event.target.value } : rule) }))} /></label>
                            </div>
                          </div>
                          <div className="shared-rule-optional-streak">
                            <div className="shared-rule-optional-heading"><strong>Same shifts in a row</strong><span>Optional</span></div>
                            <div className="contract-value-penalty-row">
                              <label className="facility-field"><span>Maximum</span><input type="number" min="1" step="1" value={sharedRule.max_same_shifts_in_row} onChange={(event) => setFormState((current) => ({ ...current, shared_rules: current.shared_rules.map((rule) => rule.id === sharedRule.id ? { ...rule, max_same_shifts_in_row: event.target.value } : rule) }))} /></label>
                              <label className="facility-field"><span>Maximum penalty</span><input type="number" min="0" step="1" value={sharedRule.max_same_shifts_in_row_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, shared_rules: current.shared_rules.map((rule) => rule.id === sharedRule.id ? { ...rule, max_same_shifts_in_row_penalty_weight: event.target.value } : rule) }))} /></label>
                            </div>
                          </div>
                          <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={sharedRule.spread_violations} onChange={(event) => setFormState((current) => ({ ...current, shared_rules: current.shared_rules.map((rule) => rule.id === sharedRule.id ? { ...rule, spread_violations: event.target.checked } : rule) }))} /></label>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                  {!formState.facility_ids.length && (
                    <div className="request-existing-note">Select facilities first.</div>
                  )}
                  {!formState.shift_settings.rules.length && (
                    <div className="empty-state">No contract-specific Shift Rules.</div>
                  )}
                  {formState.shift_settings.rules.map((shiftRule, shiftIndex) => (
                    <div key={shiftRule.id} className="contract-shift-card">
                      <div className="contract-shift-card-header">
                        <label className="facility-field">
                          <span>Rule label</span>
                          <input
                            type="text"
                            value={shiftRule.label}
                            placeholder="Nocturnist set"
                            onChange={(event) => setFormState((current) => ({
                              ...current,
                              shift_settings: {
                                ...current.shift_settings,
                                rules: current.shift_settings.rules.map((item, itemIndex) => (
                                  itemIndex === shiftIndex ? { ...item, label: event.target.value } : item
                                )),
                              },
                            }))}
                          />
                        </label>
                        <button
                          type="button"
                          className="contract-remove-button"
                          onClick={() => setFormState((current) => ({
                            ...current,
                            shift_settings: {
                              ...current.shift_settings,
                              rules: current.shift_settings.rules.filter((_, itemIndex) => itemIndex !== shiftIndex),
                            },
                          }))}
                        >
                          Remove rule group
                        </button>
                      </div>

                      <div className="request-template-list">
                        {templatesForSelectedFacilities.map((template) => {
                          const checked = shiftRule.shift_template_ids.includes(template.id)
                          return (
                            <label key={template.id} className="day-option">
                              <input
                                type="checkbox"
                                checked={checked}
                                onChange={(event) => {
                                  setFormState((current) => ({
                                    ...current,
                                    shift_settings: {
                                      ...current.shift_settings,
                                      rules: current.shift_settings.rules.map((item, itemIndex) => {
                                        if (itemIndex !== shiftIndex) {
                                          return item
                                        }

                                        const nextTemplateIds = new Set(item.shift_template_ids)
                                        if (event.target.checked) {
                                          nextTemplateIds.add(template.id)
                                        } else {
                                          nextTemplateIds.delete(template.id)
                                        }

                                        return {
                                          ...item,
                                          shift_template_ids: Array.from(nextTemplateIds).sort((a, b) => a - b),
                                        }
                                      }),
                                    },
                                  }))
                                }}
                              />
                              <span>{template.name} ({template.facility_name})</span>
                            </label>
                          )
                        })}
                        {!!formState.facility_ids.length && !templatesForSelectedFacilities.length && (
                          <div className="request-existing-note">No active shift templates found for the selected facilities.</div>
                        )}
                      </div>

                      <div className="contract-rule-grid">
                        {shiftRule.period_rules.map((rule, periodIndex) => {
                          const inARow = rule.period_type === 'IN_A_ROW'
                          const anotherInARowRuleExists = shiftRule.period_rules.some(
                            (candidate, candidateIndex) => candidateIndex !== periodIndex && candidate.period_type === 'IN_A_ROW',
                          )
                          const updateRule = (changes: Partial<MinMaxRule>) => setFormState((current) => ({
                            ...current,
                            shift_settings: {
                              ...current.shift_settings,
                              rules: current.shift_settings.rules.map((item, itemIndex) => itemIndex === shiftIndex
                                ? {
                                  ...item,
                                  period_rules: item.period_rules.map((periodRule, targetPeriodIndex) => targetPeriodIndex === periodIndex
                                    ? { ...periodRule, ...changes }
                                    : periodRule),
                                }
                                : item),
                            },
                          }))
                          return <div key={rule.id} className="contract-rule-row">
                            <div className="contract-value-penalty-columns">
                              <div className="contract-minmax-stack">
                                <label className="facility-field"><span>Minimum</span><input type="number" value={rule.min_value} disabled={inARow} placeholder={inARow ? 'Not used' : undefined} onChange={(event) => updateRule({ min_value: event.target.value })} /></label>
                                <label className="facility-field"><span>Maximum</span><input type="number" min={inARow ? 1 : 0} value={rule.max_value} onChange={(event) => updateRule({ max_value: event.target.value })} /></label>
                              </div>
                              <div className="contract-minmax-stack">
                                <label className="facility-field"><span>Minimum penalty</span><input type="number" value={rule.min_penalty_weight} disabled={inARow} placeholder={inARow ? 'Not used' : undefined} onChange={(event) => updateRule({ min_penalty_weight: event.target.value })} /></label>
                                <label className="facility-field"><span>Maximum penalty</span><input type="number" min="0" value={rule.max_penalty_weight} onChange={(event) => updateRule({ max_penalty_weight: event.target.value })} /></label>
                              </div>
                            </div>
                            <div className="contract-rule-controls-grid">
                              <label className="facility-field"><span>Period</span><select value={rule.period_type} onChange={(event) => {
                                const periodType = event.target.value as PeriodType
                                updateRule(periodType === 'IN_A_ROW'
                                  ? { period_type: periodType, units: 'SHIFTS', min_value: '', min_penalty_weight: '' }
                                  : { period_type: periodType })
                              }}><option value="WEEK">Rolling 7 days</option><option value="MONTH">Month</option><option value="SCHEDULE_BLOCK">Schedule Block</option><option value="IN_A_ROW" disabled={anotherInARowRuleExists}>In a row</option></select></label>
                              <label className="facility-field"><span>Units</span><select value={rule.units} disabled={inARow} onChange={(event) => updateRule({ units: event.target.value as RuleUnits })}><option value="HOURS">Hours</option><option value="SHIFTS">Shifts</option></select></label>
                              <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={rule.spread_violations} onChange={(event) => updateRule({ spread_violations: event.target.checked })} /></label>
                            </div>
                            {inARow && <div className="contract-rule-help">Counts adjacent calendar dates assigned from the selected shifts. Select one shift when the limit should apply to that exact shift.</div>}
                            <button type="button" className="contract-remove-button" onClick={() => setFormState((current) => ({ ...current, shift_settings: { ...current.shift_settings, rules: current.shift_settings.rules.map((item, itemIndex) => itemIndex === shiftIndex ? { ...item, period_rules: item.period_rules.filter((_, targetPeriodIndex) => targetPeriodIndex !== periodIndex) } : item) } }))}>Remove</button>
                          </div>
                        })}
                      </div>

                      <button
                        type="button"
                        className="primary-action"
                        onClick={() => setFormState((current) => ({
                          ...current,
                          shift_settings: {
                            ...current.shift_settings,
                            rules: current.shift_settings.rules.map((item, itemIndex) => (
                              itemIndex === shiftIndex
                                ? { ...item, period_rules: [...item.period_rules, cloneRule(makeMinMaxRule('MONTH'))] }
                                : item
                            )),
                          },
                        }))}
                      >
                        Add Period Rule To Group
                      </button>
                    </div>
                  ))}

                  <button type="button" className="primary-action" onClick={() => setFormState((current) => ({ ...current, shift_settings: { ...current.shift_settings, rules: [...current.shift_settings.rules, makeShiftRule()] } }))}>
                    Add Shift Rule Group
                  </button>
                </div>
              )}

              {activeTab === 'nights' && (
                <div className="contract-section-stack">
                  <h3>Night Rules</h3>
                  <div className="contract-rule-grid">
                    {formState.night_settings.period_rules.map((rule, index) => (
                      <div key={rule.id} className="contract-rule-row">
                        <div className="contract-value-penalty-columns">
                          <div className="contract-minmax-stack">
                            <label className="facility-field"><span>Minimum night shifts</span><input type="number" value={rule.min_shifts} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, period_rules: current.night_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, min_shifts: event.target.value } : item) } }))} /></label>
                            <label className="facility-field"><span>Maximum night shifts</span><input type="number" value={rule.max_shifts} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, period_rules: current.night_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, max_shifts: event.target.value } : item) } }))} /></label>
                          </div>
                          <div className="contract-minmax-stack">
                            <label className="facility-field"><span>Minimum penalty</span><input type="number" value={rule.min_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, period_rules: current.night_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, min_penalty_weight: event.target.value } : item) } }))} /></label>
                            <label className="facility-field"><span>Maximum penalty</span><input type="number" value={rule.max_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, period_rules: current.night_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, max_penalty_weight: event.target.value } : item) } }))} /></label>
                          </div>
                        </div>
                        <div className="contract-rule-controls-grid">
                          <label className="facility-field"><span>Period</span><select value={rule.period_type} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, period_rules: current.night_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, period_type: event.target.value as PeriodType } : item) } }))}><option value="WEEK">Rolling 7 days</option><option value="MONTH">Month</option><option value="SCHEDULE_BLOCK">Schedule Block</option></select></label>
                          <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={rule.spread_violations} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, period_rules: current.night_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, spread_violations: event.target.checked } : item) } }))} /></label>
                        </div>
                        <button type="button" className="contract-remove-button" onClick={() => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, period_rules: current.night_settings.period_rules.filter((_, itemIndex) => itemIndex !== index) } }))} disabled={formState.night_settings.period_rules.length === 1}>Remove</button>
                      </div>
                    ))}
                  </div>
                  <button type="button" className="primary-action" onClick={() => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, period_rules: [...current.night_settings.period_rules, makeNightRule('MONTH')] } }))}>Add Night Period Rule</button>

                  <div className="contract-additional-workload-grid">
                    <div className="contract-additional-workload-card">
                      <div className="contract-minmax-title">Consecutive night shifts</div>
                      <div className="contract-value-penalty-columns">
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Minimum</span><input type="number" value={formState.night_settings.min_consecutive_night_shifts} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, min_consecutive_night_shifts: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Maximum</span><input type="number" value={formState.night_settings.max_consecutive_night_shifts} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, max_consecutive_night_shifts: event.target.value } }))} /></label>
                        </div>
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Minimum penalty</span><input type="number" value={formState.night_settings.min_consecutive_night_shifts_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, min_consecutive_night_shifts_penalty_weight: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Maximum penalty</span><input type="number" value={formState.night_settings.max_consecutive_night_shifts_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, max_consecutive_night_shifts_penalty_weight: event.target.value } }))} /></label>
                        </div>
                      </div>
                      <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={formState.night_settings.consecutive_night_shifts_spread_violations} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, consecutive_night_shifts_spread_violations: event.target.checked } }))} /></label>
                    </div>
                    <div className="contract-additional-workload-card">
                      <div className="contract-minmax-title">Night-block recovery</div>
                      <div className="contract-value-penalty-columns">
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Days before non-night shift</span><input type="number" value={formState.night_settings.days_off_after_night_block} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, days_off_after_night_block: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Days before next night block</span><input type="number" value={formState.night_settings.days_off_before_next_night_shift} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, days_off_before_next_night_shift: event.target.value } }))} /></label>
                        </div>
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Non-night penalty per missing day</span><input type="number" value={formState.night_settings.days_off_after_night_block_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, days_off_after_night_block_penalty_weight: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Next night-block penalty per missing day</span><input type="number" value={formState.night_settings.days_off_before_next_night_shift_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, days_off_before_next_night_shift_penalty_weight: event.target.value } }))} /></label>
                        </div>
                      </div>
                      <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={formState.night_settings.night_block_recovery_spread_violations} onChange={(event) => setFormState((current) => ({ ...current, night_settings: { ...current.night_settings, night_block_recovery_spread_violations: event.target.checked } }))} /></label>
                    </div>
                  </div>
                </div>
              )}

              {activeTab === 'weekends' && (
                <div className="contract-section-stack">
                  <h3>Weekend Rules</h3>
                  <div className="contract-rule-grid">
                    {formState.weekend_settings.period_rules.map((rule, index) => (
                      <div key={rule.id} className="contract-rule-row">
                        <div className="contract-value-penalty-columns">
                          <div className="contract-minmax-stack">
                            <label className="facility-field"><span>Minimum weekend volume</span><input type="number" value={rule.min_volume} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, period_rules: current.weekend_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, min_volume: event.target.value } : item) } }))} /></label>
                            <label className="facility-field"><span>Maximum weekend volume</span><input type="number" value={rule.max_volume} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, period_rules: current.weekend_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, max_volume: event.target.value } : item) } }))} /></label>
                          </div>
                          <div className="contract-minmax-stack">
                            <label className="facility-field"><span>Minimum penalty</span><input type="number" value={rule.min_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, period_rules: current.weekend_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, min_penalty_weight: event.target.value } : item) } }))} /></label>
                            <label className="facility-field"><span>Maximum penalty</span><input type="number" value={rule.max_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, period_rules: current.weekend_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, max_penalty_weight: event.target.value } : item) } }))} /></label>
                          </div>
                        </div>
                        <div className="contract-rule-controls-grid">
                          <label className="facility-field"><span>Period</span><select value={rule.period_type} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, period_rules: current.weekend_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, period_type: event.target.value as 'MONTH' | 'SCHEDULE_BLOCK' } : item) } }))}><option value="MONTH">Month</option><option value="SCHEDULE_BLOCK">Schedule Block</option></select></label>
                          <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={rule.spread_violations} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, period_rules: current.weekend_settings.period_rules.map((item, itemIndex) => itemIndex === index ? { ...item, spread_violations: event.target.checked } : item) } }))} /></label>
                        </div>
                        <button type="button" className="contract-remove-button" onClick={() => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, period_rules: current.weekend_settings.period_rules.filter((_, itemIndex) => itemIndex !== index) } }))} disabled={formState.weekend_settings.period_rules.length === 1}>Remove</button>
                      </div>
                    ))}
                  </div>
                  <button type="button" className="primary-action" onClick={() => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, period_rules: [...current.weekend_settings.period_rules, makeWeekendRule('SCHEDULE_BLOCK')] } }))}>Add Weekend Period Rule</button>

                  <div className="contract-section-stack">
                    <h3>Consecutive Weekends</h3>
                    <div className="contract-rule-row">
                      <div className="contract-value-penalty-columns">
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Minimum consecutive weekends</span><input type="number" value={formState.weekend_settings.min_consecutive_weekends} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, min_consecutive_weekends: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Maximum consecutive weekends</span><input type="number" value={formState.weekend_settings.max_consecutive_weekends} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, max_consecutive_weekends: event.target.value } }))} /></label>
                        </div>
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Minimum penalty</span><input type="number" value={formState.weekend_settings.min_consecutive_weekends_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, min_consecutive_weekends_penalty_weight: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Maximum penalty</span><input type="number" value={formState.weekend_settings.max_consecutive_weekends_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, max_consecutive_weekends_penalty_weight: event.target.value } }))} /></label>
                        </div>
                      </div>
                      <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={formState.weekend_settings.consecutive_weekends_spread_violations} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, consecutive_weekends_spread_violations: event.target.checked } }))} /></label>
                    </div>

                    <h3>Consecutive Weekend Shifts</h3>
                    <div className="contract-rule-row">
                      <div className="contract-value-penalty-columns">
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Minimum consecutive weekend shifts</span><input type="number" value={formState.weekend_settings.min_consecutive_weekend_shifts} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, min_consecutive_weekend_shifts: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Maximum consecutive weekend shifts</span><input type="number" value={formState.weekend_settings.max_consecutive_weekend_shifts} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, max_consecutive_weekend_shifts: event.target.value } }))} /></label>
                        </div>
                        <div className="contract-minmax-stack">
                          <label className="facility-field"><span>Minimum penalty</span><input type="number" value={formState.weekend_settings.min_consecutive_weekend_shifts_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, min_consecutive_weekend_shifts_penalty_weight: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Maximum penalty</span><input type="number" value={formState.weekend_settings.max_consecutive_weekend_shifts_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, max_consecutive_weekend_shifts_penalty_weight: event.target.value } }))} /></label>
                        </div>
                      </div>
                      <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={formState.weekend_settings.consecutive_weekend_shifts_spread_violations} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, consecutive_weekend_shifts_spread_violations: event.target.checked } }))} /></label>
                    </div>

                    <div className="contract-input-grid">
                      <label className="inline-checkbox-field"><span>Do not work Friday night before weekend off</span><input type="checkbox" checked={formState.weekend_settings.block_friday_night_before_weekend_off} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, block_friday_night_before_weekend_off: event.target.checked } }))} /></label>
                      <label className="facility-field"><span>Friday night weekend-off rule penalty</span><input type="number" value={formState.weekend_settings.block_friday_night_before_weekend_off_penalty_weight} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, block_friday_night_before_weekend_off_penalty_weight: event.target.value } }))} /></label>
                      <label className="inline-checkbox-field"><span>Spread violations</span><input type="checkbox" checked={formState.weekend_settings.friday_night_before_weekend_off_spread_violations} onChange={(event) => setFormState((current) => ({ ...current, weekend_settings: { ...current.weekend_settings, friday_night_before_weekend_off_spread_violations: event.target.checked } }))} /></label>
                    </div>
                  </div>
                </div>
              )}

              {activeTab === 'users' && (
                <div className="contract-section-stack">
                  <h3>Assign Users In Domain</h3>
                  <div className="request-template-list">
                    {usersForSelectedDomain.map((physician) => {
                      const checked = formState.assigned_user_ids.includes(physician.id)
                      const assignedUser = editingContractId === null
                        ? undefined
                        : contracts.find((contract) => contract.id === editingContractId)?.assigned_users.find((user) => user.id === physician.id)
                      const checkboxId = `contract-user-${physician.id}`
                      return (
                        <div key={physician.id} className="contract-user-assignment-row">
                          <div className="day-option">
                            <input
                              id={checkboxId}
                              type="checkbox"
                              checked={checked}
                              onChange={(event) => {
                                setFormState((current) => {
                                  const next = new Set(current.assigned_user_ids)
                                  if (event.target.checked) {
                                    next.add(physician.id)
                                  } else {
                                    next.delete(physician.id)
                                  }
                                  return {
                                    ...current,
                                    assigned_user_ids: Array.from(next).sort((a, b) => a - b),
                                  }
                                })
                              }}
                            />
                            {assignedUser?.assignment_id
                              ? <button type="button" className="link-button" onClick={() => setOverrideAssignmentId(assignedUser.assignment_id)}>{physicianLabel(physician)}</button>
                              : <label htmlFor={checkboxId}>{physicianLabel(physician)}</label>}
                          </div>
                          {assignedUser?.has_overrides && <span className="contract-override-badge">{assignedUser.override_count} override{assignedUser.override_count === 1 ? '' : 's'}</span>}
                          {checked && assignedUser?.assignment_id && <button type="button" className="secondary" onClick={() => setOverrideAssignmentId(assignedUser.assignment_id)}>{assignedUser.has_overrides ? 'View / Edit Overrides' : 'Add Override'}</button>}
                        </div>
                      )
                    })}
                  </div>

                  <h3>Request Settings</h3>
                  <div className="contract-request-group">
                    <h4>Allowed Request Types</h4>
                    <div className="contract-request-allowed-grid">
                      <label className="contract-request-allowed-item"><input type="checkbox" checked={formState.request_settings.allow_day_off} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, allow_day_off: event.target.checked } }))} /><span>Day Off allowed</span></label>
                      <label className="contract-request-allowed-item"><input type="checkbox" checked={formState.request_settings.allow_shift_off} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, allow_shift_off: event.target.checked } }))} /><span>Shift Off allowed</span></label>
                      <label className="contract-request-allowed-item"><input type="checkbox" checked={formState.request_settings.allow_day_on} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, allow_day_on: event.target.checked } }))} /><span>Day On allowed</span></label>
                      <label className="contract-request-allowed-item"><input type="checkbox" checked={formState.request_settings.allow_shift_on} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, allow_shift_on: event.target.checked } }))} /><span>Shift On allowed</span></label>
                    </div>
                  </div>

                  <div className="contract-request-group">
                    <h4>Priority Settings</h4>
                    <div className="contract-priority-grid">
                      <section className="contract-priority-card">
                        <h5>Low</h5>
                        <div className="contract-value-penalty-row">
                          <label className="facility-field"><span>Maximum</span><input type="number" value={formState.request_settings.low_request_limit} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, low_request_limit: event.target.value } }))} disabled={formState.request_settings.low_request_unlimited} /></label>
                          <label className="facility-field"><span>Penalty{formState.request_penalty_shared_fields.includes('weight_low') ? ' · Shared' : ''}</span><input type="number" value={formState.request_settings.weight_low} disabled={formState.request_penalty_shared_fields.includes('weight_low')} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, weight_low: event.target.value } }))} /></label>
                        </div>
                        <label className="contract-request-allowed-item contract-priority-low-unlimited"><input type="checkbox" checked={formState.request_settings.low_request_unlimited} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, low_request_unlimited: event.target.checked } }))} /><span>Unlimited</span></label>
                      </section>
                      <section className="contract-priority-card">
                        <h5>Medium</h5>
                        <div className="contract-value-penalty-row">
                          <label className="facility-field"><span>Maximum</span><input type="number" value={formState.request_settings.medium_request_limit} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, medium_request_limit: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Penalty{formState.request_penalty_shared_fields.includes('weight_medium') ? ' · Shared' : ''}</span><input type="number" value={formState.request_settings.weight_medium} disabled={formState.request_penalty_shared_fields.includes('weight_medium')} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, weight_medium: event.target.value } }))} /></label>
                        </div>
                      </section>
                      <section className="contract-priority-card">
                        <h5>High</h5>
                        <div className="contract-value-penalty-row">
                          <label className="facility-field"><span>Maximum</span><input type="number" value={formState.request_settings.high_request_limit} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, high_request_limit: event.target.value } }))} /></label>
                          <label className="facility-field"><span>Penalty{formState.request_penalty_shared_fields.includes('weight_high') ? ' · Shared' : ''}</span><input type="number" value={formState.request_settings.weight_high} disabled={formState.request_penalty_shared_fields.includes('weight_high')} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, weight_high: event.target.value } }))} /></label>
                        </div>
                      </section>
                      <section className="contract-priority-card contract-priority-single-rule">
                        <h5>Weekend</h5>
                        <label className="facility-field"><span>Maximum</span><input type="number" value={formState.request_settings.weekend_request_limit} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, weekend_request_limit: event.target.value } }))} /></label>
                      </section>
                      <section className="contract-priority-card contract-priority-single-rule contract-priority-admin-card">
                        <h5>Fixed</h5>
                        <label className="facility-field"><span>Penalty{formState.request_penalty_shared_fields.includes('weight_fixed') ? ' · Shared' : ''}</span><input type="number" value={formState.request_settings.weight_fixed} disabled={formState.request_penalty_shared_fields.includes('weight_fixed')} onChange={(event) => setFormState((current) => ({ ...current, request_settings: { ...current.request_settings, weight_fixed: event.target.value } }))} /></label>
                        <small>Admin only</small>
                      </section>
                    </div>
                    <p className="contract-rule-help contract-request-weekend-help">A weekend request also counts toward its selected priority maximum. Its penalty comes from that priority; Weekend has no separate penalty.</p>
                  </div>
                </div>
              )}
            </div>

            <div className="shift-modal-actions">
              <button className="secondary" type="button" onClick={closeModal}>Back to Contract List</button>
              <button type="button" onClick={saveContract} disabled={isSaving}>{isSaving ? 'Saving...' : 'Save Contract'}</button>
            </div>
          </div>
        </div>
      )}
      {overrideAssignmentId !== null && (
        <UserOverrideModal
          assignmentId={overrideAssignmentId}
          onClose={() => setOverrideAssignmentId(null)}
          onSaved={() => loadContracts(showInactive, regionFilter, domainFilter)}
        />
      )}
    </div>
  )
}
