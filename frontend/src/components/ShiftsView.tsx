import React, { useEffect, useMemo, useState } from 'react'
import { readSessionString, writeSessionSelection } from '../utils/sessionSelection'
import { API_BASE } from '../api'

type ShiftTemplate = {
  id: number
  domain: number
  domain_name: string
  region: number
  region_name: string
  facility: number
  facility_name: string
  facility_sort_order: number
  name: string
  start_time: string
  end_time: string
  availability_type: ShiftAvailabilityType
  active_days_of_week: DayOfWeek[]
  specific_dates: string[]
  availability_start_date: string | null
  availability_end_date: string | null
  weekend_days: WeekendDay[]
  date_specific_weekend: boolean
  night_shift: boolean
  default_staffing_count: number
  active: boolean
}

type FacilityOption = {
  id: number
  region: number
  region_name: string
  name: string
  active: boolean
}

type DomainOption = { id: number; name: string; region: number; region_name: string; organization: number; organization_name: string; active: boolean }

type DayOfWeek =
  | 'Sunday'
  | 'Monday'
  | 'Tuesday'
  | 'Wednesday'
  | 'Thursday'
  | 'Friday'
  | 'Saturday'

type WeekendDay = 'Friday' | 'Saturday' | 'Sunday' | 'Monday'
type ShiftAvailabilityType = 'RECURRING' | 'DATE_SPECIFIC'

type ShiftTemplateFormState = {
  domain: string
  facility: string
  start_time: string
  end_time: string
  availability_type: ShiftAvailabilityType
  active_days_of_week: DayOfWeek[]
  specific_dates: string[]
  pending_specific_date: string
  availability_start_date: string
  availability_end_date: string
  weekend_days: WeekendDay[]
  date_specific_weekend: boolean
  night_shift: boolean
  default_staffing_count: string
  active: boolean
}


const DAYS_OF_WEEK: DayOfWeek[] = [
  'Sunday',
  'Monday',
  'Tuesday',
  'Wednesday',
  'Thursday',
  'Friday',
  'Saturday',
]

const WEEKEND_DAY_OPTIONS: WeekendDay[] = ['Friday', 'Saturday', 'Sunday', 'Monday']

const defaultFormState: ShiftTemplateFormState = {
  domain: '',
  facility: '',
  start_time: '07:00',
  end_time: '19:00',
  availability_type: 'RECURRING',
  active_days_of_week: ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday'],
  specific_dates: [],
  pending_specific_date: '',
  availability_start_date: '',
  availability_end_date: '',
  weekend_days: ['Friday'],
  date_specific_weekend: false,
  night_shift: false,
  default_staffing_count: '1',
  active: true,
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

function formatTimeLabel(timeValue: string) {
  const [hoursRaw, minutesRaw] = timeValue.split(':')
  const hours = Number(hoursRaw)
  const minutes = Number(minutesRaw)
  if (Number.isNaN(hours) || Number.isNaN(minutes)) {
    return timeValue
  }

  const suffix = hours >= 12 ? 'PM' : 'AM'
  const displayHour = hours % 12 || 12
  return `${displayHour}:${String(minutes).padStart(2, '0')} ${suffix}`
}

export default function ShiftsView() {
  const [templates, setTemplates] = useState<ShiftTemplate[]>([])
  const [facilities, setFacilities] = useState<FacilityOption[]>([])
  const [domains, setDomains] = useState<DomainOption[]>([])
  const [regionFilter, setRegionFilter] = useState(() => readSessionString('atlas.shift-builder.region'))
  const [domainFilter, setDomainFilter] = useState(() => readSessionString('atlas.shift-builder.domain'))
  const [facilityFilter, setFacilityFilter] = useState(() => readSessionString('atlas.shift-builder.facility'))

  const [isLoading, setIsLoading] = useState(true)
  const [isSaving, setIsSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const [isModalOpen, setIsModalOpen] = useState(false)
  const [editingTemplateId, setEditingTemplateId] = useState<number | null>(null)
  const [isCopyingTemplate, setIsCopyingTemplate] = useState(false)
  const [formState, setFormState] = useState<ShiftTemplateFormState>(defaultFormState)

  const fetchFacilities = async () => {
    const response = await fetch(`${API_BASE}/facilities/`, { credentials: 'include' })
    if (!response.ok) {
      const errorMessage = await getApiErrorMessage(response)
      throw new Error(errorMessage ?? 'Unable to load facilities')
    }

    const data = await response.json()
    setFacilities(data)
  }

  const fetchTemplates = async () => {
    const response = await fetch(`${API_BASE}/shift-templates/`, { credentials: 'include' })
    if (!response.ok) {
      const errorMessage = await getApiErrorMessage(response)
      throw new Error(errorMessage ?? 'Unable to load shift templates')
    }

    const data = await response.json()
    const normalizedTemplates = data.map((template: ShiftTemplate) => ({
      ...template,
      active_days_of_week: Array.isArray(template.active_days_of_week) ? template.active_days_of_week : [],
      specific_dates: Array.isArray(template.specific_dates) ? template.specific_dates : [],
      weekend_days: Array.isArray(template.weekend_days) ? template.weekend_days : [],
    }))
    setTemplates(normalizedTemplates)
  }

  const fetchDomains = async () => {
    const response = await fetch(`${API_BASE}/domains/?active=true&permission=manage_shift_templates`, { credentials: 'include' })
    if (!response.ok) throw new Error(await getApiErrorMessage(response) ?? 'Unable to load domains')
    setDomains(await response.json())
  }

  useEffect(() => {
    const loadData = async () => {
      try {
        setIsLoading(true)
        setError(null)
        await Promise.all([fetchFacilities(), fetchTemplates(), fetchDomains()])
      } catch (loadError) {
        console.error(loadError)
        setError(loadError instanceof Error ? loadError.message : 'Unable to load shift builder data.')
      } finally {
        setIsLoading(false)
      }
    }

    loadData()
  }, [])

  const regions = useMemo(() => Array.from(new Map(domains.map((domain) => [domain.region, { id: domain.region, name: domain.region_name }])).values()), [domains])
  useEffect(() => {
    if (regions.length) setRegionFilter((current) => regions.some((region) => String(region.id) === current) ? current : String(regions[0].id))
  }, [regions])
  const domainsForRegion = useMemo(() => domains.filter((domain) => !regionFilter || String(domain.region) === regionFilter), [domains, regionFilter])
  useEffect(() => {
    if (domains.length && domainFilter && !domainsForRegion.some((domain) => String(domain.id) === domainFilter)) setDomainFilter('')
  }, [domainFilter, domains.length, domainsForRegion])
  useEffect(() => writeSessionSelection('atlas.shift-builder.region', regionFilter), [regionFilter])
  useEffect(() => writeSessionSelection('atlas.shift-builder.domain', domainFilter), [domainFilter])
  useEffect(() => writeSessionSelection('atlas.shift-builder.facility', facilityFilter), [facilityFilter])
  const formDomain = domains.find((domain) => String(domain.id) === formState.domain)
  const activeFacilities = useMemo(
    () => facilities.filter((facility) => facility.active && (!formDomain || facility.region === formDomain.region)),
    [facilities, formDomain],
  )

  const contextTemplates = useMemo(
    () => templates.filter((template) => (
      (!regionFilter || String(template.region) === regionFilter)
      && (!domainFilter || String(template.domain) === domainFilter)
    )),
    [domainFilter, regionFilter, templates],
  )
  const facilityFilterOptions = useMemo(() => Array.from(
    new Map(
      [...contextTemplates]
        .sort((a, b) => (
          a.facility_sort_order - b.facility_sort_order
          || a.facility_name.localeCompare(b.facility_name)
        ))
        .map((template) => [template.facility, {
          id: template.facility,
          name: template.facility_name,
        }]),
    ).values(),
  ), [contextTemplates])
  useEffect(() => {
    if (facilityFilter && !facilityFilterOptions.some((facility) => String(facility.id) === facilityFilter)) {
      setFacilityFilter('')
    }
  }, [facilityFilter, facilityFilterOptions])
  const sortedTemplates = useMemo(
    () => contextTemplates.filter((template) => (
      !facilityFilter || String(template.facility) === facilityFilter
    )).sort((a, b) => {
      if (a.active !== b.active) {
        return a.active ? -1 : 1
      }
      return a.facility_sort_order - b.facility_sort_order
        || a.facility_name.localeCompare(b.facility_name)
        || a.start_time.localeCompare(b.start_time)
        || a.end_time.localeCompare(b.end_time)
        || a.id - b.id
    }),
    [contextTemplates, facilityFilter],
  )

  const openCreateModal = () => {
    setEditingTemplateId(null)
    setIsCopyingTemplate(false)
    setFormState({ ...defaultFormState, domain: domainsForRegion[0] ? String(domainsForRegion[0].id) : '' })
    setIsModalOpen(true)
  }

  const openEditModal = (template: ShiftTemplate) => {
    setEditingTemplateId(template.id)
    setIsCopyingTemplate(false)
    setFormState({
      domain: String(template.domain),
      facility: String(template.facility),
      start_time: template.start_time.slice(0, 5),
      end_time: template.end_time.slice(0, 5),
      availability_type: template.availability_type,
      active_days_of_week: template.active_days_of_week,
      specific_dates: template.specific_dates,
      pending_specific_date: '',
      availability_start_date: template.availability_start_date ?? '',
      availability_end_date: template.availability_end_date ?? '',
      weekend_days: template.weekend_days,
      date_specific_weekend: template.date_specific_weekend,
      night_shift: template.night_shift,
      default_staffing_count: String(template.default_staffing_count),
      active: template.active,
    })
    setIsModalOpen(true)
  }

  const openCopyModal = (template: ShiftTemplate) => {
    setEditingTemplateId(null)
    setIsCopyingTemplate(true)
    setFormState({
      domain: String(template.domain), facility: String(template.facility),
      start_time: template.start_time.slice(0, 5), end_time: template.end_time.slice(0, 5),
      availability_type: template.availability_type,
      active_days_of_week: template.active_days_of_week,
      specific_dates: template.specific_dates,
      pending_specific_date: '',
      availability_start_date: template.availability_start_date ?? '',
      availability_end_date: template.availability_end_date ?? '',
      weekend_days: template.weekend_days,
      date_specific_weekend: template.date_specific_weekend,
      night_shift: template.night_shift, default_staffing_count: String(template.default_staffing_count), active: true,
    })
    setIsModalOpen(true)
  }

  const closeModal = () => {
    setIsModalOpen(false)
    setEditingTemplateId(null)
    setIsCopyingTemplate(false)
    setFormState(defaultFormState)
  }

  const toggleActiveDay = (day: DayOfWeek) => {
    setFormState((current) => {
      const selected = new Set(current.active_days_of_week)
      if (selected.has(day)) {
        selected.delete(day)
      } else {
        selected.add(day)
      }

      const nextDays = DAYS_OF_WEEK.filter((dayOfWeek) => selected.has(dayOfWeek))
      const nextWeekendDays = current.weekend_days.filter((weekendDay) => nextDays.includes(weekendDay))
      return {
        ...current,
        active_days_of_week: nextDays,
        weekend_days: nextWeekendDays,
      }
    })
  }

  const toggleWeekendDay = (day: WeekendDay) => {
    setFormState((current) => {
      if (!current.active_days_of_week.includes(day)) {
        return current
      }

      const selected = new Set(current.weekend_days)
      if (selected.has(day)) {
        selected.delete(day)
      } else {
        selected.add(day)
      }

      const nextWeekendDays = WEEKEND_DAY_OPTIONS.filter((weekendDay) => selected.has(weekendDay))
      return {
        ...current,
        weekend_days: nextWeekendDays,
      }
    })
  }

  const addSpecificDate = () => {
    setFormState((current) => {
      if (!current.pending_specific_date || current.specific_dates.includes(current.pending_specific_date)) {
        return current
      }
      return {
        ...current,
        specific_dates: [...current.specific_dates, current.pending_specific_date].sort(),
        pending_specific_date: '',
      }
    })
  }

  const removeSpecificDate = (dateValue: string) => {
    setFormState((current) => ({
      ...current,
      specific_dates: current.specific_dates.filter((item) => item !== dateValue),
    }))
  }

  const saveTemplate = async () => {
    const staffingCount = Number(formState.default_staffing_count)

    if (!formState.domain || !formState.facility || !formState.start_time || !formState.end_time) {
      setError('Region, Domain, Facility, start time, and end time are required.')
      return
    }

    if (!Number.isInteger(staffingCount) || staffingCount < 1) {
      setError('Required staffing must be a whole number of at least 1.')
      return
    }

    if (formState.availability_type === 'RECURRING' && !formState.active_days_of_week.length) {
      setError('Select at least one active day.')
      return
    }

    if (formState.availability_type === 'DATE_SPECIFIC' && !formState.specific_dates.length) {
      setError('Select at least one date for a date-specific shift.')
      return
    }

    if (
      formState.availability_start_date
      && formState.availability_end_date
      && formState.availability_start_date > formState.availability_end_date
    ) {
      setError('Availability end date must be on or after the start date.')
      return
    }

    const invalidWeekendDays = formState.availability_type === 'RECURRING'
      ? formState.weekend_days.filter((day) => !formState.active_days_of_week.includes(day))
      : []
    if (invalidWeekendDays.length) {
      setError('Weekend designation days must also be selected as active days.')
      return
    }

    try {
      setIsSaving(true)
      setError(null)

      const isEditing = editingTemplateId !== null
      const url = isEditing
        ? `${API_BASE}/shift-templates/${editingTemplateId}/`
        : `${API_BASE}/shift-templates/`
      const method = isEditing ? 'PATCH' : 'POST'

      const response = await fetch(url, {
        method,
        headers: {
          'Content-Type': 'application/json',
        },
        credentials: 'include',
        body: JSON.stringify({
          domain: Number(formState.domain),
          facility: Number(formState.facility),
          start_time: formState.start_time,
          end_time: formState.end_time,
          availability_type: formState.availability_type,
          active_days_of_week: formState.availability_type === 'RECURRING' ? formState.active_days_of_week : [],
          specific_dates: formState.availability_type === 'DATE_SPECIFIC' ? formState.specific_dates : [],
          availability_start_date: formState.availability_start_date || null,
          availability_end_date: formState.availability_end_date || null,
          weekend_days: formState.availability_type === 'RECURRING' ? formState.weekend_days : [],
          date_specific_weekend: formState.availability_type === 'DATE_SPECIFIC' && formState.date_specific_weekend,
          night_shift: formState.night_shift,
          default_staffing_count: staffingCount,
          active: formState.active,
        }),
      })

      if (!response.ok) {
        const errorMessage = await getApiErrorMessage(response)
        throw new Error(errorMessage ?? 'Unable to save shift template')
      }

      await fetchTemplates()
      closeModal()
    } catch (saveError) {
      console.error(saveError)
      setError(saveError instanceof Error ? saveError.message : 'Unable to save shift template changes.')
    } finally {
      setIsSaving(false)
    }
  }

  const disableTemplate = async (template: ShiftTemplate) => {
    if (!template.active) {
      return
    }

    const confirmed = window.confirm(`Disable template "${template.name}"?`)
    if (!confirmed) {
      return
    }

    try {
      setError(null)
      const response = await fetch(`${API_BASE}/shift-templates/${template.id}/`, {
        method: 'PATCH',
        headers: {
          'Content-Type': 'application/json',
        },
        credentials: 'include',
        body: JSON.stringify({ active: false }),
      })

      if (!response.ok) {
        const errorMessage = await getApiErrorMessage(response)
        throw new Error(errorMessage ?? 'Unable to disable shift template')
      }

      await fetchTemplates()
    } catch (disableError) {
      console.error(disableError)
      setError(disableError instanceof Error ? disableError.message : 'Unable to disable template right now.')
    }
  }

  if (isLoading) {
    return <div className="scheduler-loading">Loading shift builder...</div>
  }

  return (
    <div className="facilities-view-card">
      <div className="facilities-header">
        <h2>Shift Builder</h2>
        <div className="contracts-toolbar">
          {regions.length > 1
            ? <label className="facility-field contracts-domain-filter"><span>Region</span><select value={regionFilter} onChange={(event) => { setRegionFilter(event.target.value); setDomainFilter('') }}>{regions.map((region) => <option key={region.id} value={region.id}>{region.name}</option>)}</select></label>
            : <div className="context-static-field contracts-domain-filter"><span>Region</span><strong>{regions[0]?.name ?? '—'}</strong></div>}
          {domainsForRegion.length > 1
            ? <label className="facility-field contracts-domain-filter"><span>Domain</span><select value={domainFilter} onChange={(event) => setDomainFilter(event.target.value)}><option value="">All domains</option>{domainsForRegion.map((domain) => <option key={domain.id} value={domain.id}>{domain.name}</option>)}</select></label>
            : <div className="context-static-field contracts-domain-filter"><span>Domain</span><strong>{domainsForRegion[0]?.name ?? '—'}</strong></div>}
          <label className="facility-field contracts-domain-filter">
            <span>Facility</span>
            <select value={facilityFilter} onChange={(event) => setFacilityFilter(event.target.value)}>
              <option value="">All facilities</option>
              {facilityFilterOptions.map((facility) => (
                <option key={facility.id} value={facility.id}>{facility.name}</option>
              ))}
            </select>
          </label>
          <button type="button" className="primary-action" onClick={openCreateModal}>Add Shift Template</button>
        </div>
      </div>

      {error && <div className="facilities-error">{error}</div>}

      <div className="scheduler-table-wrap">
        <table className="scheduler-table">
          <thead>
            <tr>
              <th>Name</th>
              {regions.length > 1 && <th>Region</th>}
              <th>Domain</th>
              <th>Facility</th>
              <th>Start Time</th>
              <th>End Time</th>
              <th>Type</th>
              <th>Availability</th>
              <th>Weekend</th>
              <th>Night</th>
              <th>Required Staffing</th>
              <th>Status</th>
              <th>Actions</th>
            </tr>
          </thead>
          <tbody>
            {sortedTemplates.map((template) => (
              <tr key={template.id}>
                <td>{template.name}</td>
                {regions.length > 1 && <td>{template.region_name}</td>}
                <td>{template.domain_name}</td>
                <td>{template.facility_name}</td>
                <td>{formatTimeLabel(template.start_time)}</td>
                <td>{formatTimeLabel(template.end_time)}</td>
                <td>{template.availability_type === 'DATE_SPECIFIC' ? 'Date specific' : 'Recurring'}</td>
                <td>
                  <div className="active-days-list">
                    {(template.availability_type === 'DATE_SPECIFIC'
                      ? template.specific_dates
                      : template.active_days_of_week
                    ).map((value) => (
                      <span key={`${template.id}-${value}`} className="active-day-chip">
                        {template.availability_type === 'DATE_SPECIFIC' ? value : value.slice(0, 3)}
                      </span>
                    ))}
                  </div>
                </td>
                <td>
                  {template.availability_type === 'DATE_SPECIFIC'
                    ? (template.date_specific_weekend ? 'Yes' : 'No')
                    : (template.weekend_days.length ? template.weekend_days.join(', ') : '-')}
                </td>
                <td>{template.night_shift ? 'Yes' : 'No'}</td>
                <td>{template.default_staffing_count}</td>
                <td>{template.active ? 'Active' : 'Disabled'}</td>
                <td>
                  <div className="facility-actions">
                    <button type="button" onClick={() => openEditModal(template)}>
                      Edit
                    </button>
                    <button type="button" onClick={() => openCopyModal(template)}>Copy</button>
                    <button
                      type="button"
                      onClick={() => disableTemplate(template)}
                      disabled={!template.active}
                    >
                      Disable
                    </button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {!sortedTemplates.length && <div className="empty-state">No shift templates found</div>}

      {isModalOpen && (
        <div className="shift-modal-overlay" onClick={closeModal}>
          <div className="shift-modal shift-modal-wide" onClick={(event) => event.stopPropagation()}>
            <div className="shift-modal-header">
              <h2>{editingTemplateId ? 'Edit Shift Template' : isCopyingTemplate ? 'Copy Shift Template' : 'Add Shift Template'}</h2>
            </div>

            <div className="shift-modal-body">
              <div className="shift-template-form-row shift-template-context-row">
                <label className="facility-field">
                  <span>Region</span>
                  <select
                    value={String(formDomain?.region ?? regionFilter)}
                    disabled={editingTemplateId !== null || regions.length <= 1}
                    onChange={(event) => {
                      const nextDomain = domains.find((domain) => String(domain.region) === event.target.value)
                      setFormState((current) => ({ ...current, domain: nextDomain ? String(nextDomain.id) : '', facility: '' }))
                    }}
                  >
                    {regions.map((region) => <option key={region.id} value={region.id}>{region.name}</option>)}
                  </select>
                </label>
                <label className="facility-field">
                  <span>Domain</span>
                  <select value={formState.domain} disabled={editingTemplateId !== null} onChange={(event) => setFormState((current) => ({ ...current, domain: event.target.value, facility: '' }))}>
                    <option value="">Select domain</option>
                    {domains.filter((domain) => domain.region === (formDomain?.region ?? Number(regionFilter))).map((domain) => <option key={domain.id} value={domain.id}>{domain.name}</option>)}
                  </select>
                </label>
              </div>

              <div className="shift-template-form-row shift-template-type-row">
                <label className="facility-field">
                  <span>Facility</span>
                  <select
                    value={formState.facility}
                    onChange={(event) =>
                      setFormState((current) => ({ ...current, facility: event.target.value }))
                    }
                  >
                    <option value="">Select facility</option>
                    {activeFacilities.map((facility) => (
                      <option key={facility.id} value={facility.id}>
                        {facility.name}
                      </option>
                    ))}
                  </select>
                </label>
                <fieldset className="shift-availability-fieldset">
                  <legend>Availability</legend>
                  <label><input type="radio" name="shift-availability" checked={formState.availability_type === 'RECURRING'} onChange={() => setFormState((current) => ({ ...current, availability_type: 'RECURRING' }))} /> Recurring</label>
                  <label><input type="radio" name="shift-availability" checked={formState.availability_type === 'DATE_SPECIFIC'} onChange={() => setFormState((current) => ({ ...current, availability_type: 'DATE_SPECIFIC' }))} /> Date specific</label>
                </fieldset>
              </div>

              <div className="shift-template-form-row shift-template-time-row">
                <label className="facility-field">
                  <span>Start Time</span>
                  <input
                    type="time"
                    value={formState.start_time}
                    onChange={(event) =>
                      setFormState((current) => ({ ...current, start_time: event.target.value }))
                    }
                  />
                </label>
                <label className="facility-field">
                  <span>End Time</span>
                  <input
                    type="time"
                    value={formState.end_time}
                    onChange={(event) =>
                      setFormState((current) => ({ ...current, end_time: event.target.value }))
                    }
                  />
                </label>
                <label className="facility-field staffing-field">
                  <span>Required Staffing</span>
                  <input
                    type="number"
                    min={1}
                    step={1}
                    value={formState.default_staffing_count}
                    onChange={(event) =>
                      setFormState((current) => ({ ...current, default_staffing_count: event.target.value }))
                    }
                  />
                </label>
              </div>

              {formState.availability_type === 'RECURRING' ? <fieldset className="days-fieldset">
                <legend>Active Days</legend>
                <div className="days-grid">
                  {DAYS_OF_WEEK.map((day) => (
                    <label key={day} className="day-option">
                      <input
                        type="checkbox"
                        checked={formState.active_days_of_week.includes(day)}
                        onChange={() => toggleActiveDay(day)}
                      />
                      <span>{day}</span>
                    </label>
                  ))}
                </div>
              </fieldset> : (
                <fieldset className="days-fieldset date-specific-fieldset">
                  <legend>Specific Dates</legend>
                  <div className="date-specific-add-row">
                    <input type="date" value={formState.pending_specific_date} onChange={(event) => setFormState((current) => ({ ...current, pending_specific_date: event.target.value }))} />
                    <button type="button" onClick={addSpecificDate} disabled={!formState.pending_specific_date}>Add Date</button>
                  </div>
                  <div className="specific-date-list">
                    {formState.specific_dates.map((dateValue) => (
                      <span key={dateValue} className="specific-date-chip">{dateValue}<button type="button" aria-label={`Remove ${dateValue}`} onClick={() => removeSpecificDate(dateValue)}>×</button></span>
                    ))}
                    {!formState.specific_dates.length && <small>No dates selected.</small>}
                  </div>
                </fieldset>
              )}

              {formState.availability_type === 'RECURRING' ? <fieldset className="days-fieldset">
                <legend>Weekend Designation Days</legend>
                <div className="days-grid">
                  {WEEKEND_DAY_OPTIONS.map((day) => {
                    const activeDaySelected = formState.active_days_of_week.includes(day)
                    return (
                      <label key={day} className="day-option">
                        <input
                          type="checkbox"
                          checked={formState.weekend_days.includes(day)}
                          onChange={() => toggleWeekendDay(day)}
                          disabled={!activeDaySelected}
                        />
                        <span>{day}</span>
                      </label>
                    )
                  })}
                </div>
              </fieldset> : (
                <label className="facility-field inline-checkbox-field date-specific-weekend-field">
                  <span>Count these occurrences as weekend shifts</span>
                  <input type="checkbox" checked={formState.date_specific_weekend} onChange={(event) => setFormState((current) => ({ ...current, date_specific_weekend: event.target.checked }))} />
                </label>
              )}

              <div className="shift-template-toggle-row">
                <label className="facility-field inline-checkbox-field">
                  <span>Night Shift</span>
                  <input
                    type="checkbox"
                    checked={formState.night_shift}
                    onChange={(event) =>
                      setFormState((current) => ({ ...current, night_shift: event.target.checked }))
                    }
                  />
                </label>
                <label className="facility-field inline-checkbox-field">
                  <span>Active</span>
                  <input
                    type="checkbox"
                    checked={formState.active}
                    onChange={(event) =>
                      setFormState((current) => ({ ...current, active: event.target.checked }))
                    }
                  />
                </label>
              </div>

              <fieldset className="days-fieldset shift-template-date-window">
                <legend>Availability Window (Optional)</legend>
                <p className="request-existing-note">Leave both dates blank for immediate, ongoing availability. Dates are inclusive.</p>
                <div className="shift-template-form-row shift-template-date-window-row">
                  <label className="facility-field">
                    <span>Start Date</span>
                    <input
                      type="date"
                      value={formState.availability_start_date}
                      max={formState.availability_end_date || undefined}
                      onChange={(event) => setFormState((current) => ({ ...current, availability_start_date: event.target.value }))}
                    />
                  </label>
                  <label className="facility-field">
                    <span>End Date</span>
                    <input
                      type="date"
                      value={formState.availability_end_date}
                      min={formState.availability_start_date || undefined}
                      onChange={(event) => setFormState((current) => ({ ...current, availability_end_date: event.target.value }))}
                    />
                  </label>
                </div>
              </fieldset>
            </div>

            <div className="shift-modal-actions">
              <button className="secondary" type="button" onClick={closeModal}>
                Cancel
              </button>
              <button type="button" onClick={saveTemplate} disabled={isSaving}>
                {isSaving ? 'Saving...' : 'Save'}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  )
}
