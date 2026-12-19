import React, { useState, useEffect, useRef } from 'react'
import { useNavigate } from 'react-router-dom'
import { useAuth } from '../contexts/AuthContext'
import { API_BASE } from '../api'
import { notificationDate, personalTradeUrl } from '../utils/notificationLinks'
import { calendarYearOptions, isVisibleInAvailableShifts, pendingTradeHighlights, shiftHasStarted, tradeRequestAttention } from '../utils/regressionRules'

type APIShift = {
  id: number | null
  shift_instance_id: number
  facility: number
  facility_name: string
  facility_short_name: string
  facility_sort_order: number
  physician: number | null
  physician_name: string
  role: string
  role_display: string
  date: string
  start_datetime: string
  start_time: string
  end_time: string
  status: string
  status_display: string
  posting_mode: 'PICKUP' | 'TRADE_ONLY' | null
  posting_comment: string
  can_pick_up: boolean
  pickup_ineligibility_reason: string
  split_group_id: number | null
  split_group_start_time: string | null
  is_split: boolean
  domain: number
  domain_name: string
  region: number
  region_name: string
}

type DomainOption = {
  id: number
  name: string
  region: number
  region_name: string
  active: boolean
}

type FacilityOption = {
  id: number
  color: string
}

type AddShiftTemplate = {
  id: number
  name: string
  facility: number
  facility_name: string
  start_time: string
  end_time: string
  night_shift: boolean
  weekend_days: string[]
  default_staffing_count: number
}

type AddShiftContext = {
  domain: { id: number; name: string }
  active_templates: AddShiftTemplate[]
  archived_templates: AddShiftTemplate[]
  facilities: Array<{ id: number; name: string; short_name: string; timezone: string }>
  physicians: Array<{ id: number; name: string }>
}

type RequestBlockReminder = {
  id: number
  name: string
  domain: number
  region: number
  request_open_datetime: string
  request_close_datetime: string
  can_submit_own_requests: boolean
}

type Shift = {
  assignmentId: number | null
  instanceId: number
  physicianId: number | null
  facility: string
  facilityColor: string
  facilityOrder: number
  shift: string
  role: string
  physician_name: string
  date: string
  startDateTime: string
  status: string
  postingMode: 'PICKUP' | 'TRADE_ONLY' | null
  postingComment: string
  canPickUp: boolean
  pickupIneligibilityReason: string
  startTime: string
  endTime: string
  splitGroupId: number | null
  splitGroupStartTime: string | null
  isSplit: boolean
  domainId: number
  domainName: string
}

const DOMAIN_RIBBON_COLORS = [
  '#8b5cf6',
  '#14b8a6',
  '#f59e0b',
  '#38bdf8',
  '#f43f5e',
  '#84cc16',
  '#e879f9',
  '#fb7185',
]

function domainPriority(domain: Pick<DomainOption, 'name'>) {
  const normalized = domain.name.trim().toLowerCase()
  if (normalized === 'physician') return 0
  if (normalized === 'app') return 1
  return 2
}

function domainRibbonColor(domain: Pick<DomainOption, 'name'>, fallbackIndex: number) {
  const normalized = domain.name.trim().toLowerCase()
  if (normalized === 'physician') return DOMAIN_RIBBON_COLORS[0]
  if (normalized === 'app') return DOMAIN_RIBBON_COLORS[1]
  return DOMAIN_RIBBON_COLORS[(fallbackIndex + 2) % DOMAIN_RIBBON_COLORS.length]
}

type Trade = {
  id: number
  open_shift?: { date: string; facility: string } | null
  trade_type: 'PICKUP' | 'TRADE'
  status_display: string
  status: 'PENDING_RECIPIENT' | 'PENDING_SCHEDULER' | 'DECLINED' | 'APPROVED' | 'CANCELLED' | 'EXPIRED'
  note: string
  requester_id: number
  recipient_id: number | null
  offered_assignment: { id: number; physician_name: string; date: string; facility: string; start_time: string; end_time: string }
  requested_assignment: { id: number; physician_name: string; date: string; facility: string; start_time: string; end_time: string } | null
  can_accept: boolean
  can_cancel: boolean
  can_review: boolean
  is_unseen: boolean
}

type PhysicianOption = {
  id: number
  first_name: string
  last_name: string
  display_name: string
  active: boolean
  domain_memberships: Array<{
    domain_id: number
    clinically_active: boolean
    active: boolean
  }>
}

type TradeOption = {
  id: number
  physician_id: number
  physician_name: string
  date: string
  facility: string
  start_time: string
  end_time: string
}

type ScheduleDateComment = {
  id: number | string
  source: 'ONE_TIME' | 'RECURRING'
  series_id: number | null
  date: string
  title: string
  details: string
  schedule_block: number | null
  domain?: number | null
  domain_name?: string | null
  updated_at: string
  recurrence_type?: 'WEEKLY' | 'MONTHLY'
  interval?: number
  monthly_ordinal?: number | null
  end_type?: 'NEVER' | 'ON_DATE' | 'AFTER_COUNT'
  end_date?: string | null
  occurrence_count?: number | null
}

const SHIFT_TONE_CLASS: Record<string, string> = {
  '7a-7p': 'shift-tone-day',
  '7p-7a': 'shift-tone-night',
  '9a-9p': 'shift-tone-long-day',
  '1p-1a': 'shift-tone-swing',
  'fast-track': 'shift-tone-fast-track',
  midday: 'shift-tone-midday',
}

function getShiftTone(role: string) {
  const normalized = role.toLowerCase().replace(/[^a-z0-9]+/g, '-')
  return SHIFT_TONE_CLASS[normalized] ?? 'shift-tone-default'
}

function formatDisplayTime(date: Date) {
  const hour = date.getHours()
  const suffix = hour < 12 ? 'a' : 'p'
  const displayHour = hour % 12 || 12
  const minutes = date.getMinutes()
  return `${displayHour}${minutes ? `:${String(minutes).padStart(2, '0')}` : ''}${suffix}`
}

function parseDateTime(dateValue: string, timeValue: string) {
  return new Date(`${dateValue}T${timeValue}`)
}

function formatClockValue(timeValue: string) {
  return formatDisplayTime(parseDateTime('2000-01-01', timeValue))
}

type CalendarProps = {
  shiftsRefreshToken: number
  forceUserView?: boolean
}

export default function Calendar({ shiftsRefreshToken, forceUserView = false }: CalendarProps){
  const { user } = useAuth()
  const navigate = useNavigate()
  const today = new Date()
  const initialDate = notificationDate(window.location.search) ?? today
  const linkedDomainId = Number(new URLSearchParams(window.location.search).get('domain'))
  const linkedDomainApplied = useRef(false)
  const linkedShiftOpened = useRef(false)
  const physicianFilterRef = useRef<HTMLDetailsElement>(null)
  const domainFilterRef = useRef<HTMLDetailsElement>(null)

  // viewDate represents the first day of the currently displayed month
  const [viewDate, setViewDate] = useState<Date>(new Date(initialDate.getFullYear(), initialDate.getMonth(), 1))
  const [selectedShift, setSelectedShift] = useState<Shift | null>(null)
  const [allShifts, setAllShifts] = useState<APIShift[]>([])
  const [domains, setDomains] = useState<DomainOption[]>([])
  const [facilities, setFacilities] = useState<FacilityOption[]>([])
  const [requestBlocks, setRequestBlocks] = useState<RequestBlockReminder[]>([])
  const [requestWindowNow, setRequestWindowNow] = useState(() => Date.now())
  const [selectedRegionId, setSelectedRegionId] = useState<number | null>(() => {
    const stored = Number(window.sessionStorage.getItem('atlas.schedule.region'))
    return Number.isInteger(stored) && stored > 0 ? stored : null
  })
  const [selectedDomainIds, setSelectedDomainIds] = useState<number[]>(() => {
    try {
      const stored = JSON.parse(window.sessionStorage.getItem('atlas.schedule.domains') ?? '[]')
      return Array.isArray(stored) ? stored.filter((value) => Number.isInteger(value)) : []
    } catch {
      return []
    }
  })
  const [physicians, setPhysicians] = useState<PhysicianOption[]>([])
  const [selectedPhysicianIds, setSelectedPhysicianIds] = useState<number[]>(() => new URLSearchParams(window.location.search).get('schedule') === 'mine' && user?.physician_id ? [user.physician_id] : [])
  const [showAvailableShifts, setShowAvailableShifts] = useState(false)
  const [isLoading, setIsLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [trades, setTrades] = useState<Trade[]>([])
  const [tradePolicy, setTradePolicy] = useState({ require_scheduler_approval: true, can_manage: false })
  const [showTrades, setShowTrades] = useState(() => (
    new URLSearchParams(window.location.search).get('trade_requests') === 'open'
  ))
  const [splitTime, setSplitTime] = useState('12:00')
  const [tradeOnlyPosting, setTradeOnlyPosting] = useState(false)
  const [postingComment, setPostingComment] = useState('')
  const [pickupConfirmation, setPickupConfirmation] = useState<'POSTED' | 'OPEN' | null>(null)
  const [tradeOptions, setTradeOptions] = useState<TradeOption[]>([])
  const [adminSwapOptions, setAdminSwapOptions] = useState<TradeOption[]>([])
  const [tradePartnerId, setTradePartnerId] = useState<number | ''>('')
  const [tradeTargetId, setTradeTargetId] = useState<number | ''>('')
  const [tradeNote, setTradeNote] = useState('')
  const [offeredAssignmentId, setOfferedAssignmentId] = useState<number | ''>('')
  const [reassignPhysicianId, setReassignPhysicianId] = useState<number | ''>('')
  const [unsplitPhysicianId, setUnsplitPhysicianId] = useState<number | ''>('')
  const [adminSwapAssignmentId, setAdminSwapAssignmentId] = useState<number | ''>('')
  const [openShiftPhysicianId, setOpenShiftPhysicianId] = useState<number | ''>('')
  const [dateComments, setDateComments] = useState<ScheduleDateComment[]>([])
  const [commentDate, setCommentDate] = useState<string | null>(null)
  const [commentTitle, setCommentTitle] = useState('')
  const [commentDetails, setCommentDetails] = useState('')
  const [commentRepeat, setCommentRepeat] = useState('NONE')
  const [commentEndType, setCommentEndType] = useState<'NEVER' | 'ON_DATE' | 'AFTER_COUNT'>('NEVER')
  const [commentEndDate, setCommentEndDate] = useState('')
  const [commentOccurrenceCount, setCommentOccurrenceCount] = useState(10)
  const [commentEditScope, setCommentEditScope] = useState<'THIS' | 'FUTURE' | 'ALL'>('THIS')
  const [isSavingComment, setIsSavingComment] = useState(false)
  const [actualStartTime, setActualStartTime] = useState('')
  const [actualEndTime, setActualEndTime] = useState('')
  const [isMutating, setIsMutating] = useState(false)
  const [localRefreshToken, setLocalRefreshToken] = useState(0)
  const [showAddShift, setShowAddShift] = useState(false)
  const [addShiftContext, setAddShiftContext] = useState<AddShiftContext | null>(null)
  const [addShiftDomainId, setAddShiftDomainId] = useState<number | ''>('')
  const [addShiftSource, setAddShiftSource] = useState<'ACTIVE_TEMPLATE' | 'ARCHIVED_TEMPLATE' | 'CUSTOM'>('ACTIVE_TEMPLATE')
  const [addShiftTemplateId, setAddShiftTemplateId] = useState<number | ''>('')
  const [addShiftDate, setAddShiftDate] = useState('')
  const [addShiftFacilityId, setAddShiftFacilityId] = useState<number | ''>('')
  const [addShiftStart, setAddShiftStart] = useState('07:00')
  const [addShiftEnd, setAddShiftEnd] = useState('19:00')
  const [addShiftStaffing, setAddShiftStaffing] = useState('1')
  const [addShiftNight, setAddShiftNight] = useState(false)
  const [addShiftWeekend, setAddShiftWeekend] = useState(false)
  const [addShiftPhysicianId, setAddShiftPhysicianId] = useState<number | ''>('')
  const [isLoadingAddShift, setIsLoadingAddShift] = useState(false)

  // Fetch shifts from API
  useEffect(() => {
    const fetchShifts = async () => {
      try {
        setLoadError(null)
        const [shiftsResponse, physiciansResponse, tradesResponse, policyResponse, commentsResponse, domainsResponse, requestBlocksResponse, facilitiesResponse] = await Promise.all([
          fetch(`${API_BASE}/published-schedule/`, { credentials: 'include', cache: 'no-store' }),
          fetch(`${API_BASE}/physicians/`, { credentials: 'include' }),
          fetch(personalTradeUrl(API_BASE, window.location.search), { credentials: 'include', cache: 'no-store' }),
          fetch(`${API_BASE}/shift-trade-policy/`, { credentials: 'include' }),
          fetch(`${API_BASE}/published-schedule-comments/`, { credentials: 'include' }),
          fetch(`${API_BASE}/domains/?active=true&accessible=true`, { credentials: 'include' }),
          fetch(`${API_BASE}/schedule-blocks/`, { credentials: 'include' }),
          fetch(`${API_BASE}/facilities/?active=true`, { credentials: 'include' }),
        ])
        if (!shiftsResponse.ok || !physiciansResponse.ok || !domainsResponse.ok) {
          throw new Error('Unable to load the schedule filters')
        }
        const [shiftsData, physiciansData, tradesData, policyData, commentsData, domainsData, requestBlocksData, facilitiesData] = await Promise.all([
          shiftsResponse.json(),
          physiciansResponse.json(),
          tradesResponse.ok ? tradesResponse.json() : [],
          policyResponse.ok ? policyResponse.json() : tradePolicy,
          commentsResponse.ok ? commentsResponse.json() : [],
          domainsResponse.json(),
          requestBlocksResponse.ok ? requestBlocksResponse.json() : [],
          facilitiesResponse.ok ? facilitiesResponse.json() : [],
        ])
        setAllShifts(shiftsData)
        setPhysicians(physiciansData)
        setTrades(tradesData)
        setTradePolicy(policyData)
        setDateComments(commentsData)
        setDomains(domainsData)
        setFacilities(Array.isArray(facilitiesData) ? facilitiesData : [])
        setRequestBlocks(requestBlocksData)
      } catch (error) {
        console.error('Error fetching shifts:', error)
        setLoadError(error instanceof Error ? error.message : 'Unable to load the schedule')
      } finally {
        setIsLoading(false)
      }
    }

    fetchShifts()
  }, [shiftsRefreshToken, localRefreshToken])

  useEffect(() => {
    const closePhysicianFilter = (event: MouseEvent) => {
      for (const menu of [physicianFilterRef.current, domainFilterRef.current]) {
        if (menu?.open && event.target instanceof Node && !menu.contains(event.target)) {
          menu.removeAttribute('open')
        }
      }
    }

    document.addEventListener('mousedown', closePhysicianFilter)
    return () => document.removeEventListener('mousedown', closePhysicianFilter)
  }, [])

  useEffect(() => {
    const timer = window.setInterval(() => setRequestWindowNow(Date.now()), 60_000)
    return () => window.clearInterval(timer)
  }, [])

  useEffect(() => {
    const now = Date.now()
    const nextStart = Math.min(...allShifts
      .map((shift) => new Date(shift.start_datetime).getTime())
      .filter((startAt) => Number.isFinite(startAt) && startAt > now))
    if (!Number.isFinite(nextStart)) return
    const timer = window.setTimeout(() => {
      setRequestWindowNow(Date.now())
      setLocalRefreshToken((current) => current + 1)
    }, Math.min(nextStart - now + 50, 2_147_000_000))
    return () => window.clearTimeout(timer)
  }, [allShifts])

  const regions = Array.from(new Map(
    domains.map((domain) => [domain.region, { id: domain.region, name: domain.region_name }]),
  ).values())
  const domainsForRegion = domains.filter((domain) => domain.region === selectedRegionId)

  useEffect(() => {
    if (!domains.length) return
    if (!linkedDomainApplied.current && linkedDomainId) {
      linkedDomainApplied.current = true
      const linkedDomain = domains.find((domain) => domain.id === linkedDomainId)
      if (linkedDomain) {
        setSelectedRegionId(linkedDomain.region)
        setSelectedDomainIds([linkedDomain.id])
        return
      }
    }
    const nextRegionId = regions.some((region) => region.id === selectedRegionId)
      ? selectedRegionId
      : regions[0]?.id ?? null
    const regionDomainIds = domains
      .filter((domain) => domain.region === nextRegionId)
      .map((domain) => domain.id)
    const validSelectedIds = selectedDomainIds.filter((id) => regionDomainIds.includes(id))
    const nextDomainIds = validSelectedIds.length ? validSelectedIds : regionDomainIds
    if (nextRegionId !== selectedRegionId) setSelectedRegionId(nextRegionId)
    if (nextDomainIds.join(',') !== selectedDomainIds.join(',')) setSelectedDomainIds(nextDomainIds)
  }, [domains, regions, selectedDomainIds, selectedRegionId])

  useEffect(() => {
    if (selectedRegionId) window.sessionStorage.setItem('atlas.schedule.region', String(selectedRegionId))
  }, [selectedRegionId])

  useEffect(() => {
    if (selectedDomainIds.length) {
      window.sessionStorage.setItem('atlas.schedule.domains', JSON.stringify(selectedDomainIds))
    }
  }, [selectedDomainIds])

  const selectedDomainSet = new Set(selectedDomainIds)
  const clinicallyActiveDomainIds = new Set(
    user?.domain_access
      .filter((access) => access.active && access.clinically_active)
      .map((access) => access.domain_id) ?? [],
  )
  const openRequestBlocks = requestBlocks
    .filter((block) => (
      block.region === selectedRegionId
      && selectedDomainSet.has(block.domain)
      && clinicallyActiveDomainIds.has(block.domain)
      && block.can_submit_own_requests
      && new Date(block.request_open_datetime).getTime() <= requestWindowNow
      && requestWindowNow <= new Date(block.request_close_datetime).getTime()
    ))
    .sort((left, right) => (
      new Date(left.request_close_datetime).getTime() - new Date(right.request_close_datetime).getTime()
      || left.name.localeCompare(right.name)
    ))
  const domainVisibleShifts = allShifts.filter((shift) => selectedDomainSet.has(shift.domain))
  const visiblePhysicianIds = new Set(
    domainVisibleShifts.flatMap((shift) => shift.physician == null ? [] : [shift.physician]),
  )
  const domainsInDisplayOrder = [...domainsForRegion]
    .sort((left, right) => (
      domainPriority(left) - domainPriority(right)
      || left.name.localeCompare(right.name)
      || left.id - right.id
    ))
  const selectedDomainsInDisplayOrder = domainsInDisplayOrder
    .filter((domain) => selectedDomainSet.has(domain.id))
  const showDomainGroups = selectedDomainsInDisplayOrder.length > 1
  const domainColorById = new Map(domainsInDisplayOrder.map((domain, index) => [
    domain.id,
    domainRibbonColor(domain, index),
  ]))
  const facilityColorById = new Map(facilities.map((facility) => [facility.id, facility.color]))

  const sortedPhysicians = physicians.filter((physician) => visiblePhysicianIds.has(physician.id)).sort((left, right) => {
    const leftName = left.display_name || `${left.first_name} ${left.last_name}`
    const rightName = right.display_name || `${right.first_name} ${right.last_name}`
    return leftName.localeCompare(rightName)
  })
  const assignablePhysicians = selectedShift == null
    ? []
    : physicians
      .filter((physician) => (
        physician.active
        && physician.domain_memberships.some((membership) => (
          membership.domain_id === selectedShift.domainId
          && membership.active
          && membership.clinically_active
        ))
      ))
      .sort((left, right) => {
        const leftName = left.display_name || `${left.first_name} ${left.last_name}`
        const rightName = right.display_name || `${right.first_name} ${right.last_name}`
        return leftName.localeCompare(rightName)
      })

  useEffect(() => {
    setSelectedPhysicianIds((current) => current.filter((id) => visiblePhysicianIds.has(id)))
  }, [selectedDomainIds.join(','), allShifts])
  const normalizedUserName = `${user?.first_name ?? ''} ${user?.last_name ?? ''}`.trim().toLowerCase()
  const userLastName = (user?.last_name ?? '').trim().toLowerCase()
  const exactNamePhysician = normalizedUserName
    ? physicians.find((physician) => (
        `${physician.first_name} ${physician.last_name}`.trim().toLowerCase() === normalizedUserName
        || physician.display_name.trim().toLowerCase() === normalizedUserName
      ))
    : undefined
  const lastNameMatches = userLastName
    ? physicians.filter((physician) => (
        physician.last_name.trim().toLowerCase() === userLastName
        || physician.display_name.trim().toLowerCase() === userLastName
      ))
    : []
  const myPhysicianId = user?.physician_id
    ?? exactNamePhysician?.id
    ?? (lastNameMatches.length === 1 ? lastNameMatches[0].id : null)
  const canManage = !forceUserView && Boolean(user?.can_manage_schedules)
  const addShiftDomains = domainsForRegion.filter((domain) => {
    if (forceUserView) return false
    if (user?.is_org_admin) return true
    return Boolean(user?.domain_access.some((access) => (
      access.active
      && access.domain_id === domain.id
      && access.permissions.includes('manage_published_assignments')
    )))
  })
  const selectedShiftPermissions = new Set(
    user?.domain_access.find((access) => (
      access.active && access.domain_id === selectedShift?.domainId
    ))?.permissions ?? [],
  )
  const hasSelectedShiftPermission = (permission: string) => Boolean(
    user?.is_org_admin || selectedShiftPermissions.has(permission)
  )
  const selectedShiftIsMine = selectedShift?.physicianId === myPhysicianId
  const canPostSelectedShift = Boolean(selectedShift && (
    (selectedShiftIsMine && hasSelectedShiftPermission('post_own_shifts'))
    || hasSelectedShiftPermission('manage_any_shift_posting')
  ))
  const canSplitSelectedShift = Boolean(selectedShift && (
    (selectedShiftIsMine && hasSelectedShiftPermission('split_own_shift'))
    || hasSelectedShiftPermission('split_any_published_shift')
  ))
  const canProposeSelectedTrade = Boolean(
    selectedShiftIsMine && hasSelectedShiftPermission('propose_trade')
  )
  const canManagePublishedAssignment = hasSelectedShiftPermission('manage_published_assignments')
  const canModifyAnyShiftTimes = hasSelectedShiftPermission('modify_any_published_shift_times')

  useEffect(() => {
    setTradeOptions([])
    setTradePartnerId('')
    setTradeTargetId('')
    setAdminSwapAssignmentId('')
    setOpenShiftPhysicianId('')
    setUnsplitPhysicianId('')
    setTradeNote('')
    setPickupConfirmation(null)
    if (
      !selectedShift?.assignmentId
      || selectedShift.physicianId !== myPhysicianId
      || shiftHasStarted(selectedShift.startDateTime)
    ) return
    fetch(`${API_BASE}/schedule-assignments/${selectedShift.assignmentId}/trade-options/`, { credentials: 'include' })
      .then(async (response) => {
        const data = await response.json()
        if (!response.ok) throw new Error(data.detail ?? 'Unable to load trade options.')
        setTradeOptions(data)
      })
      .catch((error) => setLoadError(error instanceof Error ? error.message : 'Unable to load trade options.'))
  }, [selectedShift?.assignmentId, selectedShift?.physicianId, selectedShift?.startDateTime, myPhysicianId])

  useEffect(() => {
    setAdminSwapOptions([])
    if (
      !selectedShift?.assignmentId
      || !canManagePublishedAssignment
      || shiftHasStarted(selectedShift.startDateTime)
    ) return
    fetch(`${API_BASE}/schedule-assignments/${selectedShift.assignmentId}/trade-options/?purpose=scheduler_swap`, { credentials: 'include' })
      .then(async (response) => {
        const data = await response.json()
        if (!response.ok) throw new Error(data.detail ?? 'Unable to load swap options.')
        setAdminSwapOptions(data)
      })
      .catch((error) => setLoadError(error instanceof Error ? error.message : 'Unable to load swap options.'))
  }, [selectedShift?.assignmentId, selectedShift?.startDateTime, canManagePublishedAssignment])

  const selectedPhysicianSet = new Set(selectedPhysicianIds)
  const isGroupSchedule = !showAvailableShifts && selectedPhysicianIds.length === 0
  const isMySchedule = !showAvailableShifts && myPhysicianId != null
    && selectedPhysicianIds.length === 1
    && selectedPhysicianIds[0] === myPhysicianId

  const returnToGroupSchedule = () => {
    setShowAvailableShifts(false)
    setSelectedPhysicianIds([])
  }

  const toggleMySchedule = () => {
    if (myPhysicianId == null) {
      return
    }
    setShowAvailableShifts(false)
    setSelectedPhysicianIds([myPhysicianId])
  }

  const toggleAvailableShifts = () => {
    if (myPhysicianId == null) return
    setShowAvailableShifts(true)
    setSelectedPhysicianIds([])
  }

  const togglePhysician = (physicianId: number) => {
    setShowAvailableShifts(false)
    setSelectedPhysicianIds((current) => (
      current.includes(physicianId)
        ? current.filter((id) => id !== physicianId)
        : [...current, physicianId]
    ))
  }

  const toggleDomain = (domainId: number) => {
    setSelectedDomainIds((current) => {
      if (current.includes(domainId)) {
        return current.length === 1 ? current : current.filter((id) => id !== domainId)
      }
      return [...current, domainId]
    })
  }

  const year = viewDate.getFullYear()
  const month = viewDate.getMonth() // 0 = January

  // compute month layout dynamically
  const startingDayOfWeek = new Date(year, month, 1).getDay()
  const daysInMonth = new Date(year, month + 1, 0).getDate()
  const totalCells = startingDayOfWeek + daysInMonth
  const rows = Math.ceil(totalCells / 7)
  const cells = rows * 7
  const calendarStart = new Date(year, month, 1 - startingDayOfWeek)
  const dateKey = (date: Date) => (
    `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
  )
  const days = Array.from({ length: cells }, (_, index) => {
    const date = new Date(calendarStart.getFullYear(), calendarStart.getMonth(), calendarStart.getDate() + index)
    return {
      date,
      key: dateKey(date),
      isCurrentMonth: date.getFullYear() === year && date.getMonth() === month,
    }
  })
  const visibleDateKeys = new Set(days.map((day) => day.key))
  const commentsByDate = new Map(dateComments
    .filter((comment) => comment.domain == null || selectedDomainSet.has(comment.domain))
    .map((comment) => [comment.date, comment]))

  // Convert API shifts to calendar format
  const shifts: Record<string, Shift[]> = {}
  domainVisibleShifts.forEach((apiShift) => {
    if (
      showAvailableShifts
      && myPhysicianId != null
      && !isVisibleInAvailableShifts(apiShift, myPhysicianId, requestWindowNow)
    ) {
      return
    }
    if (
      !showAvailableShifts && !isGroupSchedule
      && (apiShift.physician == null || !selectedPhysicianSet.has(apiShift.physician))
    ) {
      return
    }
    const startDate = parseDateTime(apiShift.date, apiShift.start_time)
    const endDate = parseDateTime(apiShift.date, apiShift.end_time)
    
    // Include the adjacent-month dates visible in the first and last weeks.
    if (visibleDateKeys.has(apiShift.date)) {
      // Format time range (e.g., "7a–7p")
      const shift = `${formatDisplayTime(startDate)}-${formatDisplayTime(endDate)}`
      
      // Format date string
      const dateStr = startDate.toLocaleDateString('en-US', { year: 'numeric', month: 'long', day: 'numeric' })
      
      // Capitalize status
      const statusCapitalized = apiShift.status_display
      
      if (!shifts[apiShift.date]) {
        shifts[apiShift.date] = []
      }
      
      shifts[apiShift.date].push({
        assignmentId: apiShift.id,
        instanceId: apiShift.shift_instance_id,
        physicianId: apiShift.physician,
        facility: apiShift.facility_short_name || apiShift.facility_name,
        facilityColor: facilityColorById.get(apiShift.facility) || '#94a3b8',
        facilityOrder: apiShift.facility_sort_order,
        shift,
        role: apiShift.role_display,
        physician_name: apiShift.physician_name,
        date: dateStr,
        startDateTime: apiShift.start_datetime,
        status: statusCapitalized,
        postingMode: apiShift.posting_mode,
        postingComment: apiShift.posting_comment,
        canPickUp: apiShift.can_pick_up,
        pickupIneligibilityReason: apiShift.pickup_ineligibility_reason,
        startTime: apiShift.start_time,
        endTime: apiShift.end_time,
        splitGroupId: apiShift.split_group_id,
        splitGroupStartTime: apiShift.split_group_start_time,
        isSplit: apiShift.is_split,
        domainId: apiShift.domain,
        domainName: apiShift.domain_name,
      })
    }
  })

  useEffect(() => {
    const instanceId = Number(new URLSearchParams(window.location.search).get('shift'))
    if (!instanceId || linkedShiftOpened.current) return
    const shift = Object.values(shifts).flat().find((item) => item.instanceId === instanceId && item.physicianId === user?.physician_id)
    if (shift) {
      linkedShiftOpened.current = true
      setSelectedShift(shift)
    }
  }, [allShifts, selectedDomainIds, selectedPhysicianIds, user?.physician_id])

  Object.values(shifts).forEach((dayShifts) => {
    dayShifts.sort((left, right) => {
      const facilityComparison = left.facilityOrder - right.facilityOrder
        || left.facility.localeCompare(right.facility)
      if (facilityComparison) return facilityComparison
      const leftAnchor = left.splitGroupStartTime || left.startTime
      const rightAnchor = right.splitGroupStartTime || right.startTime
      const anchorComparison = leftAnchor.localeCompare(rightAnchor)
      if (anchorComparison) return anchorComparison
      if (left.splitGroupId != null && left.splitGroupId === right.splitGroupId) {
        return left.startTime.localeCompare(right.startTime)
      }
      return left.startTime.localeCompare(right.startTime)
        || left.endTime.localeCompare(right.endTime)
        || left.role.localeCompare(right.role)
        || left.physician_name.localeCompare(right.physician_name)
    })
  })

  const hasShifts = Object.keys(shifts).length > 0

  const goPrev = () => setViewDate(d => new Date(d.getFullYear(), d.getMonth() - 1, 1))
  const goNext = () => setViewDate(d => new Date(d.getFullYear(), d.getMonth() + 1, 1))
  const goCurrentMonth = () => setViewDate(new Date(today.getFullYear(), today.getMonth(), 1))
  const isViewingCurrentMonth = year === today.getFullYear() && month === today.getMonth()
  const yearOptions = calendarYearOptions(
    allShifts.map((shift) => shift.date),
    today.getFullYear(),
    year,
  )
  const todayStart = new Date(today.getFullYear(), today.getMonth(), today.getDate())
  const dayCellClassName = (day: typeof days[number]) => {
    const classes = ['day-cell']
    if (!day.isCurrentMonth) classes.push('day-cell-adjacent')
    if (day.date.getTime() === todayStart.getTime()) classes.push('day-cell-today')
    else if (day.date < todayStart) classes.push('day-cell-past')
    return classes.join(' ')
  }
  const myAssignments = domainVisibleShifts.filter((shift): shift is APIShift & { id: number } => (
    myPhysicianId != null && shift.physician === myPhysicianId && shift.id != null
    && !shiftHasStarted(shift.start_datetime, requestWindowNow)
  ))
  const { pendingCount: pendingTradeCount, hasUnseenIncoming } = tradeRequestAttention(trades, myPhysicianId)
  const pendingTrades = trades.filter((trade) => ['PENDING_RECIPIENT', 'PENDING_SCHEDULER'].includes(trade.status))
  const { sentAssignmentIds, receivedAssignmentIds } = pendingTradeHighlights(trades, myPhysicianId)
  const statusClassForShift = (shift: Shift) => {
    if (shift.status.toLowerCase() === 'open') return 'shift-status-open'
    const isOwn = shift.physicianId === myPhysicianId
    if (isOwn) return 'shift-status-own'
    if (shift.assignmentId != null && sentAssignmentIds.has(shift.assignmentId)) return 'shift-status-trade-sent'
    if (shift.assignmentId != null && receivedAssignmentIds.has(shift.assignmentId)) return 'shift-status-trade-received'
    if (!isOwn && shift.postingMode) return 'shift-status-posted-other'
    return getShiftTone(shift.role)
  }
  const tradePartners = Array.from(new Map(
    tradeOptions.map((option) => [option.physician_id, option.physician_name]),
  ).entries()).sort((left, right) => left[1].localeCompare(right[1]))
  const selectedPartnerShifts = tradePartnerId === ''
    ? []
    : tradeOptions.filter((option) => option.physician_id === tradePartnerId)
  const selectedShiftHasStarted = selectedShift
    ? shiftHasStarted(selectedShift.startDateTime, requestWindowNow)
    : false

  const openCommentEditor = (date: string) => {
    if (!canManage) return
    if (selectedDomainIds.length !== 1) {
      setLoadError('Select one Domain before adding or editing a calendar comment.')
      return
    }
    const comment = commentsByDate.get(date)
    setCommentDate(date)
    setCommentTitle(comment?.title ?? '')
    setCommentDetails(comment?.details ?? '')
    setCommentRepeat(
      comment?.recurrence_type === 'MONTHLY'
        ? 'MONTHLY'
        : comment?.recurrence_type === 'WEEKLY'
          ? `WEEKLY_${comment.interval ?? 1}`
          : 'NONE',
    )
    setCommentEndType(comment?.end_type ?? 'NEVER')
    setCommentEndDate(comment?.end_date ?? '')
    setCommentOccurrenceCount(comment?.occurrence_count ?? 10)
    setCommentEditScope('THIS')
    setLoadError(null)
  }

  const commentRecurrencePayload = () => {
    if (commentRepeat === 'NONE' || !commentDate) return {}
    const selectedDate = parseDateTime(commentDate, '12:00')
    const occurrenceNumber = Math.ceil(selectedDate.getDate() / 7)
    const monthlyOrdinal = occurrenceNumber <= 4 ? occurrenceNumber : -1
    return {
      recurrence_type: commentRepeat === 'MONTHLY' ? 'MONTHLY' : 'WEEKLY',
      interval: commentRepeat.startsWith('WEEKLY_') ? Number(commentRepeat.split('_')[1]) : 1,
      monthly_ordinal: commentRepeat === 'MONTHLY' ? monthlyOrdinal : null,
      end_type: commentEndType,
      end_date: commentEndType === 'ON_DATE' ? commentEndDate : null,
      occurrence_count: commentEndType === 'AFTER_COUNT' ? commentOccurrenceCount : null,
    }
  }

  const saveDateComment = async () => {
    if (!commentDate) return
    try {
      setIsSavingComment(true)
      setLoadError(null)
      const existingComment = commentsByDate.get(commentDate)
      const isRecurring = existingComment?.source === 'RECURRING' && existingComment.series_id != null
      const url = isRecurring
        ? `${API_BASE}/published-schedule-comment-series/${existingComment.series_id}/occurrences/${commentDate}/`
        : `${API_BASE}/published-schedule-comments/`
      const response = await fetch(url, {
        method: isRecurring ? 'PATCH' : 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          date: commentDate,
          domain: selectedDomainIds[0],
          title: commentTitle,
          details: commentDetails,
          scope: commentEditScope,
          ...commentRecurrencePayload(),
        }),
      })
      const data = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(data.detail ?? 'Unable to save the calendar comment.')
      setCommentDate(null)
      setLocalRefreshToken((current) => current + 1)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Unable to save the calendar comment.')
    } finally {
      setIsSavingComment(false)
    }
  }

  const deleteDateComment = async () => {
    if (!commentDate) return
    try {
      setIsSavingComment(true)
      setLoadError(null)
      const existingComment = commentsByDate.get(commentDate)
      const isRecurring = existingComment?.source === 'RECURRING' && existingComment.series_id != null
      const url = isRecurring
        ? `${API_BASE}/published-schedule-comment-series/${existingComment.series_id}/occurrences/${commentDate}/`
        : `${API_BASE}/published-schedule-comments/${commentDate}/?domain=${selectedDomainIds[0]}`
      const response = await fetch(url, {
        method: 'DELETE',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: isRecurring ? JSON.stringify({ scope: commentEditScope }) : undefined,
      })
      const data = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(data.detail ?? 'Unable to delete the calendar comment.')
      setCommentDate(null)
      setLocalRefreshToken((current) => current + 1)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Unable to delete the calendar comment.')
    } finally {
      setIsSavingComment(false)
    }
  }

  const editingDateComment = commentDate ? commentsByDate.get(commentDate) : undefined
  const editingRecurringComment = editingDateComment?.source === 'RECURRING'
  const commentDateValue = commentDate ? parseDateTime(commentDate, '12:00') : null
  const commentWeekday = commentDateValue?.toLocaleDateString('en-US', { weekday: 'long' }) ?? ''
  const commentOrdinalNumber = commentDateValue ? Math.ceil(commentDateValue.getDate() / 7) : 1
  const commentOrdinal = commentOrdinalNumber === 1
    ? 'first'
    : commentOrdinalNumber === 2
      ? 'second'
      : commentOrdinalNumber === 3
        ? 'third'
        : commentOrdinalNumber === 4
          ? 'fourth'
          : 'last'
  const showRecurrenceSettings = !editingRecurringComment || commentEditScope === 'ALL'

  const mutate = async (url: string, body: Record<string, unknown>, method = 'POST') => {
    try {
      setIsMutating(true)
      setLoadError(null)
      const send = async (payload: Record<string, unknown>) => {
        const response = await fetch(`${API_BASE}/${url}`, {
          method, credentials: 'include', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
        })
        const data = await response.json().catch(() => ({}))
        return { response, data }
      }
      let { response, data } = await send(body)
      if (
        response.status === 409
        && data.requires_confirmation
        && !data.requires_physician_selection
        && window.confirm(data.detail ?? 'This action creates a schedule conflict. Proceed anyway?')
      ) {
        ({ response, data } = await send({ ...body, force: true }))
      }
      if (!response.ok) throw new Error(data.detail ?? 'Unable to complete that action.')
      const [scheduleResponse, tradesResponse] = await Promise.all([
        fetch(`${API_BASE}/published-schedule/`, { credentials: 'include', cache: 'no-store' }),
        fetch(personalTradeUrl(API_BASE, window.location.search), { credentials: 'include', cache: 'no-store' }),
      ])
      if (!scheduleResponse.ok) throw new Error('The action completed, but the updated schedule could not be loaded.')
      setAllShifts(await scheduleResponse.json())
      if (tradesResponse.ok) setTrades(await tradesResponse.json())
      setSelectedShift(null)
      setLocalRefreshToken((current) => current + 1)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Unable to complete that action.')
    } finally {
      setIsMutating(false)
    }
  }

  const currentMonthDateValue = () => {
    const candidate = new Date()
    const date = candidate.getFullYear() === viewDate.getFullYear() && candidate.getMonth() === viewDate.getMonth()
      ? candidate
      : viewDate
    return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
  }

  const applyAddShiftTemplate = (template: AddShiftTemplate | undefined, dateValue = addShiftDate) => {
    if (!template) return
    setAddShiftTemplateId(template.id)
    setAddShiftFacilityId(template.facility)
    setAddShiftStart(template.start_time.slice(0, 5))
    setAddShiftEnd(template.end_time.slice(0, 5))
    setAddShiftStaffing(String(template.default_staffing_count))
    setAddShiftNight(template.night_shift)
    if (dateValue) {
      const weekday = new Date(`${dateValue}T12:00:00`).toLocaleDateString('en-US', { weekday: 'long' })
      setAddShiftWeekend(template.weekend_days.includes(weekday))
    }
  }

  const loadAddShiftContext = async (domainId: number, source = addShiftSource, dateValue = addShiftDate) => {
    try {
      setIsLoadingAddShift(true)
      setLoadError(null)
      const response = await fetch(`${API_BASE}/published-schedule/add-shift/?domain_id=${domainId}`, {
        credentials: 'include', cache: 'no-store',
      })
      const data = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(data.detail ?? 'Unable to load Add Shift options.')
      setAddShiftContext(data)
      const templates = source === 'ARCHIVED_TEMPLATE' ? data.archived_templates : data.active_templates
      setAddShiftTemplateId('')
      if (source !== 'CUSTOM') applyAddShiftTemplate(templates[0], dateValue)
      else if (data.facilities[0]) setAddShiftFacilityId(data.facilities[0].id)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Unable to load Add Shift options.')
      setShowAddShift(false)
    } finally {
      setIsLoadingAddShift(false)
    }
  }

  const openAddShift = () => {
    const preferredDomain = addShiftDomains.find((domain) => selectedDomainSet.has(domain.id)) ?? addShiftDomains[0]
    if (!preferredDomain) return
    const dateValue = currentMonthDateValue()
    setAddShiftDate(dateValue)
    setAddShiftDomainId(preferredDomain.id)
    setAddShiftSource('ACTIVE_TEMPLATE')
    setAddShiftPhysicianId('')
    setShowAddShift(true)
    void loadAddShiftContext(preferredDomain.id, 'ACTIVE_TEMPLATE', dateValue)
  }

  const saveAddShift = async (force = false) => {
    if (!addShiftDomainId || !addShiftDate) return
    try {
      setIsMutating(true)
      setLoadError(null)
      const response = await fetch(`${API_BASE}/published-schedule/add-shift/`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          domain_id: addShiftDomainId,
          date: addShiftDate,
          source_type: addShiftSource,
          shift_template_id: addShiftSource === 'CUSTOM' ? null : addShiftTemplateId,
          facility_id: addShiftSource === 'CUSTOM' ? addShiftFacilityId : null,
          start_time: addShiftStart,
          end_time: addShiftEnd,
          required_staffing: Number(addShiftStaffing),
          night_shift: addShiftNight,
          weekend_shift: addShiftWeekend,
          physician_id: addShiftPhysicianId || null,
          force,
        }),
      })
      const data = await response.json().catch(() => ({}))
      if (response.status === 409 && data.requires_confirmation && !force) {
        if (window.confirm(data.detail ?? 'This creates a schedule conflict. Proceed anyway?')) {
          await saveAddShift(true)
        }
        return
      }
      if (!response.ok) throw new Error(data.detail ?? 'Unable to add the shift.')
      setShowAddShift(false)
      setLocalRefreshToken((current) => current + 1)
    } catch (error) {
      setLoadError(error instanceof Error ? error.message : 'Unable to add the shift.')
    } finally {
      setIsMutating(false)
    }
  }

  const openTradeRequests = () => {
    setShowTrades(true)
    if (!hasUnseenIncoming) return
    setTrades((current) => current.map((trade) => ({ ...trade, is_unseen: false })))
    void fetch(`${API_BASE}/shift-trades/mark-seen/`, {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    }).then(async (response) => {
      if (!response.ok) {
        const data = await response.json().catch(() => ({}))
        throw new Error(data.detail ?? 'Unable to mark trade requests as viewed.')
      }
    }).catch((error) => {
      setLoadError(error instanceof Error ? error.message : 'Unable to mark trade requests as viewed.')
      setLocalRefreshToken((current) => current + 1)
    })
  }

  const deleteSelectedShift = () => {
    if (!selectedShift || !window.confirm(
      'Delete this dated shift from the live schedule? Its Shift Template will not be changed. Any assignments, postings, and pending trades for this occurrence will be removed from the live schedule.',
    )) return
    void mutate(`shift-instances/${selectedShift.instanceId}/delete/`, {}, 'DELETE')
  }

  const allRegionDomainsSelected = domainsForRegion.length > 0
    && domainsForRegion.every((domain) => selectedDomainSet.has(domain.id))
  const selectedDomainSummary = allRegionDomainsSelected
    ? 'All domains'
    : `${selectedDomainIds.length} domain${selectedDomainIds.length === 1 ? '' : 's'}`
  const scheduleViewLabel = showAvailableShifts
    ? 'Mine & Available Shifts'
    : isMySchedule
      ? 'My Schedule'
      : isGroupSchedule
        ? 'Group Schedule'
        : `${selectedPhysicianIds.length} Selected User Schedule${selectedPhysicianIds.length === 1 ? '' : 's'}`

  return (
    <div className="calendar-card">
      <div className="calendar-sticky-controls">
      <div className="schedule-scope-toolbar">
        <div className="schedule-scope-field">
          <span>Region</span>
          {regions.length > 1 ? (
            <select
              value={selectedRegionId ?? ''}
              onChange={(event) => {
                const nextRegionId = Number(event.target.value)
                setSelectedRegionId(nextRegionId)
                setSelectedDomainIds(domains.filter((domain) => domain.region === nextRegionId).map((domain) => domain.id))
              }}
            >
              {regions.map((region) => <option key={region.id} value={region.id}>{region.name}</option>)}
            </select>
          ) : (
            <strong>{regions[0]?.name ?? 'No accessible Region'}</strong>
          )}
        </div>
        <div className="schedule-scope-field">
          <span>Domain</span>
          {domainsForRegion.length > 1 ? (
            <details ref={domainFilterRef} className="physician-filter-menu schedule-domain-filter-menu">
              <summary>{selectedDomainSummary}</summary>
              <div className="physician-filter-popover schedule-domain-filter-popover">
                <div className="physician-filter-heading">
                  <strong>Show Domains</strong>
                  <button
                    type="button"
                    onClick={() => setSelectedDomainIds(domainsForRegion.map((domain) => domain.id))}
                    disabled={allRegionDomainsSelected}
                  >
                    Show all
                  </button>
                </div>
                <div className="physician-filter-list">
                  {domainsForRegion.map((domain) => (
                    <label key={domain.id}>
                      <input
                        type="checkbox"
                        checked={selectedDomainSet.has(domain.id)}
                        onChange={() => toggleDomain(domain.id)}
                      />
                      <span>{domain.name}</span>
                    </label>
                  ))}
                </div>
              </div>
            </details>
          ) : (
            <strong>{domainsForRegion[0]?.name ?? 'No accessible Domain'}</strong>
          )}
        </div>
        {openRequestBlocks.length > 0 && (
          <div className="open-request-reminders" aria-label="Open request periods">
            {openRequestBlocks.map((block) => (
              <button
                key={block.id}
                type="button"
                className="open-request-reminder-button"
                onClick={() => navigate(`/schedule-blocks/${block.id}/requests`)}
                title={`Enter requests for ${block.name}`}
              >
                <span>Requests open</span>
                <strong>{block.name}</strong>
              </button>
            ))}
          </div>
        )}
      </div>
      <div className="calendar-header">
        <div className="calendar-heading-row">
          <div className="calendar-month-navigation">
            <button
              type="button"
              className="return-current-month"
              onClick={goCurrentMonth}
              disabled={isViewingCurrentMonth}
              title="Return to the current month"
              aria-label="Return calendar to the current month"
            >
              <span aria-hidden="true">▦</span>
              <span>This Month</span>
            </button>
            <button onClick={goPrev} aria-label="Previous month">◀</button>
            <div className="month-label">
              <select
                aria-label="Calendar month"
                value={month}
                onChange={(event) => setViewDate(new Date(year, Number(event.target.value), 1))}
              >
                {Array.from({ length: 12 }, (_, monthIndex) => (
                  <option key={monthIndex} value={monthIndex}>
                    {new Date(2000, monthIndex, 1).toLocaleString(undefined, { month: 'long' })}
                  </option>
                ))}
              </select>
              <select
                aria-label="Calendar year"
                value={year}
                onChange={(event) => setViewDate(new Date(Number(event.target.value), month, 1))}
              >
                {yearOptions.map((optionYear) => (
                  <option key={optionYear} value={optionYear}>{optionYear}</option>
                ))}
              </select>
            </div>
            <button onClick={goNext} aria-label="Next month">▶</button>
          </div>
        </div>
        <div className="schedule-toolbar">
          {addShiftDomains.length > 0 && (
            <button type="button" className="schedule-add-shift-button" onClick={openAddShift}>
              Add Shift
            </button>
          )}
          <button
            type="button"
            className={`trade-center-button${hasUnseenIncoming ? ' trade-center-button-unseen' : ''}`}
            onClick={openTradeRequests}
          >
            Trade requests{pendingTradeCount ? ` (${pendingTradeCount})` : ''}
          </button>
          <button
            type="button"
            className={`schedule-view-button ${isMySchedule ? 'selected' : ''}`}
            disabled={myPhysicianId == null}
            onClick={toggleMySchedule}
          >
            My Schedule
          </button>
          <button
            type="button"
            className={`schedule-view-button ${showAvailableShifts ? 'selected' : ''}`}
            disabled={myPhysicianId == null}
            onClick={toggleAvailableShifts}
          >
            Mine &amp; Available Shifts
          </button>
          <button
            type="button"
            className={`schedule-view-button ${isGroupSchedule ? 'selected' : ''}`}
            onClick={returnToGroupSchedule}
          >
            Group Schedule
          </button>
          <details ref={physicianFilterRef} className="physician-filter-menu">
            <summary>
              {showAvailableShifts
                ? 'Mine & Available Shifts'
                : isGroupSchedule
                ? 'All Users'
                : `${selectedPhysicianIds.length} physician${selectedPhysicianIds.length === 1 ? '' : 's'}`}
            </summary>
            <div className="physician-filter-popover">
              <div className="physician-filter-heading">
                <strong>Show schedules</strong>
                <button type="button" onClick={returnToGroupSchedule} disabled={isGroupSchedule}>Clear</button>
              </div>
              <div className="physician-filter-list">
                {sortedPhysicians.map((physician) => {
                  const name = physician.display_name || `${physician.first_name} ${physician.last_name}`.trim()
                  return (
                    <label key={physician.id} className={!physician.active ? 'inactive' : ''}>
                      <input
                        type="checkbox"
                        checked={selectedPhysicianSet.has(physician.id)}
                        onChange={() => togglePhysician(physician.id)}
                      />
                      <span>{name}</span>
                      {!physician.active && <small>Inactive</small>}
                    </label>
                  )
                })}
              </div>
            </div>
          </details>
        </div>
      </div>

      {loadError && <div className="schedule-filter-error">{loadError}</div>}
      <div className="schedule-filter-status schedule-view-banner">
        <strong>{scheduleViewLabel}</strong>
      </div>

      <div className="calendar-weekday-banner" aria-hidden="true">
        {['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'].map((weekday) => (
          <span key={weekday}>{weekday}</span>
        ))}
      </div>
      </div>
      <div className="grid">
        {days.map((day) => (
          <div key={day.key} className={dayCellClassName(day)}>
            {canManage ? (
              <button type="button" className="day-number day-number-button" onClick={() => openCommentEditor(day.key)}>
                {day.isCurrentMonth
                  ? day.date.getDate()
                  : day.date.toLocaleDateString('en-US', { month: 'short', day: 'numeric' })}
              </button>
            ) : (
              <div className="day-number">
                {day.isCurrentMonth
                  ? day.date.getDate()
                  : day.date.toLocaleDateString('en-US', { month: 'short', day: 'numeric' })}
              </div>
            )}
            {shifts[day.key] && (
              <div className="shifts-container">
                {selectedDomainsInDisplayOrder.map((domain) => {
                  const domainShifts = shifts[day.key].filter((shift) => shift.domainId === domain.id)
                  if (!domainShifts.length) return null
                  const ribbonColor = domainColorById.get(domain.id) ?? DOMAIN_RIBBON_COLORS[0]
                  return (
                    <section
                      key={domain.id}
                      className="calendar-domain-group"
                      style={{ '--domain-ribbon': ribbonColor } as React.CSSProperties}
                    >
                      {showDomainGroups && <div className="calendar-domain-heading">{domain.name}</div>}
                      {domainShifts.map((shift) => (
                      <div
                        key={`${shift.instanceId}-${shift.assignmentId ?? 'open'}`}
                        className={`shift-item shift-item-compact facility-bordered-shift clickable ${statusClassForShift(shift)}`}
                        style={{ '--facility-color': shift.facilityColor } as React.CSSProperties}
                        onClick={() => {
                          setSelectedShift(shift)
                          setTradeOnlyPosting(shift.postingMode === 'TRADE_ONLY')
                          setPostingComment(shift.postingComment)
                          setPickupConfirmation(null)
                          setActualStartTime(shift.startTime.slice(0, 5))
                          setActualEndTime(shift.endTime.slice(0, 5))
                        }}
                      >
                        <span className="calendar-shift-label">
                          <span className="calendar-shift-name">{shift.facility} {shift.shift}</span>
                          <span className="calendar-shift-user">{shift.physician_name}</span>
                        </span>
                      </div>
                      ))}
                    </section>
                  )
                })}
              </div>
            )}
            {commentsByDate.get(day.key) && (
              <div className="calendar-date-comment">
                <span>{commentsByDate.get(day.key)!.title}</span>
                <div className="calendar-date-comment-hover" role="tooltip">
                  <strong>{commentsByDate.get(day.key)!.title}</strong>
                  {commentsByDate.get(day.key)!.details && <p>{commentsByDate.get(day.key)!.details}</p>}
                </div>
              </div>
            )}
          </div>
        ))}
      </div>

      {!isLoading && !hasShifts && (
        <div style={{marginTop:16}}>
          <div className="empty-state">{
            showAvailableShifts
              ? 'No personal or available shifts for this month'
              : isGroupSchedule
                ? 'No shifts scheduled'
                : 'No scheduled shifts for the selected physicians'
          }</div>
        </div>
      )}

      {showAddShift && (
        <div className="shift-modal-overlay" onClick={() => setShowAddShift(false)}>
          <div className="shift-modal add-shift-modal" onClick={(event) => event.stopPropagation()}>
            <div className="shift-modal-header">
              <h2>Add Shift</h2>
              <p>Add one dated shift to the live published schedule. The original published snapshot remains unchanged.</p>
            </div>
            <div className="shift-modal-body">
              <div className="add-shift-primary-grid">
                <label>
                  Domain
                  <select
                    value={addShiftDomainId}
                    onChange={(event) => {
                      const domainId = Number(event.target.value)
                      setAddShiftDomainId(domainId)
                      void loadAddShiftContext(domainId)
                    }}
                  >
                    {addShiftDomains.map((domain) => <option key={domain.id} value={domain.id}>{domain.name}</option>)}
                  </select>
                </label>
                <label>
                  Date
                  <input
                    type="date"
                    value={addShiftDate}
                    onChange={(event) => {
                      const dateValue = event.target.value
                      setAddShiftDate(dateValue)
                      if (addShiftSource !== 'CUSTOM') {
                        const templates = addShiftSource === 'ARCHIVED_TEMPLATE'
                          ? addShiftContext?.archived_templates
                          : addShiftContext?.active_templates
                        applyAddShiftTemplate(templates?.find((template) => template.id === addShiftTemplateId), dateValue)
                      }
                    }}
                  />
                </label>
              </div>

              <div className="add-shift-source-options" role="group" aria-label="Shift source">
                {([
                  ['ACTIVE_TEMPLATE', 'Active shift'],
                  ['ARCHIVED_TEMPLATE', 'Archived shift'],
                  ['CUSTOM', 'Custom one-off'],
                ] as const).map(([value, label]) => (
                  <button
                    type="button"
                    key={value}
                    className={addShiftSource === value ? 'selected' : ''}
                    onClick={() => {
                      setAddShiftSource(value)
                      setAddShiftTemplateId('')
                      if (value === 'CUSTOM') {
                        if (addShiftContext?.facilities[0]) setAddShiftFacilityId(addShiftContext.facilities[0].id)
                      } else {
                        const templates = value === 'ARCHIVED_TEMPLATE'
                          ? addShiftContext?.archived_templates
                          : addShiftContext?.active_templates
                        applyAddShiftTemplate(templates?.[0])
                      }
                    }}
                  >
                    {label}
                  </button>
                ))}
              </div>

              {addShiftSource !== 'CUSTOM' && (
                <label>
                  Shift
                  <select
                    value={addShiftTemplateId}
                    onChange={(event) => {
                      const templateId = Number(event.target.value)
                      const templates = addShiftSource === 'ARCHIVED_TEMPLATE'
                        ? addShiftContext?.archived_templates
                        : addShiftContext?.active_templates
                      applyAddShiftTemplate(templates?.find((template) => template.id === templateId))
                    }}
                  >
                    <option value="">Choose shift</option>
                    {(addShiftSource === 'ARCHIVED_TEMPLATE'
                      ? addShiftContext?.archived_templates
                      : addShiftContext?.active_templates
                    )?.map((template) => <option key={template.id} value={template.id}>{template.name}</option>)}
                  </select>
                  {addShiftSource === 'ARCHIVED_TEMPLATE' && <small>The original Shift Template remains archived.</small>}
                </label>
              )}

              <div className="add-shift-detail-grid">
                <label>
                  Facility
                  {addShiftSource === 'CUSTOM' ? (
                    <select value={addShiftFacilityId} onChange={(event) => setAddShiftFacilityId(Number(event.target.value) || '')}>
                      <option value="">Choose facility</option>
                      {addShiftContext?.facilities.map((facility) => (
                        <option key={facility.id} value={facility.id}>{facility.name}</option>
                      ))}
                    </select>
                  ) : (
                    <strong className="add-shift-fixed-value">
                      {(addShiftSource === 'ARCHIVED_TEMPLATE'
                        ? addShiftContext?.archived_templates
                        : addShiftContext?.active_templates
                      )?.find((template) => template.id === addShiftTemplateId)?.facility_name ?? 'Choose shift'}
                    </strong>
                  )}
                </label>
                <label>Start<input type="time" value={addShiftStart} onChange={(event) => setAddShiftStart(event.target.value)} /></label>
                <label>End<input type="time" value={addShiftEnd} onChange={(event) => setAddShiftEnd(event.target.value)} /></label>
                <label>Staffing<input type="number" min="1" inputMode="numeric" value={addShiftStaffing} onChange={(event) => setAddShiftStaffing(event.target.value)} /></label>
              </div>

              <div className="add-shift-toggles">
                <label><input type="checkbox" checked={addShiftNight} onChange={(event) => setAddShiftNight(event.target.checked)} /> Night shift</label>
                <label><input type="checkbox" checked={addShiftWeekend} onChange={(event) => setAddShiftWeekend(event.target.checked)} /> Weekend shift</label>
              </div>
              <label>
                Scheduled user
                <select value={addShiftPhysicianId} onChange={(event) => setAddShiftPhysicianId(Number(event.target.value) || '')}>
                  <option value="">Leave open</option>
                  {addShiftContext?.physicians.map((physician) => <option key={physician.id} value={physician.id}>{physician.name}</option>)}
                </select>
              </label>
            </div>
            <div className="shift-modal-actions">
              <button type="button" className="secondary" onClick={() => setShowAddShift(false)}>Cancel</button>
              <button
                type="button"
                disabled={isLoadingAddShift || isMutating || !addShiftDate || !addShiftFacilityId || !addShiftStart || !addShiftEnd || Number(addShiftStaffing) < 1 || (addShiftSource !== 'CUSTOM' && !addShiftTemplateId)}
                onClick={() => void saveAddShift()}
              >
                {isMutating ? 'Adding…' : 'Add Shift'}
              </button>
            </div>
          </div>
        </div>
      )}

      {commentDate && (
        <div className="shift-modal-overlay" onClick={() => setCommentDate(null)}>
          <div className="shift-modal calendar-comment-modal" onClick={(event) => event.stopPropagation()}>
            <div className="shift-modal-header">
              <h2>{commentsByDate.has(commentDate) ? 'Edit date comment' : 'Add date comment'}</h2>
              <small>{parseDateTime(commentDate, '12:00').toLocaleDateString('en-US', { month: 'long', day: 'numeric', year: 'numeric' })}</small>
            </div>
            <div className="shift-modal-body">
              <label>Title<input maxLength={100} value={commentTitle} onChange={(event) => setCommentTitle(event.target.value)} autoFocus /></label>
              <label>Details<textarea value={commentDetails} onChange={(event) => setCommentDetails(event.target.value)} /></label>
              {editingRecurringComment && (
                <label>
                  Apply changes to
                  <select value={commentEditScope} onChange={(event) => setCommentEditScope(event.target.value as 'THIS' | 'FUTURE' | 'ALL')}>
                    <option value="THIS">This date only</option>
                    <option value="FUTURE">This and future dates</option>
                    <option value="ALL">Entire series</option>
                  </select>
                </label>
              )}
              {showRecurrenceSettings && (
                <label>
                  Repeat
                  <select value={commentRepeat} onChange={(event) => setCommentRepeat(event.target.value)}>
                    {!editingRecurringComment && <option value="NONE">Does not repeat</option>}
                    <option value="WEEKLY_1">Every week on {commentWeekday}</option>
                    <option value="WEEKLY_2">Every 2 weeks on {commentWeekday}</option>
                    <option value="WEEKLY_3">Every 3 weeks on {commentWeekday}</option>
                    <option value="WEEKLY_4">Every 4 weeks on {commentWeekday}</option>
                    <option value="MONTHLY">Monthly on the {commentOrdinal} {commentWeekday}</option>
                  </select>
                </label>
              )}
              {showRecurrenceSettings && commentRepeat !== 'NONE' && (
                <div className="calendar-comment-end-row">
                  <label>
                    Ends
                    <select value={commentEndType} onChange={(event) => setCommentEndType(event.target.value as 'NEVER' | 'ON_DATE' | 'AFTER_COUNT')}>
                      <option value="NEVER">Does not end</option>
                      <option value="ON_DATE">On date</option>
                      <option value="AFTER_COUNT">After occurrences</option>
                    </select>
                  </label>
                  {commentEndType === 'ON_DATE' && <label>End date<input type="date" min={commentDate ?? undefined} value={commentEndDate} onChange={(event) => setCommentEndDate(event.target.value)} /></label>}
                  {commentEndType === 'AFTER_COUNT' && <label>Occurrences<input type="number" min={1} step={1} value={commentOccurrenceCount} onChange={(event) => setCommentOccurrenceCount(Number(event.target.value))} /></label>}
                </div>
              )}
            </div>
            <div className="shift-modal-actions calendar-comment-actions">
              {commentsByDate.has(commentDate) && <button type="button" className="danger" disabled={isSavingComment} onClick={deleteDateComment}>Delete</button>}
              <button type="button" className="secondary" disabled={isSavingComment} onClick={() => setCommentDate(null)}>Cancel</button>
              <button type="button" disabled={isSavingComment || !commentTitle.trim()} onClick={saveDateComment}>{isSavingComment ? 'Saving…' : 'Save'}</button>
            </div>
          </div>
        </div>
      )}

      {selectedShift && (
        <div className="shift-modal-overlay" onClick={() => setSelectedShift(null)}>
          <div className="shift-modal schedule-shift-modal" onClick={(e) => e.stopPropagation()}>
            <div className="shift-modal-header">
              <h2>Shift details</h2>
            </div>
            <div className="shift-modal-body">
              <div className="detail-row"><span>Facility</span><span>{selectedShift.facility}</span></div>
              <div className="detail-row"><span>User</span><span>{selectedShift.physician_name}</span></div>
              <div className="detail-row"><span>Role</span><span>{selectedShift.role}</span></div>
              <div className="detail-row"><span>Date</span><span>{selectedShift.date}</span></div>
              <div className="detail-row"><span>Time</span><span>{selectedShift.shift}</span></div>
              {selectedShiftHasStarted && <div className="detail-row"><span>Trade status</span><span>Shift has started</span></div>}
              {selectedShift.postingMode && <div className="detail-row"><span>Posted</span><span>{selectedShift.postingMode === 'PICKUP' ? 'Available for pickup' : 'Trade only'}</span></div>}
              {selectedShift.postingComment && <div className="detail-row"><span>Posting comment</span><span>{selectedShift.postingComment}</span></div>}
              {selectedShift.assignmentId != null && (canPostSelectedShift || canSplitSelectedShift || canProposeSelectedTrade) && (
                <div className="schedule-shift-actions">
                  {!selectedShiftHasStarted && canPostSelectedShift && <div className="shift-post-controls">
                    <strong>Post this shift</strong>
                    <label><input type="radio" checked={tradeOnlyPosting} onClick={() => setTradeOnlyPosting((current) => !current)} readOnly /> Trade only</label>
                    <button disabled={isMutating} onClick={() => mutate(`schedule-assignments/${selectedShift.assignmentId}/posting/`, { mode: tradeOnlyPosting ? 'TRADE_ONLY' : 'PICKUP', comment: postingComment })}>Post</button>
                    {selectedShift.postingMode && <button disabled={isMutating} onClick={() => mutate(`schedule-assignments/${selectedShift.assignmentId}/posting/`, { mode: 'CLOSE' })}>Remove posting</button>}
                    <label className="shift-post-comment">Comment (optional)<textarea maxLength={1000} value={postingComment} onChange={(event) => setPostingComment(event.target.value)} placeholder="Add a note for other clinicians" /></label>
                  </div>}
                  {canSplitSelectedShift && <><strong>Split shift</strong>
                  <div><input type="time" value={splitTime} onChange={(event) => setSplitTime(event.target.value)} /><button disabled={isMutating} onClick={() => mutate(`schedule-assignments/${selectedShift.assignmentId}/split/`, { split_time: splitTime })}>Split</button></div></>}
                  {selectedShift.isSplit && hasSelectedShiftPermission('split_any_published_shift') && (
                    <label>
                      Recombined shift user if portions differ
                      <select value={unsplitPhysicianId} onChange={(event) => setUnsplitPhysicianId(Number(event.target.value) || '')}>
                        <option value="">Use the current user when all portions match</option>
                        {assignablePhysicians.map((physician) => <option key={physician.id} value={physician.id}>{physician.display_name}</option>)}
                      </select>
                    </label>
                  )}
                  {selectedShift.isSplit && canSplitSelectedShift && <button disabled={isMutating} onClick={() => mutate(`schedule-assignments/${selectedShift.assignmentId}/unsplit/`, { physician_id: unsplitPhysicianId || null })}>Unsplit shift</button>}
                  {canProposeSelectedTrade && !selectedShiftHasStarted && (
                    <div className="propose-trade-controls">
                      <strong>Propose a trade</strong>
                      <label>
                        Trade with
                        <select value={tradePartnerId} onChange={(event) => { setTradePartnerId(Number(event.target.value) || ''); setTradeTargetId('') }}>
                          <option value="">Choose user</option>
                          {tradePartners.map(([physicianId, physicianName]) => <option key={physicianId} value={physicianId}>{physicianName}</option>)}
                        </select>
                      </label>
                      <label>
                        Shift requested
                        <select value={tradeTargetId} disabled={tradePartnerId === ''} onChange={(event) => setTradeTargetId(Number(event.target.value) || '')}>
                          <option value="">Choose shift</option>
                          {selectedPartnerShifts.map((option) => (
                            <option key={option.id} value={option.id}>
                              {option.date} · {option.facility} · {formatClockValue(option.start_time)}-{formatClockValue(option.end_time)}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label>
                        Comments (optional)
                        <textarea value={tradeNote} onChange={(event) => setTradeNote(event.target.value)} />
                      </label>
                      <button disabled={isMutating || !tradeTargetId} onClick={() => mutate('shift-trades/', { offered_assignment_id: selectedShift.assignmentId, target_assignment_id: tradeTargetId, note: tradeNote })}>Send trade proposal</button>
                      {!tradeOptions.length && <small>No conflict-free trade options are currently available.</small>}
                    </div>
                  )}
                </div>
              )}
              {selectedShift.assignmentId != null && !selectedShiftHasStarted && selectedShift.physicianId !== myPhysicianId && selectedShift.postingMode && myPhysicianId != null && (
                <div className="schedule-shift-actions">
                  <strong>{selectedShift.postingMode === 'PICKUP' ? 'Available shift' : 'Offer a trade'}</strong>
                  {selectedShift.postingMode === 'TRADE_ONLY' && (
                    <select value={offeredAssignmentId} onChange={(event) => setOfferedAssignmentId(Number(event.target.value) || '')}>
                      <option value="">Choose one of your shifts</option>
                      {myAssignments.map((shift) => <option key={shift.id} value={shift.id}>{shift.date} · {shift.facility_short_name} · {shift.start_time}-{shift.end_time}</option>)}
                    </select>
                  )}
                  {selectedShift.postingMode === 'PICKUP' ? (
                    pickupConfirmation === 'POSTED' ? (
                      <div className="pickup-confirmation">
                        <strong>You will be responsible for this shift.</strong>
                        <span>Confirm to send the pickup request.</span>
                        <div><button className="secondary" disabled={isMutating} onClick={() => setPickupConfirmation(null)}>Cancel</button><button disabled={isMutating} onClick={() => mutate('shift-trades/', { target_assignment_id: selectedShift.assignmentId, offered_assignment_id: null })}>Confirm pickup</button></div>
                      </div>
                    ) : <button disabled={isMutating} onClick={() => setPickupConfirmation('POSTED')}>Pickup Shift</button>
                  ) : (
                    <button disabled={isMutating || !offeredAssignmentId} onClick={() => mutate('shift-trades/', { target_assignment_id: selectedShift.assignmentId, offered_assignment_id: offeredAssignmentId })}>Send trade request</button>
                  )}
                </div>
              )}
              {selectedShift.assignmentId != null && (canManagePublishedAssignment || canModifyAnyShiftTimes) && (
                <div className="schedule-shift-actions">
                  {canModifyAnyShiftTimes && <><strong>Actual shift times</strong>
                  <div className="actual-shift-time-controls">
                    <label>Start<input type="time" value={actualStartTime} onChange={(event) => setActualStartTime(event.target.value)} /></label>
                    <label>End<input type="time" value={actualEndTime} onChange={(event) => setActualEndTime(event.target.value)} /></label>
                    <button disabled={isMutating || !actualStartTime || !actualEndTime} onClick={() => mutate(`shift-instances/${selectedShift.instanceId}/times/`, { start_time: actualStartTime, end_time: actualEndTime }, 'PATCH')}>Update times</button>
                  </div></>}
                  {canManagePublishedAssignment && <><strong>Change scheduled user</strong>
                  <select value={reassignPhysicianId} onChange={(event) => setReassignPhysicianId(Number(event.target.value) || '')}>
                    <option value="">Choose user</option>
                    {assignablePhysicians.map((physician) => <option key={physician.id} value={physician.id}>{physician.display_name}</option>)}
                  </select>
                  <button disabled={isMutating || !reassignPhysicianId} onClick={() => mutate(`schedule-assignments/${selectedShift.assignmentId}/reassign/`, { physician_id: reassignPhysicianId })}>Change user</button>
                  <strong>Swap scheduled users</strong>
                  <select value={adminSwapAssignmentId} onChange={(event) => setAdminSwapAssignmentId(Number(event.target.value) || '')}>
                    <option value="">Choose another user&apos;s shift</option>
                    {adminSwapOptions.map((option) => (
                      <option key={option.id} value={option.id}>
                        {option.physician_name} · {option.date} · {option.facility} · {formatClockValue(option.start_time)}-{formatClockValue(option.end_time)}
                      </option>
                    ))}
                  </select>
                  <button disabled={isMutating || !adminSwapAssignmentId} onClick={() => mutate(`schedule-assignments/${selectedShift.assignmentId}/swap/`, { target_assignment_id: adminSwapAssignmentId })}>Swap users</button>
                  <strong>Open shift</strong>
                  <button disabled={isMutating} onClick={() => mutate(`schedule-assignments/${selectedShift.assignmentId}/open/`, {})}>Open shift</button></>}
                </div>
              )}
              {selectedShift.assignmentId == null && selectedShift.status.toLowerCase() === 'open' && canManagePublishedAssignment && (
                <div className="schedule-shift-actions">
                  <strong>Fill open shift</strong>
                  <select value={openShiftPhysicianId} onChange={(event) => setOpenShiftPhysicianId(Number(event.target.value) || '')}>
                    <option value="">Choose user</option>
                    {assignablePhysicians.map((physician) => <option key={physician.id} value={physician.id}>{physician.display_name}</option>)}
                  </select>
                  <button disabled={isMutating || !openShiftPhysicianId} onClick={() => mutate(`shift-instances/${selectedShift.instanceId}/assign/`, { physician_id: openShiftPhysicianId })}>Assign user</button>
                </div>
              )}
              {selectedShift.assignmentId == null && selectedShift.status.toLowerCase() === 'open' && !selectedShiftHasStarted && selectedShift.canPickUp && myPhysicianId != null && (
                <div className="schedule-shift-actions">
                  <strong>Open shift</strong>
                  {pickupConfirmation === 'OPEN' ? (
                    <div className="pickup-confirmation">
                      <strong>You will be responsible for this shift.</strong>
                      <span>Confirm only if you can work the complete scheduled time.</span>
                      <div><button className="secondary" disabled={isMutating} onClick={() => setPickupConfirmation(null)}>Cancel</button><button disabled={isMutating} onClick={() => mutate(`shift-instances/${selectedShift.instanceId}/pickup/`, {})}>Confirm pickup</button></div>
                    </div>
                  ) : <button disabled={isMutating} onClick={() => setPickupConfirmation('OPEN')}>Pickup Shift</button>}
                </div>
              )}
              {canManagePublishedAssignment && (
                <div className="schedule-shift-actions schedule-delete-shift-action">
                  <strong>Delete dated shift</strong>
                  <small>Removes only this occurrence from the live schedule. The Shift Template is unchanged.</small>
                  <button type="button" className="danger" disabled={isMutating} onClick={deleteSelectedShift}>Delete this shift</button>
                </div>
              )}
              {selectedShift.assignmentId != null && pendingTrades.filter((trade) => (
                trade.can_cancel && (
                  trade.offered_assignment.id === selectedShift.assignmentId
                  || trade.requested_assignment?.id === selectedShift.assignmentId
                )
              )).map((trade) => (
                <div className="schedule-shift-actions" key={trade.id}>
                  <strong>Pending trade offer</strong>
                  <button disabled={isMutating} onClick={() => mutate(`shift-trades/${trade.id}/cancel/`, {})}>Cancel trade offer</button>
                </div>
              ))}
            </div>
            <div className="shift-modal-actions">
              <button className="secondary" onClick={() => setSelectedShift(null)}>Close</button>
            </div>
          </div>
        </div>
      )}

      {showTrades && (
        <div className="shift-modal-overlay" onClick={() => setShowTrades(false)}>
          <div className="shift-modal shift-trade-modal" onClick={(event) => event.stopPropagation()}>
            <div className="shift-modal-header"><h2>Shift trade requests</h2></div>
            {tradePolicy.can_manage && <label className="trade-policy"><input type="checkbox" checked={tradePolicy.require_scheduler_approval} onChange={(event) => mutate('shift-trade-policy/', { require_scheduler_approval: event.target.checked }, 'PATCH')} /> Require scheduler approval</label>}
            <div className="trade-request-list">
              {trades.map((trade) => (
                <div className="trade-request-card" key={trade.id}>
                  <strong>{trade.trade_type === 'PICKUP' ? 'Pickup' : 'Trade'} · {trade.status_display}</strong>
                  <span>{trade.offered_assignment?.date ?? trade.open_shift?.date} · {trade.offered_assignment?.facility ?? trade.open_shift?.facility} · {trade.offered_assignment?.physician_name ?? 'Open shift'}</span>
                  {trade.requested_assignment && <span>For {trade.requested_assignment.date} · {trade.requested_assignment.facility} · {trade.requested_assignment.physician_name}</span>}
                  {trade.note && <span className="trade-request-note">{trade.note}</span>}
                  <div>{trade.can_accept && <><button onClick={() => mutate(`shift-trades/${trade.id}/accept/`, {})}>Accept</button><button onClick={() => mutate(`shift-trades/${trade.id}/decline/`, {})}>Decline</button></>}{trade.can_review && <><button onClick={() => mutate(`shift-trades/${trade.id}/approve/`, {})}>Approve</button><button onClick={() => mutate(`shift-trades/${trade.id}/reject/`, {})}>Reject</button></>}{trade.can_cancel && <button onClick={() => mutate(`shift-trades/${trade.id}/cancel/`, {})}>Cancel</button>}</div>
                </div>
              ))}
              {!trades.length && <div className="empty-state">No trade requests</div>}
            </div>
            <div className="shift-modal-actions"><button onClick={() => setShowTrades(false)}>Close</button></div>
          </div>
        </div>
      )}
    </div>
  )
}
