import React, { useEffect, useMemo, useRef, useState } from 'react'
import { API_BASE } from '../api'

type BuildStatus = 'PRE_BUILD' | 'BUILD' | 'PREVIEW' | 'ARCHIVE'
type RequestScope = 'USER' | 'ADMIN'
type StoredRequestType = 'DAY_OFF' | 'SHIFT_OFF' | 'DAY_ON' | 'SHIFT_ON'
type RequestType = 'NONE' | StoredRequestType
type Weight = 'LOW' | 'MEDIUM' | 'HIGH' | 'FIXED'
type BulkPatternMode = 'SELECTED' | 'EVERY' | 'NTH' | 'REMAINING'
type CalendarRequestView = 'INDIVIDUAL' | 'BULK' | 'ALL'
type BulkRecipientTab = 'USERS' | 'GROUPS'

type ScheduleBlockSummary = {
  id: number
  start_date: string
  end_date: string
  build_status: BuildStatus
  user_request_blocked_dates: string[]
}

type PhysicianChoice = {
  id: number
  name: string
}

type RequestGroupMember = {
  domain_membership_id: number
  physician_id: number | null
  name: string
  eligible: boolean
  excluded_reason: string
}

type RequestGroup = {
  id: number
  name: string
  revision: number
  needs_attention: boolean
  member_count: number
  eligible_member_count: number
  member_physician_ids: number[]
  members: RequestGroupMember[]
}

type BulkPreview = {
  can_save: boolean
  selected_groups: Array<{ id: number; name: string; revision: number }>
  group_revisions: Record<string, number>
  individual_recipient_count: number
  recipient_count: number
  recipients: PhysicianChoice[]
  excluded_users: Array<{ group_id: number; group_name: string; name: string; reason: string }>
  dates: string[]
  date_count: number
  request_count: number
  request_scope: RequestScope
  request_type: StoredRequestType
  weight: Weight
  duplicate_requests: Array<{
    request_id: number
    physician_id: number
    physician_name: string
    date: string
    request_scope: RequestScope
    request_type: StoredRequestType
    weight: Weight
  }>
  skipped_requests: Array<{
    physician_id: number
    physician_name: string
    date: string
    message: string
  }>
  validation_conflicts: Array<{
    physician_id: number
    physician_name: string
    date: string
    message: string
  }>
}

type RequestItem = {
  id: number
  physician: number
  physician_name: string
  date: string
  request_scope: RequestScope
  request_type: StoredRequestType
  weight: Weight
  shift_template_ids: number[]
  shift_template_details: Array<{
    id: number
    name: string
    facility_name: string
    weekend_days: string[]
  }>
}

type ShiftTemplateOption = {
  id: number
  name: string
  facility_name: string
  facility_sort_order: number
  start_time: string
  end_time: string
  active_days_of_week: string[]
  weekend_days: string[]
  night_shift: boolean
}

type RequestContextResponse = {
  schedule_block: ScheduleBlockSummary
  can_manage_requests: boolean
  can_manage_fixed_requests: boolean
  is_scheduler_or_admin: boolean
  selected_physician_id: number | null
  physicians: PhysicianChoice[]
  requests: RequestItem[]
  visible_requests: RequestItem[]
  shift_templates: ShiftTemplateOption[]
  bulk_shift_templates: ShiftTemplateOption[]
  request_policy: RequestPolicy | null
  request_counters: Record<RequestCounterKey, RequestCounter>
  request_totals?: Record<RequestScope, Record<RequestTotalKey, number>>
  request_groups: RequestGroup[]
}

type RequestCounterKey = 'HIGH' | 'MEDIUM' | 'LOW' | 'WEEKEND'
type RequestTotalKey = Weight | 'WEEKEND'

type RequestCounter = {
  used: number
  limit: number | null
  unlimited: boolean
}

type RequestPolicy = {
  contract_id: number | null
  contract_name: string | null
  allowed_request_types: StoredRequestType[]
  eligible_facility_ids: number[] | null
  limits: Record<RequestCounterKey, number | null>
  low_unlimited: boolean
}

type BlockProp = {
  id: number
  start_date: string
  end_date: string
  build_status: BuildStatus
}

type Props = {
  block: BlockProp
  forceUserView?: boolean
  physicianId?: number | null
}


const REQUEST_TYPES: Array<{ value: RequestType; label: string }> = [
  { value: 'NONE', label: 'None' },
  { value: 'DAY_OFF', label: 'Day Off' },
  { value: 'SHIFT_OFF', label: 'Shift Off' },
  { value: 'DAY_ON', label: 'Day On' },
  { value: 'SHIFT_ON', label: 'Shift On' },
]

const WEIGHTS: Array<{ value: Weight; label: string }> = [
  { value: 'LOW', label: 'Low' },
  { value: 'MEDIUM', label: 'Medium' },
  { value: 'HIGH', label: 'High' },
  { value: 'FIXED', label: 'Fixed' },
]

const WEIGHT_SORT_ORDER: Record<Weight, number> = {
  FIXED: 0,
  HIGH: 1,
  MEDIUM: 2,
  LOW: 3,
}

const WEIGHT_ABBREVIATION: Record<Weight, string> = {
  FIXED: 'F',
  HIGH: 'H',
  MEDIUM: 'M',
  LOW: 'L',
}

const DAY_NAMES = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']

function parseIsoDateToUtc(value: string) {
  const [year, month, day] = value.split('-').map(Number)
  return new Date(Date.UTC(year, month - 1, day))
}

function toIsoDateUtc(value: Date) {
  const year = value.getUTCFullYear()
  const month = String(value.getUTCMonth() + 1).padStart(2, '0')
  const day = String(value.getUTCDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

function addDaysUtc(value: Date, days: number) {
  const copy = new Date(value.getTime())
  copy.setUTCDate(copy.getUTCDate() + days)
  return copy
}

function startOfMonthUtc(value: Date) {
  return new Date(Date.UTC(value.getUTCFullYear(), value.getUTCMonth(), 1))
}

function endOfMonthUtc(value: Date) {
  return new Date(Date.UTC(value.getUTCFullYear(), value.getUTCMonth() + 1, 0))
}

function monthLabel(value: Date) {
  return value.toLocaleDateString('en-US', {
    month: 'long',
    year: 'numeric',
    timeZone: 'UTC',
  })
}

function formatDisplayDate(value: Date) {
  return value.toLocaleDateString('en-US', {
    weekday: 'short',
    month: 'short',
    day: 'numeric',
    year: 'numeric',
    timeZone: 'UTC',
  })
}

function isDateWithinBlock(value: string, startDate: string, endDate: string) {
  return value >= startDate && value <= endDate
}

// Selected-date chips only remove dates. A scope or calendar change can make
// an existing selection invalid, but it must always be possible to remove it.
export function removeBulkRequestDate(dates: string[], date: string) {
  return dates.filter(value => value !== date)
}

export function blockedBulkRequestError(dates: string[], scope: RequestScope, blocked: ReadonlySet<string>) {
  if (scope !== 'USER') return null
  const invalid = dates.filter(date => blocked.has(date))
  return invalid.length ? `Remove ${invalid.join(', ')} from Selected Dates. User requests are blocked on the listed dates.` : null
}

function nextIndividualRequestDate(value: string, blockEndDate: string) {
  const current = parseIsoDateToUtc(value)
  if (current.getUTCDate() === endOfMonthUtc(current).getUTCDate()) {
    return null
  }

  const next = toIsoDateUtc(addDaysUtc(current, 1))
  return next <= blockEndDate ? next : null
}

function getDaysForMonthGrid(monthDate: Date, minDate: Date, maxDate: Date) {
  const monthStart = startOfMonthUtc(monthDate)
  const monthEnd = endOfMonthUtc(monthDate)
  const first = minDate > monthStart ? minDate : monthStart
  const last = maxDate < monthEnd ? maxDate : monthEnd
  const days: Array<{ key: string; date: Date; inRange: boolean }> = []

  if (first > last) {
    return days
  }

  for (let i = 0; i < first.getUTCDay(); i += 1) {
    days.push({ key: `empty-leading-${i}`, date: first, inRange: false })
  }

  for (let current = new Date(first.getTime()); current <= last; current = addDaysUtc(current, 1)) {
    days.push({ key: toIsoDateUtc(current), date: current, inRange: true })
  }

  return days
}

function getErrorMessage(defaultMessage: string, data: unknown) {
  if (!data || typeof data !== 'object') {
    return defaultMessage
  }

  const typed = data as Record<string, unknown>
  if (typeof typed.detail === 'string') {
    return typed.detail
  }

  const parts = Object.entries(typed)
    .flatMap(([field, value]) => {
      if (typeof value === 'string') {
        return `${field}: ${value}`
      }

      if (Array.isArray(value)) {
        return value.filter((item): item is string => typeof item === 'string').map((item) => `${field}: ${item}`)
      }

      return []
    })

  if (parts.length) {
    return parts.join(' ')
  }

  return defaultMessage
}

function requestLastName(item: RequestItem) {
  const parts = item.physician_name.trim().split(/\s+/)
  return parts[parts.length - 1] || item.physician_name
}

function requestCalendarLabel(item: RequestItem) {
  const owner = requestLastName(item)
  const weight = WEIGHT_ABBREVIATION[item.weight]
  const direction = item.request_type.endsWith('_OFF') ? 'Off' : 'On'

  if (item.request_type === 'DAY_OFF' || item.request_type === 'DAY_ON') {
    return `${owner} ${direction} (${weight})`
  }

  const templateNames = item.shift_template_details.map((template) => template.name)
  const templateLabel = templateNames.length > 1
    ? `${templateNames[0]} +${templateNames.length - 1}`
    : templateNames[0] ?? 'Shift'
  return `${owner} ${templateLabel} ${direction} (${weight})`
}

function requestTypeLabel(requestType: StoredRequestType) {
  return REQUEST_TYPES.find((option) => option.value === requestType)?.label ?? requestType
}

function requestWeightLabel(weight: Weight) {
  return WEIGHTS.find((option) => option.value === weight)?.label ?? weight
}

function RequestCalendarChip({ item }: { item: RequestItem }) {
  const [popoverStyle, setPopoverStyle] = useState<React.CSSProperties | null>(null)

  const showPopover = (event: React.MouseEvent<HTMLDivElement>) => {
    const anchor = event.currentTarget.getBoundingClientRect()
    const viewportPadding = 12
    const popoverWidth = Math.min(320, window.innerWidth - (viewportPadding * 2))
    const desiredHeight = Math.min(320, 96 + (item.shift_template_details.length * 22))
    const roomBelow = window.innerHeight - anchor.bottom - viewportPadding
    const roomAbove = anchor.top - viewportPadding
    const openBelow = roomBelow >= Math.min(desiredHeight, 180) || roomBelow >= roomAbove
    const availableHeight = Math.max(120, Math.min(320, openBelow ? roomBelow : roomAbove))
    const left = Math.max(
      viewportPadding,
      Math.min(anchor.left, window.innerWidth - popoverWidth - viewportPadding),
    )

    setPopoverStyle({
      left,
      width: popoverWidth,
      maxHeight: availableHeight,
      ...(openBelow
        ? { top: anchor.bottom - 1 }
        : { bottom: window.innerHeight - anchor.top - 1 }),
    })
  }

  return (
    <div
      className="request-chip-hover"
      onMouseEnter={showPopover}
      onMouseLeave={() => setPopoverStyle(null)}
    >
      <div className={`request-chip ${item.request_scope === 'ADMIN' ? 'request-chip-admin' : ''}`}>
        {item.request_scope === 'ADMIN' ? 'Admin: ' : ''}{requestCalendarLabel(item)}
      </div>
      {popoverStyle && (
        <div className="request-chip-popover" role="tooltip" style={popoverStyle}>
          <strong>{item.physician_name}</strong>
          <span>{formatDisplayDate(parseIsoDateToUtc(item.date))}</span>
          <span>
            {item.request_scope === 'ADMIN' ? 'Admin request' : 'User request'} · {requestTypeLabel(item.request_type)} · {requestWeightLabel(item.weight)}
          </span>
          {item.shift_template_details.length > 0 && (
            <div className="request-chip-popover-shifts">
              <b>{item.shift_template_details.length === 1 ? 'Shift' : 'All shifts'}</b>
              <ul>
                {item.shift_template_details.map((template) => (
                  <li key={template.id}>{template.name} ({template.facility_name})</li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

export default function RequestBuilderView({ block, forceUserView = false, physicianId = null }: Props) {
  const [contextData, setContextData] = useState<RequestContextResponse | null>(null)
  const [isLoading, setIsLoading] = useState(true)
  const [isSaving, setIsSaving] = useState(false)
  const [isBulkSaving, setIsBulkSaving] = useState(false)
  const [isBlockedDateSaving, setIsBlockedDateSaving] = useState(false)
  const [clearingScope, setClearingScope] = useState<RequestScope | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [selectedPhysicianId, setSelectedPhysicianId] = useState<number | null>(null)
  const [selectedScope, setSelectedScope] = useState<RequestScope>('USER')
  const [physicianSearch, setPhysicianSearch] = useState('')
  const contextRequestId = useRef(0)

  const blockStart = useMemo(() => parseIsoDateToUtc(block.start_date), [block.start_date])
  const blockEnd = useMemo(() => parseIsoDateToUtc(block.end_date), [block.end_date])

  const [visibleMonth, setVisibleMonth] = useState<Date>(startOfMonthUtc(blockStart))
  const [selectedDate, setSelectedDate] = useState<string>(block.start_date)
  const [individualSelectedDates, setIndividualSelectedDates] = useState<string[]>([block.start_date])

  const [requestType, setRequestType] = useState<RequestType>('NONE')
  const [weight, setWeight] = useState<Weight>('MEDIUM')
  const [selectedShiftTemplateIds, setSelectedShiftTemplateIds] = useState<number[]>([])
  const [nightsOnly, setNightsOnly] = useState(false)

  const [bulkPhysicianIds, setBulkPhysicianIds] = useState<number[]>([])
  const [bulkScope, setBulkScope] = useState<RequestScope>('USER')
  const [bulkRequestType, setBulkRequestType] = useState<StoredRequestType>('DAY_OFF')
  const [bulkWeight, setBulkWeight] = useState<Weight>('MEDIUM')
  const [bulkShiftTemplateIds, setBulkShiftTemplateIds] = useState<number[]>([])
  const [bulkSelectedDates, setBulkSelectedDates] = useState<string[]>([])
  const [bulkPendingDates, setBulkPendingDates] = useState<string[]>([])
  const [patternMode, setPatternMode] = useState<BulkPatternMode>('SELECTED')
  const [calendarRequestView, setCalendarRequestView] = useState<CalendarRequestView>('INDIVIDUAL')
  const [bulkRecipientTab, setBulkRecipientTab] = useState<BulkRecipientTab>('USERS')
  const [selectedGroupIds, setSelectedGroupIds] = useState<number[]>([])
  const [groupSearch, setGroupSearch] = useState('')
  const [editingGroupId, setEditingGroupId] = useState<number | null>(null)
  const [groupName, setGroupName] = useState('')
  const [groupMemberIds, setGroupMemberIds] = useState<number[]>([])
  const [isGroupSaving, setIsGroupSaving] = useState(false)
  const [bulkPreview, setBulkPreview] = useState<BulkPreview | null>(null)
  const [isManagingBlockedDates, setIsManagingBlockedDates] = useState(false)
  const [blockedDateDraft, setBlockedDateDraft] = useState<string[]>([])

  const canEdit = block.build_status === 'PRE_BUILD' || block.build_status === 'BUILD'
  const isSchedulerMode = Boolean(contextData?.is_scheduler_or_admin && !forceUserView)
  const canManageFixedRequests = Boolean(contextData?.can_manage_fixed_requests && !forceUserView)
  const fixedRequestIsReadOnly = weight === 'FIXED' && !canManageFixedRequests

  const fetchContext = async (requestedPhysicianId?: number) => {
    const requestId = contextRequestId.current + 1
    contextRequestId.current = requestId

    try {
      setIsLoading(true)
      setError(null)

      const params = new URLSearchParams()
      const resolvedPhysicianId = forceUserView ? physicianId : requestedPhysicianId
      if (resolvedPhysicianId !== undefined && resolvedPhysicianId !== null) {
        params.set('physician_id', String(resolvedPhysicianId))
      }
      const query = params.toString()
      const url = query
        ? `${API_BASE}/schedule-blocks/${block.id}/requests/context/?${query}`
        : `${API_BASE}/schedule-blocks/${block.id}/requests/context/`

      const response = await fetch(url, {
        credentials: 'include',
        cache: 'no-store',
      })

      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(getErrorMessage('Unable to load request builder context.', data))
      }

      const data: RequestContextResponse = await response.json()
      if (requestId !== contextRequestId.current) {
        return
      }
      if (forceUserView && physicianId === null) {
        data.selected_physician_id = null
        data.physicians = []
        data.requests = []
        data.visible_requests = []
      } else if (forceUserView) {
        data.requests = data.requests.filter((item) => item.request_scope === 'USER')
        data.visible_requests = data.visible_requests.filter((item) => item.request_scope === 'USER')
      }
      setContextData(data)
      setSelectedPhysicianId(data.selected_physician_id ?? (data.physicians[0]?.id ?? null))
      const availablePhysicianIds = new Set(data.physicians.map((physician) => physician.id))
      setBulkPhysicianIds((current) => (
        data.is_scheduler_or_admin && !forceUserView
          ? current.filter((physicianId) => availablePhysicianIds.has(physicianId))
          : []
      ))
      const availableGroupIds = new Set((data.request_groups ?? []).map((group) => group.id))
      setSelectedGroupIds((current) => current.filter((groupId) => availableGroupIds.has(groupId)))
    } catch (requestError) {
      if (requestId !== contextRequestId.current) {
        return
      }
      setError(requestError instanceof Error ? requestError.message : 'Unable to load request builder context.')
      setContextData(null)
    } finally {
      if (requestId === contextRequestId.current) {
        setIsLoading(false)
      }
    }
  }

  useEffect(() => {
    setVisibleMonth(startOfMonthUtc(parseIsoDateToUtc(block.start_date)))
    setSelectedDate(block.start_date)
    setIndividualSelectedDates([block.start_date])
    setBulkSelectedDates([])
    setBulkPendingDates([])
    setCalendarRequestView('INDIVIDUAL')
    setBulkRecipientTab('USERS')
    setSelectedGroupIds([])
    setBulkPreview(null)
    setIsManagingBlockedDates(false)
    setBlockedDateDraft([])
    setSelectedScope('USER')
    setNightsOnly(false)
    fetchContext(forceUserView ? physicianId ?? undefined : undefined)
  }, [block.id, block.start_date, block.end_date, block.build_status, forceUserView, physicianId])

  const requestsByDateAndScope = useMemo(() => {
    const map = new Map<string, RequestItem>()
    for (const item of contextData?.requests ?? []) {
      if (forceUserView && item.request_scope !== 'USER') {
        continue
      }
      if (!isDateWithinBlock(item.date, block.start_date, block.end_date)) {
        continue
      }
      map.set(`${item.date}-${item.request_scope}`, item)
    }
    return map
  }, [block.end_date, block.start_date, contextData])

  const combinedBulkPhysicianIds = useMemo(() => {
    const ids = new Set(bulkPhysicianIds)
    for (const group of contextData?.request_groups ?? []) {
      if (!selectedGroupIds.includes(group.id)) {
        continue
      }
      for (const member of group.members) {
        if (member.eligible && member.physician_id !== null) {
          ids.add(member.physician_id)
        }
      }
    }
    return Array.from(ids).sort((left, right) => left - right)
  }, [bulkPhysicianIds, contextData?.request_groups, selectedGroupIds])

  const calendarPhysicianIds = useMemo(() => (
    calendarRequestView === 'ALL'
      ? null
      : new Set(
        calendarRequestView === 'BULK' && combinedBulkPhysicianIds.length > 0
          ? combinedBulkPhysicianIds
          : selectedPhysicianId !== null
            ? [selectedPhysicianId]
            : [],
      )
  ), [combinedBulkPhysicianIds, calendarRequestView, selectedPhysicianId])

  const visibleRequestsByDate = useMemo(() => {
    const map = new Map<string, RequestItem[]>()
    for (const item of contextData?.visible_requests ?? []) {
      if (
        (forceUserView && item.request_scope !== 'USER')
        ||
        (calendarPhysicianIds !== null && !calendarPhysicianIds.has(item.physician))
        || !isDateWithinBlock(item.date, block.start_date, block.end_date)
      ) {
        continue
      }
      const current = map.get(item.date) ?? []
      current.push(item)
      map.set(item.date, current)
    }

    for (const requests of map.values()) {
      requests.sort((left, right) => {
        const scopeDifference = (left.request_scope === 'USER' ? 0 : 1) - (right.request_scope === 'USER' ? 0 : 1)
        if (scopeDifference !== 0) {
          return scopeDifference
        }
        const weightDifference = WEIGHT_SORT_ORDER[left.weight] - WEIGHT_SORT_ORDER[right.weight]
        if (weightDifference !== 0) {
          return weightDifference
        }
        return requestLastName(left).localeCompare(requestLastName(right))
      })
    }

    return map
  }, [block.end_date, block.start_date, calendarPhysicianIds, contextData?.visible_requests, forceUserView])

  const requestCountsByDate = useMemo(() => {
    const counts = new Map<string, Record<RequestScope, number>>()
    for (const item of contextData?.visible_requests ?? []) {
      if (!isDateWithinBlock(item.date, block.start_date, block.end_date)) {
        continue
      }
      const current = counts.get(item.date) ?? { USER: 0, ADMIN: 0 }
      current[item.request_scope] += 1
      counts.set(item.date, current)
    }
    return counts
  }, [block.end_date, block.start_date, contextData?.visible_requests])

  const filteredPhysicians = useMemo(() => {
    const query = physicianSearch.trim().toLowerCase()
    if (!query) {
      return contextData?.physicians ?? []
    }
    return (contextData?.physicians ?? []).filter((physician) => physician.name.toLowerCase().includes(query))
  }, [contextData?.physicians, physicianSearch])

  const filteredRequestGroups = useMemo(() => {
    const query = groupSearch.trim().toLowerCase()
    return (contextData?.request_groups ?? []).filter((group) => (
      !query || group.name.toLowerCase().includes(query)
    ))
  }, [contextData?.request_groups, groupSearch])

  useEffect(() => {
    setBulkPreview(null)
  }, [
    bulkPhysicianIds,
    selectedGroupIds,
    bulkSelectedDates,
    bulkScope,
    contextData?.schedule_block.user_request_blocked_dates,
    bulkRequestType,
    bulkWeight,
    bulkShiftTemplateIds,
  ])

  useEffect(() => {
    if (individualSelectedDates.length > 1) {
      return
    }
    const key = `${selectedDate}-${selectedScope}`
    const existing = requestsByDateAndScope.get(key)
    if (!existing) {
      // A blank date is a new entry in the same request-entry sequence. Keep
      // the user's current type, weight, and shift choice so similar requests
      // can be entered back to back without rebuilding the form each time.
      return
    }

    setRequestType(existing.request_type)
    setWeight(existing.weight)
    setSelectedShiftTemplateIds(
      nightsOnly
        ? existing.shift_template_ids.filter((templateId) => (
          contextData?.shift_templates.some((template) => (
            template.id === templateId && template.night_shift
          ))
        ))
        : existing.shift_template_ids,
    )
  }, [contextData?.shift_templates, individualSelectedDates.length, nightsOnly, requestsByDateAndScope, selectedDate, selectedScope])

  useEffect(() => {
    if (!contextData) {
      return
    }

    if (selectedPhysicianId !== null) {
      return
    }

    if (contextData.physicians.length > 0) {
      setSelectedPhysicianId(contextData.physicians[0].id)
    }
  }, [contextData, selectedPhysicianId])

  const selectedDateUtc = useMemo(() => parseIsoDateToUtc(selectedDate), [selectedDate])

  const availableTemplatesForSelectedDate = useMemo(() => {
    const dayName = DAY_NAMES[selectedDateUtc.getUTCDay()]
    return (contextData?.shift_templates ?? []).filter((template) => (
      template.active_days_of_week.includes(dayName)
    ))
  }, [contextData?.shift_templates, selectedDateUtc])

  const individualShiftTemplateOptions = useMemo(() => {
    const templates = (contextData?.shift_templates ?? []).filter((template) => (
      !nightsOnly || template.night_shift
    ))
    if (requestType === 'SHIFT_ON') {
      const targetDayNames = individualSelectedDates.map((dateValue) => (
        DAY_NAMES[parseIsoDateToUtc(dateValue).getUTCDay()]
      ))
      return templates.filter((template) => (
        targetDayNames.every((dayName) => template.active_days_of_week.includes(dayName))
      ))
    }
    return templates
  }, [contextData?.shift_templates, individualSelectedDates, nightsOnly, requestType])

  useEffect(() => {
    if (requestType !== 'SHIFT_ON') {
      return
    }
    const visibleTemplateIds = new Set(individualShiftTemplateOptions.map((template) => template.id))
    setSelectedShiftTemplateIds((current) => current.filter((templateId) => visibleTemplateIds.has(templateId)))
  }, [individualShiftTemplateOptions, requestType])

  const bulkShiftTemplateOptions = useMemo(() => {
    const templates = contextData?.bulk_shift_templates ?? contextData?.shift_templates ?? []
    if (bulkRequestType !== 'SHIFT_ON') {
      return templates
    }

    const targetDates = bulkSelectedDates.length ? bulkSelectedDates : [selectedDate]
    const targetDayNames = targetDates.map((dateValue) => (
      DAY_NAMES[parseIsoDateToUtc(dateValue).getUTCDay()]
    ))
    return templates.filter((template) => (
      targetDayNames.every((dayName) => template.active_days_of_week.includes(dayName))
    ))
  }, [bulkRequestType, bulkSelectedDates, contextData?.bulk_shift_templates, contextData?.shift_templates, selectedDate])

  useEffect(() => {
    if (bulkRequestType !== 'SHIFT_ON') {
      return
    }
    const visibleTemplateIds = new Set(bulkShiftTemplateOptions.map((template) => template.id))
    setBulkShiftTemplateIds((current) => current.filter((templateId) => visibleTemplateIds.has(templateId)))
  }, [bulkRequestType, bulkShiftTemplateOptions])

  const daysInGrid = useMemo(() => getDaysForMonthGrid(visibleMonth, blockStart, blockEnd), [visibleMonth, blockStart, blockEnd])

  const existingForSelectedDate = useMemo(() => {
    const userRequest = requestsByDateAndScope.get(`${selectedDate}-USER`) ?? null
    const adminRequest = requestsByDateAndScope.get(`${selectedDate}-ADMIN`) ?? null
    return { userRequest, adminRequest }
  }, [requestsByDateAndScope, selectedDate])

  const blockedDateSet = useMemo(
    () => new Set(contextData?.schedule_block.user_request_blocked_dates ?? []),
    [contextData?.schedule_block.user_request_blocked_dates],
  )
  const blockedDateDraftSet = useMemo(() => new Set(blockedDateDraft), [blockedDateDraft])
  const hasBlockedDateChanges = blockedDateDraftSet.size !== blockedDateSet.size
    || blockedDateDraft.some((dateValue) => !blockedDateSet.has(dateValue))

  const selectedUserRequestBlocked = useMemo(() => (
    selectedScope === 'USER'
    && individualSelectedDates.some((dateValue) => blockedDateSet.has(dateValue))
  ), [blockedDateSet, individualSelectedDates, selectedScope])

  const availableRequestTypes = useMemo(() => {
    const allowed = new Set(contextData?.request_policy?.allowed_request_types ?? [])
    return REQUEST_TYPES.filter((option) => (
      option.value === 'NONE' || allowed.has(option.value as StoredRequestType)
    ))
  }, [contextData?.request_policy?.allowed_request_types])

  const projectedRequestCounters = useMemo(() => {
    if (!contextData) {
      return null
    }

    const projected = Object.fromEntries(
      (['HIGH', 'MEDIUM', 'LOW', 'WEEKEND'] as RequestCounterKey[]).map((key) => [
        key,
        { ...contextData.request_counters[key], pending: 0, overLimit: false },
      ]),
    ) as Record<RequestCounterKey, RequestCounter & { pending: number; overLimit: boolean }>

    if (selectedScope !== 'USER' || requestType === 'NONE' || !individualSelectedDates.length) {
      return projected
    }

    const templates = contextData.shift_templates ?? []
    const templateById = new Map(templates.map((template) => [template.id, template]))
    const isWeekendRequest = (dateValue: string, type: StoredRequestType, templateIds: number[]) => {
      const dayName = DAY_NAMES[parseIsoDateToUtc(dateValue).getUTCDay()]
      if (type === 'DAY_OFF') {
        return templates.some((template) => (
          template.active_days_of_week.includes(dayName)
          && template.weekend_days.includes(dayName)
        ))
      }
      if (type === 'SHIFT_OFF') {
        return templateIds.some((templateId) => {
          const template = templateById.get(templateId)
          return Boolean(
            template
            && template.active_days_of_week.includes(dayName)
            && template.weekend_days.includes(dayName)
          )
        })
      }
      return false
    }

    const existingIsWeekendRequest = (dateValue: string, existing: RequestItem) => {
      const dayName = DAY_NAMES[parseIsoDateToUtc(dateValue).getUTCDay()]
      if (existing.request_type === 'DAY_OFF') {
        return isWeekendRequest(dateValue, existing.request_type, existing.shift_template_ids)
      }
      if (existing.request_type === 'SHIFT_OFF') {
        return existing.shift_template_details.some((template) => template.weekend_days.includes(dayName))
      }
      return false
    }

    for (const dateValue of individualSelectedDates) {
      const existing = requestsByDateAndScope.get(`${dateValue}-USER`)
      if (existing?.weight && existing.weight !== 'FIXED') {
        projected[existing.weight].used -= 1
      }
      if (existing && existingIsWeekendRequest(dateValue, existing)) {
        projected.WEEKEND.used -= 1
      }

      if (weight !== 'FIXED') {
        projected[weight].used += 1
      }
      if (isWeekendRequest(dateValue, requestType, selectedShiftTemplateIds)) {
        projected.WEEKEND.used += 1
      }
    }

    for (const key of ['HIGH', 'MEDIUM', 'LOW', 'WEEKEND'] as RequestCounterKey[]) {
      const counter = projected[key]
      counter.used = Math.max(0, counter.used)
      counter.pending = counter.used - contextData.request_counters[key].used
      counter.overLimit = !counter.unlimited && counter.limit !== null && counter.used > counter.limit
    }
    return projected
  }, [
    contextData,
    individualSelectedDates,
    requestType,
    requestsByDateAndScope,
    selectedScope,
    selectedShiftTemplateIds,
    weight,
  ])

  const requestLimitMessage = useMemo(() => {
    if (!projectedRequestCounters) {
      return null
    }
    const exceededKey = (['HIGH', 'MEDIUM', 'LOW', 'WEEKEND'] as RequestCounterKey[]).find((key) => (
      projectedRequestCounters[key].overLimit
    ))
    if (!exceededKey) {
      return null
    }
    const counter = projectedRequestCounters[exceededKey]
    const label = `${exceededKey.charAt(0)}${exceededKey.slice(1).toLowerCase()}`
    return `${label} requests would be ${counter.used}/${counter.limit}. Remove ${counter.used - (counter.limit ?? 0)} selected date${counter.used - (counter.limit ?? 0) === 1 ? '' : 's'} before saving.`
  }, [projectedRequestCounters])

  const handlePhysicianChange = async (nextPhysicianId: number) => {
    setSelectedPhysicianId(nextPhysicianId)
    setCalendarRequestView('INDIVIDUAL')
    setBulkPendingDates([])
    setIndividualSelectedDates([selectedDate])
    await fetchContext(nextPhysicianId)
    setRequestType('NONE')
    setWeight(selectedScope === 'ADMIN' ? 'FIXED' : 'MEDIUM')
    setSelectedShiftTemplateIds([])
  }

  const handleToggleTemplate = (templateId: number, singleSelect: boolean, forBulk = false) => {
    if (forBulk) {
      setBulkShiftTemplateIds((current) => {
        if (singleSelect) {
          return current[0] === templateId ? [] : [templateId]
        }

        if (current.includes(templateId)) {
          return current.filter((value) => value !== templateId)
        }

        return [...current, templateId]
      })
      return
    }

    setSelectedShiftTemplateIds((current) => {
      if (singleSelect) {
        return current[0] === templateId ? [] : [templateId]
      }

      if (current.includes(templateId)) {
        return current.filter((value) => value !== templateId)
      }

      return [...current, templateId]
    })
  }

  const saveRequest = async () => {
    if (!selectedPhysicianId) {
      setError('Select a physician first.')
      return
    }

    const targetDates = requestType === 'NONE' ? [selectedDate] : individualSelectedDates
    if (!targetDates.length || targetDates.some((dateValue) => !isDateWithinBlock(dateValue, block.start_date, block.end_date))) {
      setError('Select one or more dates within this Schedule Block.')
      return
    }

    if (selectedScope === 'USER' && requestType !== 'NONE' && targetDates.some((dateValue) => blockedDateSet.has(dateValue))) {
      setError('User-submitted requests are blocked on one or more selected dates.')
      return
    }

    if (requestLimitMessage) {
      setError(requestLimitMessage)
      return
    }

    if (requestType === 'SHIFT_ON' && selectedShiftTemplateIds.length !== 1) {
      setError('Select exactly one available shift for a Shift On request.')
      return
    }

    if (requestType === 'SHIFT_OFF') {
      if (!selectedShiftTemplateIds.length) {
        setError('Select one or more shifts for a Shift Off request.')
        return
      }
      const templateById = new Map((contextData?.shift_templates ?? []).map((template) => [template.id, template]))
      const uncoveredDate = targetDates.find((dateValue) => {
        const dayName = DAY_NAMES[parseIsoDateToUtc(dateValue).getUTCDay()]
        return !selectedShiftTemplateIds.some((templateId) => (
          templateById.get(templateId)?.active_days_of_week.includes(dayName)
        ))
      })
      if (uncoveredDate) {
        setError(`At least one selected Shift Off shift must occur on ${formatDisplayDate(parseIsoDateToUtc(uncoveredDate))}.`)
        return
      }
    }

    try {
      setIsSaving(true)
      setError(null)
      const savedDate = selectedDate

      const isMultiDateSave = requestType !== 'NONE' && targetDates.length > 1
      const response = await fetch(`${API_BASE}/schedule-blocks/${block.id}/requests/${isMultiDateSave ? 'bulk/' : 'upsert/'}`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        credentials: 'include',
        body: JSON.stringify(isMultiDateSave
          ? {
            physician_ids: [selectedPhysicianId],
            dates: targetDates,
            request_scope: selectedScope,
            request_type: requestType,
            weight,
            shift_template_ids: selectedShiftTemplateIds,
          }
          : {
            physician_id: selectedPhysicianId,
            date: selectedDate,
            request_scope: selectedScope,
            request_type: requestType,
            weight,
            shift_template_ids: selectedShiftTemplateIds,
          }),
      })

      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(getErrorMessage('Unable to save request.', data))
      }

      await fetchContext(selectedPhysicianId)
      // Calendar clicks are also collected for the bulk "Selected dates only"
      // workflow. Once an individual request is saved, those temporary visual
      // selections are complete and must not remain highlighted on later edits.
      setBulkPendingDates([])
      const nextDate = nextIndividualRequestDate(savedDate, block.end_date)
      if (nextDate) {
        // Do not override a date the user selected while the save request was
        // in flight. This advances only the individual request workflow.
        setSelectedDate((current) => current === savedDate ? nextDate : current)
        setIndividualSelectedDates([nextDate])
      } else {
        setIndividualSelectedDates([savedDate])
      }
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Unable to save request.')
    } finally {
      setIsSaving(false)
    }
  }

  const collectPatternDates = () => {
    const results: string[] = []
    const anchorDay = selectedDateUtc.getUTCDay()

    if (patternMode === 'SELECTED') {
      return bulkPendingDates
    }

    if (patternMode === 'EVERY') {
      for (let pointer = new Date(blockStart.getTime()); pointer <= blockEnd; pointer = addDaysUtc(pointer, 1)) {
        if (pointer.getUTCDay() === anchorDay) {
          results.push(toIsoDateUtc(pointer))
        }
      }
      return results
    }

    if (patternMode === 'REMAINING') {
      for (let pointer = new Date(selectedDateUtc.getTime()); pointer <= blockEnd; pointer = addDaysUtc(pointer, 1)) {
        if (pointer.getUTCDay() === anchorDay) {
          results.push(toIsoDateUtc(pointer))
        }
      }
      return results
    }

    let anchorOccurrence = 0
    const anchorMonthStart = startOfMonthUtc(selectedDateUtc)
    for (
      let pointer = new Date(anchorMonthStart.getTime());
      pointer <= selectedDateUtc;
      pointer = addDaysUtc(pointer, 1)
    ) {
      if (pointer.getUTCDay() === anchorDay) {
        anchorOccurrence += 1
      }
    }

    const monthCursor = startOfMonthUtc(blockStart)
    while (monthCursor <= blockEnd) {
      const firstOfMonth = new Date(monthCursor.getTime())
      let count = 0

      for (let pointer = new Date(firstOfMonth.getTime()); pointer.getUTCMonth() === firstOfMonth.getUTCMonth(); pointer = addDaysUtc(pointer, 1)) {
        if (pointer.getUTCDay() === anchorDay) {
          count += 1
          if (count === anchorOccurrence) {
            if (pointer >= blockStart && pointer <= blockEnd) {
              results.push(toIsoDateUtc(pointer))
            }
            break
          }
        }
      }

      monthCursor.setUTCMonth(monthCursor.getUTCMonth() + 1)
    }

    return results
  }

  const saveBlockedDates = async () => {
    try {
      setIsBlockedDateSaving(true)
      setError(null)
      const response = await fetch(`${API_BASE}/schedule-blocks/${block.id}/requests/blocked-dates/`, {
        method: 'PUT',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ dates: blockedDateDraft }),
      })
      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(getErrorMessage('Unable to save blocked request dates.', data))
      }
      await fetchContext(selectedPhysicianId ?? undefined)
      setIsManagingBlockedDates(false)
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Unable to save blocked request dates.')
    } finally {
      setIsBlockedDateSaving(false)
    }
  }

  const applyPattern = () => {
    const collectedDates = collectPatternDates()
    const patternDates = bulkScope === 'USER'
      ? collectedDates.filter((dateValue) => !blockedDateSet.has(dateValue))
      : collectedDates
    if (patternDates.length !== collectedDates.length) {
      setError('Blocked dates were excluded because User requests cannot be submitted on those dates.')
    }
    if (patternMode === 'SELECTED') {
      setBulkSelectedDates((current) => Array.from(new Set([...current, ...patternDates])).sort())
      setBulkPendingDates([])
      return
    }
    setBulkSelectedDates(patternDates)
  }

  const beginCreateGroup = () => {
    setEditingGroupId(null)
    setGroupName('')
    setGroupMemberIds([])
  }

  const beginEditGroup = (group: RequestGroup) => {
    setEditingGroupId(group.id)
    setGroupName(group.name)
    setGroupMemberIds(group.member_physician_ids)
  }

  const saveRequestGroup = async () => {
    if (!groupName.trim()) {
      setError('Enter a group name.')
      return
    }
    if (!groupMemberIds.length) {
      setError('A request group must have at least one member.')
      return
    }
    const revision = editingGroupId === null
      ? undefined
      : contextData?.request_groups.find((group) => group.id === editingGroupId)?.revision
    if (editingGroupId !== null && revision == null) {
      setError('This request group is no longer available. Refresh and try again.')
      return
    }
    try {
      setIsGroupSaving(true)
      setError(null)
      const response = await fetch(
        editingGroupId === null
          ? `${API_BASE}/schedule-blocks/${block.id}/request-groups/`
          : `${API_BASE}/schedule-blocks/${block.id}/request-groups/${editingGroupId}/`,
        {
          method: editingGroupId === null ? 'POST' : 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          credentials: 'include',
          body: JSON.stringify({
            name: groupName,
            physician_ids: groupMemberIds,
            revision,
          }),
        },
      )
      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(getErrorMessage('Unable to save request group.', data))
      }
      await fetchContext(selectedPhysicianId ?? undefined)
      setEditingGroupId(null)
      setGroupName('')
      setGroupMemberIds([])
    } catch (groupError) {
      setError(groupError instanceof Error ? groupError.message : 'Unable to save request group.')
    } finally {
      setIsGroupSaving(false)
    }
  }

  const deleteRequestGroup = async (group: RequestGroup) => {
    if (!window.confirm(`Delete request group “${group.name}”? Existing requests will not be changed.`)) {
      return
    }
    try {
      setError(null)
      const response = await fetch(`${API_BASE}/schedule-blocks/${block.id}/request-groups/${group.id}/`, {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ revision: group.revision }),
      })
      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(getErrorMessage('Unable to delete request group.', data))
      }
      setSelectedGroupIds((current) => current.filter((groupId) => groupId !== group.id))
      if (editingGroupId === group.id) {
        beginCreateGroup()
      }
      await fetchContext(selectedPhysicianId ?? undefined)
    } catch (groupError) {
      setError(groupError instanceof Error ? groupError.message : 'Unable to delete request group.')
    }
  }

  const validateBulkSelection = () => {
    if (!bulkPhysicianIds.length && !selectedGroupIds.length) {
      return 'Select one or more physicians or request groups.'
    }

    if (!bulkSelectedDates.length) {
      return 'Select one or more dates for bulk requests.'
    }

    if (bulkSelectedDates.some((dateValue) => !isDateWithinBlock(dateValue, block.start_date, block.end_date))) {
      return 'Every selected date must be within this Schedule Block.'
    }

    const blockedError = blockedBulkRequestError(bulkSelectedDates, bulkScope, blockedDateSet)
    if (blockedError) return blockedError

    if (bulkRequestType === 'SHIFT_ON' && bulkShiftTemplateIds.length !== 1) {
      return 'Select exactly one shift that is available on every selected date.'
    }

    if (bulkRequestType === 'SHIFT_OFF') {
      if (!bulkShiftTemplateIds.length) {
        return 'Select one or more shifts for a Shift Off request.'
      }
      const selectedTemplates = (
        contextData?.bulk_shift_templates ?? contextData?.shift_templates ?? []
      ).filter((template) => (
        bulkShiftTemplateIds.includes(template.id)
      ))
      const dateWithoutApplicableShift = bulkSelectedDates.find((dateValue) => {
        const dayName = DAY_NAMES[parseIsoDateToUtc(dateValue).getUTCDay()]
        return !selectedTemplates.some((template) => template.active_days_of_week.includes(dayName))
      })
      if (dateWithoutApplicableShift) {
        return `At least one selected Shift Off shift must occur on ${dateWithoutApplicableShift}.`
      }
    }
    return null
  }

  const bulkRequestPayload = (previewOnly: boolean, acknowledgeDuplicates = false) => ({
    physician_ids: bulkPhysicianIds,
    group_ids: selectedGroupIds,
    group_revisions: previewOnly ? {} : (bulkPreview?.group_revisions ?? {}),
    request_scope: bulkScope,
    request_type: bulkRequestType,
    weight: bulkWeight,
    shift_template_ids: bulkShiftTemplateIds,
    dates: bulkSelectedDates,
    preview_only: previewOnly,
    acknowledge_duplicates: acknowledgeDuplicates,
  })

  const reviewBulkRequests = async () => {
    const selectionError = validateBulkSelection()
    if (selectionError) {
      setError(selectionError)
      return
    }

    try {
      setIsBulkSaving(true)
      setError(null)

      const response = await fetch(`${API_BASE}/schedule-blocks/${block.id}/requests/bulk/`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        credentials: 'include',
        body: JSON.stringify(bulkRequestPayload(true)),
      })

      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(getErrorMessage('Unable to save bulk requests.', data))
      }
      setBulkPreview(await response.json())
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Unable to review bulk requests.')
    } finally {
      setIsBulkSaving(false)
    }
  }

  const confirmBulkRequests = async () => {
    if (!bulkPreview?.can_save) {
      setError('Resolve all conflicts before saving.')
      return
    }
    try {
      setIsBulkSaving(true)
      setError(null)
      const response = await fetch(`${API_BASE}/schedule-blocks/${block.id}/requests/bulk/`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify(bulkRequestPayload(false, true)),
      })
      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(getErrorMessage('Unable to save bulk requests.', data))
      }
      if (selectedPhysicianId) {
        await fetchContext(selectedPhysicianId)
      }
      setBulkSelectedDates([])
      setBulkPendingDates([])
      setBulkPreview(null)
    } catch (saveError) {
      setError(saveError instanceof Error ? saveError.message : 'Unable to save bulk requests.')
    } finally {
      setIsBulkSaving(false)
    }
  }

  const clearAllRequests = async (scope: RequestScope) => {
    const scopeLabel = scope === 'USER' ? 'user' : 'admin'
    const confirmed = window.confirm(`Clear all ${scopeLabel} requests for this schedule block?`)
    if (!confirmed) {
      return
    }

    try {
      setClearingScope(scope)
      setError(null)
      const response = await fetch(`${API_BASE}/schedule-blocks/${block.id}/requests/clear/`, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
        },
        credentials: 'include',
        body: JSON.stringify({ request_scope: scope }),
      })

      if (!response.ok) {
        const data = await response.json().catch(() => null)
        throw new Error(getErrorMessage(`Unable to clear ${scopeLabel} requests.`, data))
      }

      await fetchContext(selectedPhysicianId ?? undefined)
    } catch (clearError) {
      setError(
        clearError instanceof Error
          ? clearError.message
          : `Unable to clear ${scopeLabel} requests.`,
      )
    } finally {
      setClearingScope(null)
    }
  }

  if (isLoading) {
    return <div className="scheduler-loading">Loading Request Builder...</div>
  }

  if (!contextData) {
    return <div className="facilities-error">Unable to load Request Builder context.</div>
  }

  const selectedPhysician = contextData.physicians.find((physician) => physician.id === selectedPhysicianId) ?? null
  const physicianOptions = selectedPhysician && !filteredPhysicians.some((physician) => physician.id === selectedPhysician.id)
    ? [selectedPhysician, ...filteredPhysicians]
    : filteredPhysicians
  const shiftSelectionMode = requestType === 'SHIFT_ON' ? 'single' : requestType === 'SHIFT_OFF' ? 'multiple' : 'none'
  const bulkShiftSelectionMode = bulkRequestType === 'SHIFT_ON' ? 'single' : bulkRequestType === 'SHIFT_OFF' ? 'multiple' : 'none'
  const bulkRequestCount = combinedBulkPhysicianIds.length * bulkSelectedDates.length

  return (
    <div className="request-builder-root">
      {error && <div className="facilities-error">{error}</div>}

      {!isSchedulerMode && !contextData.physicians.length && (
        <div className="facilities-error">No physicians are linked to this user context. Calendar is shown in read-only mode.</div>
      )}

      {!canEdit && (
        <div className="request-builder-banner">
          Requests are read-only for {block.build_status} Schedule Blocks. Requests can only be entered in PRE_BUILD or BUILD.
        </div>
      )}

      <div className="request-builder-range">
        Request dates: {formatDisplayDate(blockStart)} through {formatDisplayDate(blockEnd)}
      </div>

      <div className="request-counter-row">
        {(['HIGH', 'MEDIUM', 'LOW', 'WEEKEND'] as RequestCounterKey[]).map((key) => {
          const counter = projectedRequestCounters?.[key] ?? contextData.request_counters[key]
          const showingProjection = selectedScope === 'USER' && requestType !== 'NONE'
          const counterLabel = counter.unlimited
            ? showingProjection
              ? `${counter.used} projected · Unlimited`
              : 'Unlimited'
            : `${counter.used}/${counter.limit ?? '—'}${showingProjection ? ' projected' : ''}`
          return (
            <div key={key} className={`request-counter-card ${'overLimit' in counter && counter.overLimit ? 'request-counter-card-over' : ''}`}>
              <span>{key.charAt(0)}{key.slice(1).toLowerCase()}</span>
              <strong>{counterLabel}</strong>
            </div>
          )
        })}
      </div>

      {isSchedulerMode && (
        <section className="request-total-summary" aria-label="Schedule Block request totals">
          <h3>Schedule Block Request Totals</h3>
          {(['USER', 'ADMIN'] as RequestScope[]).map((scope) => (
            <div className="request-total-row" key={scope}>
              <strong>{scope === 'USER' ? 'User requests' : 'Admin requests'}</strong>
              {(['FIXED', 'HIGH', 'MEDIUM', 'LOW', 'WEEKEND'] as RequestTotalKey[]).map((key) => (
                <div className="request-total-card" key={key}>
                  <span>{key.charAt(0)}{key.slice(1).toLowerCase()}</span>
                  <b>{contextData.request_totals?.[scope]?.[key] ?? 0}</b>
                </div>
              ))}
            </div>
          ))}
          <small>Weekend totals include every designated weekend request, regardless of priority.</small>
        </section>
      )}

      <div className="request-builder-toolbar">
        <div className="request-builder-physician">
          <span>Selected User</span>
          {isSchedulerMode ? (
            <>
              <input
                type="search"
                value={physicianSearch}
                onChange={(event) => setPhysicianSearch(event.target.value)}
                placeholder="Search users"
                aria-label="Search users"
              />
              <div className="request-builder-physician-controls">
                <select
                  value={selectedPhysicianId ?? ''}
                  onChange={(event) => void handlePhysicianChange(Number(event.target.value))}
                  disabled={!contextData.physicians.length}
                >
                  {!contextData.physicians.length && <option value="">No users available</option>}
                  {physicianOptions.map((physician) => (
                    <option key={physician.id} value={physician.id}>
                      {physician.name}
                    </option>
                  ))}
                </select>
                <button
                  type="button"
                  className={`request-calendar-view-button ${calendarRequestView === 'ALL' ? 'active' : ''}`}
                  onClick={() => {
                    setCalendarRequestView('ALL')
                    setBulkPendingDates([])
                  }}
                >
                  {calendarRequestView === 'ALL' ? 'Showing all' : 'View all'}
                </button>
              </div>
            </>
          ) : (
            <div className="request-builder-selected-name">{selectedPhysician?.name ?? 'No user assigned'}</div>
          )}
        </div>

        <div className="request-builder-calendar-tools">
          {isSchedulerMode && (
            <button
              type="button"
              className={`request-blocked-date-mode-button ${isManagingBlockedDates ? 'active' : ''}`}
              disabled={!canEdit || isBlockedDateSaving}
              aria-expanded={isManagingBlockedDates}
              onClick={() => {
                setBlockedDateDraft([...blockedDateSet])
                setIsManagingBlockedDates(!isManagingBlockedDates)
              }}
            >
              {isManagingBlockedDates ? 'Cancel' : 'Block / Unblock User Request Dates'}
            </button>
          )}
          <div className="request-builder-month-nav">
          <button
            type="button"
            onClick={() => setVisibleMonth((current) => new Date(Date.UTC(current.getUTCFullYear(), current.getUTCMonth() - 1, 1)))}
            disabled={startOfMonthUtc(visibleMonth) <= startOfMonthUtc(blockStart)}
          >
            Previous
          </button>
          <strong>{monthLabel(visibleMonth)}</strong>
          <button
            type="button"
            onClick={() => setVisibleMonth((current) => new Date(Date.UTC(current.getUTCFullYear(), current.getUTCMonth() + 1, 1)))}
            disabled={startOfMonthUtc(visibleMonth) >= startOfMonthUtc(blockEnd)}
          >
            Next
          </button>
          </div>
        </div>
      </div>

      {isManagingBlockedDates && (
        <div className="request-blocked-date-controls">
          <div>
            <strong>Manage Blocked Request Dates</strong>
            <span>Click a blocked date to reopen it, or an open date to block it. Admin requests remain available.</span>
          </div>
          <div>
            <span>{blockedDateDraft.length} blocked</span>
            <button type="button" onClick={() => void saveBlockedDates()} disabled={isBlockedDateSaving || !hasBlockedDateChanges}>
              {isBlockedDateSaving ? 'Saving…' : 'Save Blocked Dates'}
            </button>
          </div>
        </div>
      )}

      <div className="request-builder-layout">
        <section className="request-builder-calendar">
          <div className="request-builder-weekdays">
            {['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].map((day) => (
              <div key={day}>{day}</div>
            ))}
          </div>
          <div className="request-builder-grid">
            {daysInGrid.map((cell) => {
              const dateKey = toIsoDateUtc(cell.date)
              const dateRequests = visibleRequestsByDate.get(dateKey) ?? []
              const requestCounts = requestCountsByDate.get(dateKey) ?? { USER: 0, ADMIN: 0 }
              const isSelected = dateKey === selectedDate
              const isBulkPending = (
                calendarRequestView === 'BULK'
                && patternMode === 'SELECTED'
                && bulkPendingDates.includes(dateKey)
              )
              const isIndividualPending = (
                calendarRequestView === 'INDIVIDUAL'
                && individualSelectedDates.includes(dateKey)
              )
              const wasBlocked = blockedDateSet.has(dateKey)
              const isUserRequestBlocked = isManagingBlockedDates ? blockedDateDraftSet.has(dateKey) : wasBlocked
              const willUnblock = isManagingBlockedDates && wasBlocked && !isUserRequestBlocked

              if (cell.key.startsWith('empty-leading-')) {
                return <div key={cell.key} className="request-day-cell request-day-cell-empty" />
              }

              return (
                <button
                  type="button"
                  key={cell.key}
                  className={`request-day-cell ${!isManagingBlockedDates && isSelected ? 'request-day-selected' : ''} ${!isManagingBlockedDates && isBulkPending ? 'request-day-bulk-pending' : ''} ${!isManagingBlockedDates && isIndividualPending ? 'request-day-multi-selected' : ''} ${isUserRequestBlocked ? 'request-day-user-blocked' : ''} ${isManagingBlockedDates && isUserRequestBlocked ? 'request-day-blocked-draft' : ''}`}
                  aria-pressed={isManagingBlockedDates ? isUserRequestBlocked : undefined}
                  disabled={isManagingBlockedDates && isBlockedDateSaving}
                  onClick={() => {
                    if (isManagingBlockedDates) {
                      setBlockedDateDraft((current) => (
                        current.includes(dateKey)
                          ? current.filter((value) => value !== dateKey)
                          : [...current, dateKey].sort()
                      ))
                      return
                    }
                    if (
                      isUserRequestBlocked
                      && (
                        (calendarRequestView === 'INDIVIDUAL' && selectedScope === 'USER')
                        || (calendarRequestView === 'BULK' && bulkScope === 'USER')
                      )
                    ) {
                      setSelectedDate(dateKey)
                      setIndividualSelectedDates([dateKey])
                      setBulkPendingDates((current) => current.filter((value) => value !== dateKey))
                      return
                    }
                    if (
                      isSchedulerMode
                      && calendarRequestView === 'BULK'
                      && patternMode === 'SELECTED'
                    ) {
                      setSelectedDate(dateKey)
                      setBulkPendingDates((current) => (
                        current.includes(dateKey)
                          ? current.filter((value) => value !== dateKey)
                          : [...current, dateKey].sort()
                      ))
                    } else if (calendarRequestView === 'INDIVIDUAL' && requestType !== 'NONE') {
                      setIndividualSelectedDates((current) => {
                        if (current.includes(dateKey)) {
                          if (current.length === 1) return current
                          const next = current.filter((value) => value !== dateKey)
                          if (selectedDate === dateKey) setSelectedDate(next[next.length - 1])
                          return next
                        }
                        setSelectedDate(dateKey)
                        return [...current, dateKey].sort()
                      })
                    } else {
                      setSelectedDate(dateKey)
                      setIndividualSelectedDates([dateKey])
                    }
                  }}
                >
                  <div className="request-day-header">
                    <span>{cell.date.getUTCDate()}</span>
                    {isSchedulerMode && (
                      <span className="request-day-counts">U: {requestCounts.USER}, A: {requestCounts.ADMIN}</span>
                    )}
                  </div>
                  {!isManagingBlockedDates && (isBulkPending || isIndividualPending) && <span className="bulk-date-selection-indicator">Selected</span>}
                  {isUserRequestBlocked && <span className="request-date-blocked-label">User requests blocked</span>}
                  {willUnblock && <span className="bulk-date-selection-indicator">Will unblock</span>}
                  {dateRequests.map((item) => (
                    <RequestCalendarChip key={item.id} item={item} />
                  ))}
                </button>
              )
            })}
          </div>
        </section>

        <section className="request-editor" hidden={isManagingBlockedDates}>
          <h3>
            {individualSelectedDates.length > 1
              ? `${individualSelectedDates.length} dates selected`
              : formatDisplayDate(selectedDateUtc)}
          </h3>
          {isSchedulerMode && (
            <div className="request-scope-toggle">
              <button
                type="button"
                className={`request-mode-user ${selectedScope === 'USER' ? 'active' : ''}`}
                aria-pressed={selectedScope === 'USER'}
                onClick={() => {
                  setSelectedScope('USER')
                  if (weight === 'FIXED') setWeight('MEDIUM')
                }}
              >
                Edit as User
              </button>
              <button
                type="button"
                className={`request-mode-admin ${selectedScope === 'ADMIN' ? 'active' : ''}`}
                aria-pressed={selectedScope === 'ADMIN'}
                onClick={() => {
                  setSelectedScope('ADMIN')
                  setWeight(canManageFixedRequests ? 'FIXED' : 'MEDIUM')
                }}
              >
                Edit as Admin
              </button>
              <button
                type="button"
                className={`request-mode-nights ${nightsOnly ? 'active' : ''}`}
                aria-pressed={nightsOnly}
                onClick={() => {
                  const nextNightsOnly = !nightsOnly
                  setNightsOnly(nextNightsOnly)
                  if (nextNightsOnly) {
                    setSelectedShiftTemplateIds((current) => current.filter((templateId) => (
                      contextData.shift_templates.some((template) => (
                        template.id === templateId && template.night_shift
                      ))
                    )))
                  }
                }}
              >
                Nights Only
              </button>
            </div>
          )}

          {isSchedulerMode && (
            <div className={`request-mode-status request-mode-status-${selectedScope.toLowerCase()}`} aria-live="polite">
              Entering an {selectedScope === 'ADMIN' ? 'Admin' : 'User'} request
              {nightsOnly ? ' · Nights only' : ''}
            </div>
          )}

          {!isSchedulerMode && individualSelectedDates.length === 1 && existingForSelectedDate.userRequest && (
            <div className="request-existing-note">Your existing request for this date is loaded below.</div>
          )}

          {selectedUserRequestBlocked && (
            <div className="request-blocked-date-warning">
              User requests are blocked on this date. Existing User requests may be removed, but no new User request can be saved. Admin requests are unaffected.
            </div>
          )}

          <label className="facility-field">
            <span>Request Type</span>
            <select
              value={requestType}
              onChange={(event) => {
                const nextType = event.target.value as RequestType
                setRequestType(nextType)
                if (nextType === 'NONE') {
                  setIndividualSelectedDates([selectedDate])
                } else if (!individualSelectedDates.length) {
                  setIndividualSelectedDates([selectedDate])
                }
                if (nextType === 'NONE' || nextType === 'DAY_OFF' || nextType === 'DAY_ON') {
                  setSelectedShiftTemplateIds([])
                }
                if (nextType === 'SHIFT_ON' && selectedShiftTemplateIds.length > 1) {
                  setSelectedShiftTemplateIds(selectedShiftTemplateIds.slice(0, 1))
                }
              }}
              disabled={!canEdit}
            >
              {availableRequestTypes.map((option) => (
                <option key={option.value} value={option.value}>
                  {option.label}
                </option>
              ))}
            </select>
          </label>

          {shiftSelectionMode !== 'none' && (
            <fieldset className="days-fieldset">
              <legend>
                {requestType === 'SHIFT_ON'
                  ? individualSelectedDates.length > 1
                    ? 'Available Shifts On Every Selected Date'
                    : 'Available Shifts On This Date'
                  : 'Shift Templates'}
              </legend>
              <div className="request-template-list">
                {individualShiftTemplateOptions.map((template) => (
                  <label key={template.id} className="day-option">
                    <input
                      type={shiftSelectionMode === 'single' ? 'radio' : 'checkbox'}
                      name="single-request-template"
                      checked={selectedShiftTemplateIds.includes(template.id)}
                      onChange={() => handleToggleTemplate(template.id, shiftSelectionMode === 'single')}
                      disabled={!canEdit}
                    />
                    <span>{template.name} ({template.facility_name})</span>
                  </label>
                ))}
                {!individualShiftTemplateOptions.length && (
                  <div className="empty-state">
                    {requestType === 'SHIFT_ON'
                      ? individualSelectedDates.length > 1
                        ? 'No single shift template is available on every selected date.'
                        : 'No shift templates are available on this date.'
                      : 'No shift templates are available.'}
                  </div>
                )}
              </div>
            </fieldset>
          )}

          {requestType !== 'NONE' && (
            <>
              <label className="facility-field">
                <span>Weight</span>
                <select value={weight} onChange={(event) => setWeight(event.target.value as Weight)} disabled={!canEdit}>
                  {fixedRequestIsReadOnly && <option value="FIXED">Fixed (permission required)</option>}
                  {WEIGHTS.filter((option) => (
                    option.value !== 'FIXED' || (selectedScope === 'ADMIN' && canManageFixedRequests)
                  )).map((option) => (
                    <option key={option.value} value={option.value}>
                      {option.label}
                    </option>
                  ))}
                </select>
              </label>
              {weight === 'FIXED' && (
                <div className="request-existing-note">
                  {fixedRequestIsReadOnly
                    ? 'You may view this Fixed request, but separate Fixed request permission is required to change or remove it.'
                    : 'Fixed is a high-penalty preference, not a hard constraint.'}
                </div>
              )}
              <div className="request-existing-note request-date-selection-note">
                Select additional calendar dates before saving. Click a selected date again to remove it.
              </div>
              <div className="request-selected-date-summary">
                {individualSelectedDates.map((dateValue) => (
                  <span key={dateValue}>{formatDisplayDate(parseIsoDateToUtc(dateValue))}</span>
                ))}
              </div>
            </>
          )}

          {requestLimitMessage && <div className="facilities-error">{requestLimitMessage}</div>}

          <div className="request-editor-actions">
            <button type="button" onClick={saveRequest} disabled={!canEdit || isSaving || Boolean(requestLimitMessage) || fixedRequestIsReadOnly || individualSelectedDates.length === 0 || (selectedUserRequestBlocked && requestType !== 'NONE')}>
              {isSaving
                ? 'Saving...'
                : individualSelectedDates.length > 1
                  ? `Save ${individualSelectedDates.length} Requests`
                  : 'Save'}
            </button>
          </div>
        </section>
      </div>

      {isSchedulerMode && !isManagingBlockedDates && (
        <section className="request-bulk-panel">
          <div className="request-bulk-header">
            <h3>Bulk Requests</h3>
            <div className="request-clear-actions">
              <button
                type="button"
                onClick={() => clearAllRequests('USER')}
                disabled={!canEdit || clearingScope !== null}
              >
                {clearingScope === 'USER' ? 'Clearing User Requests...' : 'Clear All User Requests'}
              </button>
              <button
                type="button"
                onClick={() => clearAllRequests('ADMIN')}
                disabled={!canEdit || clearingScope !== null}
              >
                {clearingScope === 'ADMIN' ? 'Clearing Admin Requests...' : 'Clear All Admin Requests'}
              </button>
            </div>
          </div>
          <div className="request-bulk-grid">
            <div className="request-bulk-recipient-area">
              <div className="request-recipient-tabs">
                <button type="button" className={bulkRecipientTab === 'USERS' ? 'active' : ''} onClick={() => setBulkRecipientTab('USERS')}>Select Users</button>
                <button type="button" className={bulkRecipientTab === 'GROUPS' ? 'active' : ''} onClick={() => setBulkRecipientTab('GROUPS')}>
                  Group Requests
                  {(contextData.request_groups ?? []).some((group) => group.needs_attention) && <span className="request-attention-dot" title="A group needs attention" />}
                </button>
              </div>

              {bulkRecipientTab === 'USERS' ? (
                <fieldset className="days-fieldset request-recipient-list">
                  <legend>
                    <span>{bulkPhysicianIds.length} individually selected</span>
                    <button
                      type="button"
                      className="request-clear-user-selection"
                      onClick={() => setBulkPhysicianIds([])}
                      disabled={!canEdit || bulkPhysicianIds.length === 0}
                    >
                      Clear
                    </button>
                  </legend>
                  <div className="request-template-list">
                    {contextData.physicians.map((physician) => (
                      <label key={physician.id} className="day-option">
                        <input
                          type="checkbox"
                          checked={bulkPhysicianIds.includes(physician.id)}
                          onChange={() => {
                            setBulkPhysicianIds((current) => (
                              current.includes(physician.id)
                                ? current.filter((value) => value !== physician.id)
                                : [...current, physician.id]
                            ))
                            setCalendarRequestView('BULK')
                          }}
                        />
                        <span>{physician.name}</span>
                      </label>
                    ))}
                  </div>
                </fieldset>
              ) : (
                <div className="request-group-pane">
                  {(contextData.request_groups ?? []).some((group) => group.needs_attention) && (
                    <div className="request-group-attention">A group has no members. Add a member or delete it before using groups.</div>
                  )}
                  <div className="request-group-toolbar">
                    <input value={groupSearch} onChange={(event) => setGroupSearch(event.target.value)} placeholder="Search groups" />
                    <button type="button" onClick={beginCreateGroup}>New Group</button>
                  </div>
                  <div className="request-group-list">
                    {filteredRequestGroups.map((group) => (
                      <div key={group.id} className={`request-group-row ${group.needs_attention ? 'needs-attention' : ''}`}>
                        <label>
                          <input
                            type="checkbox"
                            checked={selectedGroupIds.includes(group.id)}
                            disabled={group.needs_attention || group.member_count === 0}
                            onChange={() => {
                              setSelectedGroupIds((current) => (
                                current.includes(group.id)
                                  ? current.filter((groupId) => groupId !== group.id)
                                  : [...current, group.id]
                              ))
                              setCalendarRequestView('BULK')
                            }}
                          />
                          <span><strong>{group.name}</strong><small>{group.member_count} member{group.member_count === 1 ? '' : 's'}{group.needs_attention ? ' · Needs attention' : ''}</small></span>
                        </label>
                        <div>
                          <button type="button" onClick={() => beginEditGroup(group)}>Edit</button>
                          <button type="button" className="danger" onClick={() => deleteRequestGroup(group)}>Delete</button>
                        </div>
                      </div>
                    ))}
                    {!filteredRequestGroups.length && <div className="empty-state">No saved request groups.</div>}
                  </div>
                  <div className="request-group-editor">
                    <strong>{editingGroupId === null ? 'Create Group' : 'Edit Group'}</strong>
                    <input value={groupName} onChange={(event) => setGroupName(event.target.value)} placeholder="Group name" />
                    <div className="request-group-member-list">
                      {contextData.physicians.map((physician) => (
                        <label key={physician.id}>
                          <input
                            type="checkbox"
                            checked={groupMemberIds.includes(physician.id)}
                            onChange={() => setGroupMemberIds((current) => (
                              current.includes(physician.id)
                                ? current.filter((physicianId) => physicianId !== physician.id)
                                : [...current, physician.id]
                            ))}
                          />
                          {physician.name}
                        </label>
                      ))}
                    </div>
                    {editingGroupId !== null && (contextData.request_groups.find((group) => group.id === editingGroupId)?.members ?? []).filter((member) => !member.eligible).map((member) => (
                      <div key={member.domain_membership_id} className="request-group-retained-member">{member.name} retained · {member.excluded_reason}</div>
                    ))}
                    <div className="request-group-editor-actions">
                      <button type="button" onClick={saveRequestGroup} disabled={isGroupSaving}>{isGroupSaving ? 'Saving…' : 'Save Group'}</button>
                      {(editingGroupId !== null || groupName || groupMemberIds.length > 0) && <button type="button" onClick={beginCreateGroup}>Cancel</button>}
                    </div>
                  </div>
                </div>
              )}
              <div className="request-recipient-summary">{combinedBulkPhysicianIds.length} unique recipient{combinedBulkPhysicianIds.length === 1 ? '' : 's'} selected</div>
            </div>

            <div className="request-bulk-settings-stack">

            <label className="facility-field">
              <span>Request Mode</span>
              <select
                value={bulkScope}
                onChange={(event) => {
                  const nextScope = event.target.value as RequestScope
                  setBulkScope(nextScope)
                  if (nextScope === 'ADMIN') {
                    setBulkWeight(canManageFixedRequests ? 'FIXED' : 'MEDIUM')
                  } else if (bulkWeight === 'FIXED') {
                    setBulkWeight('MEDIUM')
                  }
                }}
                disabled={!canEdit}
              >
                <option value="USER">User request</option>
                <option value="ADMIN">Admin request</option>
              </select>
            </label>

            <label className="facility-field">
              <span>Request Type</span>
              <select
                value={bulkRequestType}
                onChange={(event) => {
                  const nextType = event.target.value as StoredRequestType
                  setBulkRequestType(nextType)
                  if (nextType === 'DAY_OFF' || nextType === 'DAY_ON') {
                    setBulkShiftTemplateIds([])
                  }
                  if (nextType === 'SHIFT_ON' && bulkShiftTemplateIds.length > 1) {
                    setBulkShiftTemplateIds(bulkShiftTemplateIds.slice(0, 1))
                  }
                }}
                disabled={!canEdit}
              >
                <option value="DAY_OFF">Day Off</option>
                <option value="SHIFT_OFF">Shift Off</option>
                <option value="DAY_ON">Day On</option>
                <option value="SHIFT_ON">Shift On</option>
              </select>
            </label>

            {bulkShiftSelectionMode !== 'none' && (
              <fieldset className="days-fieldset">
                <legend>Shift Templates</legend>
                <div className="request-template-list">
                  {bulkShiftTemplateOptions.map((template) => (
                    <label key={template.id} className="day-option">
                      <input
                        type={bulkShiftSelectionMode === 'single' ? 'radio' : 'checkbox'}
                        name="bulk-template"
                        checked={bulkShiftTemplateIds.includes(template.id)}
                        onChange={() => handleToggleTemplate(template.id, bulkShiftSelectionMode === 'single', true)}
                        disabled={!canEdit}
                      />
                      <span>{template.name} ({template.facility_name})</span>
                    </label>
                  ))}
                  {!bulkShiftTemplateOptions.length && (
                    <div className="empty-state">
                      {bulkRequestType === 'SHIFT_ON'
                        ? 'No single shift is available on every selected date.'
                        : 'No shift templates are available.'}
                    </div>
                  )}
                </div>
              </fieldset>
            )}

            <label className="facility-field">
              <span>Weight</span>
              <select value={bulkWeight} onChange={(event) => setBulkWeight(event.target.value as Weight)} disabled={!canEdit}>
                {WEIGHTS.filter((option) => (
                  option.value !== 'FIXED' || (bulkScope === 'ADMIN' && canManageFixedRequests)
                )).map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </label>
            {bulkWeight === 'FIXED' && (
              <div className="request-existing-note">Fixed is a high-penalty preference, not a hard constraint.</div>
            )}
            </div>
          </div>

          <div className="request-pattern-panel">
            <h4>Pattern Helper</h4>
            <div className="request-existing-note">
              {patternMode === 'SELECTED'
                ? `${bulkPendingDates.length} calendar date${bulkPendingDates.length === 1 ? '' : 's'} ready to add. Click dates to select or deselect them.`
                : `Anchor date: ${formatDisplayDate(selectedDateUtc)}. Select a calendar date to change the anchor.`}
            </div>
            <div className="request-pattern-grid">
              <label className="facility-field">
                <span>Pattern</span>
                <select
                  value={patternMode}
                  onChange={(event) => {
                    const nextMode = event.target.value as BulkPatternMode
                    setPatternMode(nextMode)
                    if (nextMode !== 'SELECTED') {
                      setBulkPendingDates([])
                    }
                  }}
                >
                  <option value="SELECTED">Selected dates only</option>
                  <option value="EVERY">Every selected day of week</option>
                  <option value="NTH">Nth selected day of month</option>
                  <option value="REMAINING">Remaining selected day(s) in block</option>
                </select>
              </label>

              <button
                type="button"
                onClick={applyPattern}
                disabled={!canEdit || (patternMode === 'SELECTED' && bulkPendingDates.length === 0)}
              >
                {patternMode === 'SELECTED' ? 'Add Dates' : 'Apply Pattern'}
              </button>
            </div>

            <div className="request-bulk-selected-dates">
              <strong>Selected Dates ({bulkSelectedDates.length})</strong>
              <div className="facility-chip-list">
                {bulkSelectedDates.map((dateValue) => (
                  <button
                    key={dateValue}
                    type="button"
                    className="facility-chip request-selected-date-chip"
                    onClick={() => {
                      setBulkSelectedDates(current => removeBulkRequestDate(current, dateValue))
                      setError(null)
                    }}
                    title="Click to remove this date"
                  >
                    {dateValue}
                  </button>
                ))}
              </div>
            </div>
          </div>

          <div className="request-bulk-preview">
            {bulkPreview ? (
              <>
                <strong>{bulkPreview.request_count} requests · {bulkPreview.recipient_count} users · {bulkPreview.date_count} dates</strong>
                <span>{bulkPreview.request_scope === 'ADMIN' ? 'Admin' : 'User'} · {requestTypeLabel(bulkPreview.request_type)} · {requestWeightLabel(bulkPreview.weight)}</span>
                {!!bulkPreview.selected_groups.length && <span>Groups: {bulkPreview.selected_groups.map((group) => group.name).join(', ')}</span>}
                {!!bulkPreview.excluded_users.length && (
                  <div className="request-preview-warning">
                    <strong>Excluded from this operation</strong>
                    {bulkPreview.excluded_users.map((item) => <span key={`${item.group_id}-${item.name}`}>{item.name} ({item.group_name}) — {item.reason}</span>)}
                  </div>
                )}
                {!!bulkPreview.duplicate_requests.length && (
                  <div className="request-preview-warning">
                    <strong>Same-mode requests will be replaced only after confirmation</strong>
                    {bulkPreview.duplicate_requests.map((item) => (
                      <span key={item.request_id}>{item.physician_name} · {item.date} · {requestTypeLabel(item.request_type)} · {requestWeightLabel(item.weight)}</span>
                    ))}
                  </div>
                )}
                {!!bulkPreview.skipped_requests.length && (
                  <div className="request-preview-warning">
                    <strong>Skipped because the shift is not eligible or available</strong>
                    {bulkPreview.skipped_requests.map((item, index) => (
                      <span key={`${item.physician_id}-${item.date}-${index}`}>{item.physician_name} · {item.date} — {item.message}</span>
                    ))}
                  </div>
                )}
                {!!bulkPreview.validation_conflicts.length && (
                  <div className="request-preview-error">
                    <strong>Resolve before saving</strong>
                    {bulkPreview.validation_conflicts.map((item, index) => (
                      <span key={`${item.physician_id}-${item.date}-${index}`}>{item.physician_name} · {item.date} — {item.message}</span>
                    ))}
                  </div>
                )}
              </>
            ) : (
              <>Ready to review {bulkRequestCount} requests for {combinedBulkPhysicianIds.length} users on {bulkSelectedDates.length} dates.</>
            )}
          </div>

          <div className="request-editor-actions">
            {bulkPreview ? (
              <>
                <button type="button" onClick={() => setBulkPreview(null)} disabled={isBulkSaving}>Back</button>
                <button type="button" onClick={confirmBulkRequests} disabled={!canEdit || isBulkSaving || !bulkPreview.can_save}>
                  {isBulkSaving ? 'Saving Bulk Requests...' : bulkPreview.duplicate_requests.length ? 'Confirm and Replace Duplicates' : 'Confirm and Save'}
                </button>
              </>
            ) : (
              <button type="button" onClick={reviewBulkRequests} disabled={!canEdit || isBulkSaving}>
                {isBulkSaving ? 'Reviewing...' : 'Review Bulk Requests'}
              </button>
            )}
          </div>
        </section>
      )}
    </div>
  )
}
