export type Shift = { start: string; end: string; night: boolean }
export type Facility = { name: string; shortName: string; color: string; shifts: Shift[] }
export type Rules = { rest: number; days: number; nights: number; weekends: number }
export type Priority = 'High' | 'Medium' | 'Low'
export type DayOff = { day: number; person: number; priority: Priority }
export type Assignment = Shift & { facility: string; shortName: string; color: string; day: number; person: number }

export const roster = [
  'Morgan', 'Bennett', 'Kim', 'Reyes', 'Allen', 'Patel', 'Shah', 'Rivera', 'Chen', 'Clark',
  'Davis', 'Watts', 'Cruz', 'Lee', 'Singh', 'Wilson', 'Hayes', 'Shaw', 'Bailey', 'Vega',
  'Lopez', 'Dunn', 'Park', 'Taylor', 'Rao', 'Nolan', 'Evans', 'Ortiz', 'Fox', 'Tran',
  'Gomez', 'Walker', 'Price', 'Diaz', 'Nair', 'Hall', 'Owens', 'Stone', 'Bell', 'Lin',
  'Foster', 'Gray', 'Banks', 'Parkinson', 'Flores', 'Khan', 'Nguyen', 'Wang', 'Jain', 'Dean',
  'Webb', 'Blake', 'Green', 'Quinn', 'Reed', 'Baker', 'Lewis', 'Ahmed', 'Moore', 'Garcia',
]

export const month = 'April 2027'
export const days = Array.from({ length: 30 }, (_, i) => i + 1)
export const firstWeekday = new Date(2027, 3, 1).getDay()
export const isWeekend = (day: number) => [0, 6].includes((firstWeekday + day - 1) % 7)
export const dateLabel = (day: number) => new Date(2027, 3, day).toLocaleDateString('en-US', {
  month: 'short', day: 'numeric', weekday: 'short',
})

const priorities: Priority[] = ['High', 'Medium', 'Low']
export const initialRules: Rules = { rest: 10, days: 5, nights: 3, weekends: 4 }

// Each row is a ready-made daily template for the selected number of shifts.
const patterns = [
  [[7, 19]],
  [[7, 19], [19, 7]],
  [[7, 15], [15, 23], [23, 7]],
  [[7, 17], [10, 20], [16, 2], [21, 7]],
  [[7, 15], [10, 18], [13, 21], [15, 23], [23, 7]],
  [[7, 15], [9, 17], [11, 19], [13, 21], [15, 23], [23, 7]],
]
export const maxShifts = patterns.length

export function template(count: number): Shift[] {
  const hour = (value: number) => String(value).padStart(2, '0') + ':00'
  return patterns[count - 1].map(([start, end]) => ({
    start: hour(start), end: hour(end), night: start >= 19,
  }))
}

export const sampleSites: Facility[] = [
  { name: 'Central Hospital', shortName: 'Cen', color: '#2668bc', shifts: template(4) },
  { name: 'Riverside Hospital', shortName: 'Riv', color: '#008879', shifts: template(3) },
  { name: 'Community Hospital', shortName: 'Com', color: '#8053bd', shifts: template(2) },
]

export function timeLabel(time: string) {
  const [hour, minute] = time.split(':')
  return `${Number(hour) % 12 || 12}${minute === '00' ? '' : ':' + minute}${Number(hour) < 12 ? 'a' : 'p'}`
}

function minutes(time: string) {
  const [h, m] = time.split(':').map(Number)
  return h * 60 + m
}

export function duration(shift: Shift) {
  const difference = minutes(shift.end) - minutes(shift.start)
  return difference > 0 ? difference : difference + 1440
}

export function hours(totalMinutes: number) {
  return Number((totalMinutes / 60).toFixed(1))
}

function teamStart(day: number, daily: number) {
  return Math.floor((day - 1) / 2) * daily
}

export function sampleRequests(count: number, daily: number): DayOff[] {
  return Array.from({ length: count - 1 }, (_, i) => priorities.map((priority, j) => {
    const person = i + 1
    let day = (i * 7 + j * 11) % days.length + 1
    // Stage colleagues' High requests on their regular days off. Leave
    // potential conflicts with reserve coverage and lower priorities visible.
    const slot = (person + count - teamStart(day, daily) % count) % count
    if (priority === 'High' && slot < daily) day += day > 28 ? -2 : 2
    return { person, day, priority }
  })).flat()
}

// A scripted two-day rotation, independent of Atlas scheduling and scoring.
// A reserve covers the visitor's days off. No solver or candidate search runs.
export function stagedSchedule(sites: Facility[], count: number, personal: DayOff[]): Assignment[] {
  const slots = sites.flatMap(site => site.shifts.map(shift => ({
    ...shift, facility: site.name, shortName: site.shortName, color: site.color,
  })))
  const assignments: Assignment[] = []
  for (const day of days) {
    const offset = teamStart(day, slots.length)
    for (const [i, slot] of slots.entries()) {
      const regular = (offset + i) % count
      const off = regular === 0 && personal.some(item => item.day === day)
      // Extend the neighboring team's matching shift so an overnight cover
      // cannot overlap a different start time the following morning.
      const reserve = day % 2 ? count - slots.length : slots.length
      const person = off ? reserve : regular
      assignments.push({ ...slot, day, person })
    }
  }
  // With a large roster, the visitor's entire rotation can fall on requested
  // days off. Give them a sample shift to inspect after publication.
  if (!assignments.some(shift => shift.person === 0)) {
    const cover = assignments.find(shift => !personal.some(request => request.day === shift.day))
    if (cover) cover.person = 0
  }
  return assignments
}

export function canAssign(schedule: Assignment[], selected: Assignment, person: number) {
  const start = selected.day * 1440 + minutes(selected.start)
  return !schedule.some(shift => {
    if (shift === selected || shift.person !== person) return false
    if (shift.day === selected.day) return true
    const other = shift.day * 1440 + minutes(shift.start)
    return start < other + duration(shift) && other < start + duration(selected)
  })
}

export function describeSchedule(schedule: Assignment[], names: string[], requests: DayOff[], rules: Rules) {
  const issues: { person: number; label: string; detail: string }[] = []
  const outcomes = requests.map(request => ({
    ...request, granted: !schedule.some(s => s.person === request.person && s.day === request.day),
  }))
  const workload = names.map((name, person) => {
    const assigned = schedule.filter(s => s.person === person)
    const weekends = assigned.filter(s => isWeekend(s.day)).length
    let streak = 0
    let nights = 0
    assigned.forEach((shift, index) => {
      const previous = assigned[index - 1]
      const adjacent = previous?.day === shift.day - 1
      streak = adjacent ? streak + 1 : 1
      nights = shift.night ? (adjacent ? nights + 1 : 1) : 0
      const date = dateLabel(shift.day)
      if (previous) {
        const gap = (shift.day - previous.day) * 1440 + minutes(shift.start) - minutes(previous.start) - duration(previous)
        if (gap < rules.rest * 60) issues.push({ person, label: 'Rest', detail: `${date} · ${hours(gap)}h off, minimum ${rules.rest}h` })
      }
      if (streak === rules.days + 1) issues.push({ person, label: 'Consecutive days', detail: `${date} · exceeds ${rules.days} days` })
      if (nights === rules.nights + 1) issues.push({ person, label: 'Consecutive nights', detail: `${date} · exceeds ${rules.nights} nights` })
    })
    if (weekends > rules.weekends) issues.push({ person, label: 'Weekend shifts', detail: `${weekends} shifts, maximum ${rules.weekends}` })
    return {
      name, shifts: assigned.length, hours: hours(assigned.reduce((sum, s) => sum + duration(s), 0)),
      nights: assigned.filter(s => s.night).length, weekends,
    }
  })
  const weights = { High: 10000, Medium: 1000, Low: 100 }
  for (const request of outcomes.filter(item => !item.granted)) {
    issues.push({
      person: request.person, label: `${request.priority} request`,
      detail: `${dateLabel(request.day)} · day off denied (${weights[request.priority].toLocaleString('en-US')} points)`,
    })
  }
  return { workload, outcomes, issues }
}
