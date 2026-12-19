import React, { useEffect, useState } from 'react'
import {
  type Assignment, type DayOff, type Facility, type Rules, type Shift,
  dateLabel, days, duration, hours, initialRules,
  maxShifts, month, sampleRequests, sampleSites, stagedSchedule, template,
} from './scenario'
import Review from './Review'
import Workspace, { type SessionControls } from './Workspace'
import MonthGrid from './MonthGrid'

const steps = ['Facilities', 'Shift Builder', 'Contracts', 'Request Builder', 'Schedule Build Workspace']
const views = ['facilities', 'shift-builder', 'contracts', 'schedule-blocks', 'schedule-blocks'] as const
const questions = [
  'How many facilities do you schedule?',
  'When do your shifts start and end?',
  'What are your scheduling rules?',
  'Which three days would you like off?',
  'Ready to build your schedule?',
]

function Counter({ label, value, min, max, onChange }: {
  label: string; value: number; min: number; max: number; onChange: (value: number) => void
}) {
  return <div className="pg-counter">
    <button aria-label={`Decrease ${label}`} disabled={value <= min} onClick={() => onChange(value - 1)}>−</button>
    <select aria-label={label} value={value} onChange={e => onChange(Number(e.target.value))}>
      {Array.from({ length: max - min + 1 }, (_, i) => <option key={i}>{i + min}</option>)}
    </select>
    <button aria-label={`Increase ${label}`} disabled={value >= max} onClick={() => onChange(value + 1)}>+</button>
  </div>
}

function ShiftEditor({ site, update }: { site: Facility; update: (shifts: Shift[]) => void }) {
  function edit(index: number, patch: Partial<Shift>) {
    update(site.shifts.map((shift, i) => i === index ? { ...shift, ...patch } : shift))
  }
  return <section className="pg-site">
    <h3><i style={{ background: site.color }} />{site.name}</h3>
    {site.shifts.map((shift, index) => {
      const label = `${site.name} shift ${index + 1}`
      return <div className="pg-shift" key={index}>
        <label><span>Start</span><input type="time" required aria-label={`${label} start`} value={shift.start} onChange={e => edit(index, { start: e.target.value })} /></label>
        <label><span>End</span><input type="time" required aria-label={`${label} end`} value={shift.end} onChange={e => edit(index, { end: e.target.value })} /></label>
        <label className="pg-night"><input type="checkbox" aria-label={`${label} night`} checked={shift.night} onChange={e => edit(index, { night: e.target.checked })} />Night</label>
        <small>{shift.start && shift.end ? `${hours(duration(shift))}h${shift.end <= shift.start ? ' · next day' : ''}` : 'Set both times'}</small>
      </div>
    })}
  </section>
}

const limits = [
  { key: 'rest', label: 'Minimum hours off', hint: 'Rest between the end of one shift and the next start.', min: 0, max: 24 },
  { key: 'days', label: 'Consecutive days', hint: 'Maximum workdays in a row.', min: 1, max: 14 },
  { key: 'nights', label: 'Consecutive nights', hint: 'Maximum night shifts in a row.', min: 1, max: 10 },
  { key: 'weekends', label: 'Weekend shifts', hint: 'Maximum Saturday and Sunday shifts per physician this month.', min: 0, max: 8 },
] as const

function Preferences({ rules, update }: { rules: Rules; update: (rules: Rules) => void }) {
  return <>
    <div className="pg-note" role="note">
      <strong>Sample contract rules</strong>
      <p>These four rules are a small sample of how you can tailor schedules to your group. In the full version of ATLAS, you can also set different rules for each contract.</p>
    </div>
    {limits.map(({ key, label, hint, min, max }) => <div className="pg-line" key={key}>
      <div><strong>{label}</strong><small>{hint}</small></div>
      <Counter label={label} value={rules[key]} min={min} max={max} onChange={v => update({ ...rules, [key]: v })} />
    </div>)}
  </>
}

function Requests({ personal, other, update }: { personal: DayOff[]; other: DayOff[]; update: (items: DayOff[]) => void }) {
  function toggle(day: number) {
    if (personal.some(item => item.day === day)) {
      update(personal.filter(item => item.day !== day))
    } else if (personal.length < 3) {
      update([...personal, { person: 0, day, priority: 'High' }])
    }
  }
  return <>
    <div className="request-builder-toolbar">
      <div className="request-builder-physician"><span>Physician</span><div className="request-builder-selected-name">Avery Morgan</div></div>
      <div className="request-builder-month-nav"><button disabled>Previous</button><strong>{month}</strong><button disabled>Next</button></div>
    </div>
    <div className="request-builder-layout">
        <MonthGrid kind="request" render={day => {
          const request = personal.find(item => item.day === day)
          const total = other.filter(item => item.day === day).length
          return <button className={`request-day-cell${request ? ' request-day-multi-selected' : ''}`} aria-label={dateLabel(day)} aria-pressed={!!request} disabled={!request && personal.length === 3} onClick={() => toggle(day)}>
            <span className="request-day-header"><strong>{day}</strong><span className="request-day-counts">{total ? '+' + total : ''}</span></span>
            {request && <span className="pg-request">Day off</span>}
          </button>
        }} />
      <aside className="request-editor pg-inset">
        <h3 aria-live="polite">Day Off · {personal.length} of 3</h3>
        <small>+ shows other physicians’ day-off requests.</small>
        {!!personal.length && <ul>{personal.map(item => <li key={item.day}>{dateLabel(item.day)}</li>)}</ul>}
        {personal.length > 0 && <small>Select a date again to remove it.</small>}
      </aside>
    </div>
    <p className="pg-footnote">In the full version of ATLAS, members choose a priority for each request. Your group sets the number of High, Medium and Low requests each member can make.</p>
  </>
}

const simulationSeconds = 15
const stages = [
  { title: 'Checking coverage', penalty: null },
  { title: 'Filling the month', penalty: '18,742,500' },
  { title: 'Reviewing requests', penalty: '8,412,000' },
  { title: 'Balancing workloads', penalty: '4,285,600' },
  { title: 'Reviewing nights and weekends', penalty: '2,137,400' },
]

function Simulation({ finish, cancel }: { finish: () => void; cancel: () => void }) {
  const [progress, setProgress] = useState(0)
  useEffect(() => {
    const start = Date.now()
    const timer = window.setInterval(() => {
      const percent = Math.min(100, Math.floor((Date.now() - start) * 100 / (simulationSeconds * 1000)))
      if (percent === 100) finish()
      else setProgress(percent)
    }, 150)
    return () => window.clearInterval(timer)
  }, [finish])
  const stage = stages[Math.floor(progress / 20)]
  return <section className="pg-simulation">
    <div className="build-workspace-scope">Staged optimizer · {month}</div>
    <h2 aria-live="polite">{stage.title}</h2>
    <progress value={progress} max={100} aria-label="Simulated optimizer progress" />
    <strong>Sample penalty &nbsp; {stage.penalty ?? '—'}</strong>
    <p>This {simulationSeconds}-second simulation uses a preset rotation and sample scores.</p>
    <div className="facility-actions pg-actions">
      <button onClick={cancel}>Cancel</button>
      <button className="pg-primary" onClick={finish}>Skip to results</button>
    </div>
  </section>
}

export default function Walkthrough({ roster, ...session }: { roster: string[] } & SessionControls) {
  const [step, setStep] = useState(0)
  const [siteCount, setSiteCount] = useState(0)
  const [sites, setSites] = useState(sampleSites)
  const [headcount, setHeadcount] = useState<number | null>(null)
  const [rules, setRules] = useState(initialRules)
  const [personal, setPersonal] = useState<DayOff[]>([])
  const [running, setRunning] = useState(false)
  const [schedule, setSchedule] = useState<Assignment[]>([])
  const active = sites.slice(0, siteCount)
  const shifts = active.flatMap(site => site.shifts)
  const complete = shifts.every(shift => shift.start && shift.end)
  const minimum = shifts.length * 2
  // Base the initial suggestion on the preset hours. Time edits on the next
  // screen must never change the number of physicians the visitor selected.
  const presets = active.flatMap(site => template(site.shifts.length))
  const hoursNeeded = hours(presets.reduce((sum, shift) => sum + duration(shift), 0) * days.length)
  const suggested = Math.min(roster.length, Math.max(minimum, Math.ceil(hoursNeeded / 120)))
  const count = Math.max(minimum, headcount ?? suggested)
  const other = sampleRequests(count, shifts.length)
  const ready = siteCount > 0 && (step !== 1 || complete) && (step !== 3 || personal.length === 3)

  function updateSite(index: number, shifts: Shift[]) {
    setSites(sites.map((site, i) => i === index ? { ...site, shifts } : site))
  }

  function finish() {
    setSchedule(stagedSchedule(active, count, personal))
    setRunning(false)
    setStep(5)
  }

  useEffect(() => {
    window.scrollTo(0, 0)
    document.querySelector<HTMLElement>('.pg-page')?.focus({ preventScroll: true })
  }, [step, running])

  const totals = [
    ['Facilities', siteCount], ['Physicians', count], ['Shifts per day', shifts.length],
    ['Monthly shifts', shifts.length * days.length], ['Day-off requests', other.length + personal.length],
  ]

  const names = roster.slice(0, count)
  if (step === 5) return <Review {...session} initial={schedule} names={names}
    rules={rules} requests={[...personal, ...other]} onSetup={setStep} />

  return <Workspace {...session} title={steps[step]} active={views[step]} names={names} select={view => {
    const target = views.findIndex(item => item === view)
    if (running || target < 0 || target > step) return false
    setStep(target)
    return true
  }}>
    <div className="facilities-view-card pg-page" tabIndex={-1}>
      <div className="build-workspace-header">
        <div>
          <div className="build-workspace-scope">North Coast / Physician · {month}</div>
          <h2>{questions[step]}</h2>
        </div>
        <span className="pg-status">Guided walkthrough · Step {step + 1} of 6</span>
      </div>
      {running ? <Simulation finish={finish} cancel={() => setRunning(false)} /> : <>
        {step === 0 && <>
          <div className="pg-choices">
            {[1, 2, 3].map(n => <button key={n} aria-pressed={siteCount === n} onClick={() => setSiteCount(n)}>
              {n} {n === 1 ? 'facility' : 'facilities'}
            </button>)}
          </div>
          {siteCount > 0 && <>
            <h3>How many shifts per day?</h3>
            {active.map((site, i) => <div className="pg-line" key={site.name}>
              <strong><i style={{ background: site.color }} />{site.name} ({site.shortName})</strong>
              <Counter label={`${site.name} shifts`} value={site.shifts.length} min={1} max={maxShifts}
                onChange={n => updateSite(i, template(n))} />
            </div>)}
            <div className="pg-line pg-inset">
              <div><strong>How many physicians?</strong>
                <small>{suggested} suggested for {shifts.length * days.length} shifts at the preset hours. This rotation needs at least {minimum} physicians.</small>
              </div>
              <Counter label="Physicians" value={count} min={minimum} max={roster.length} onChange={setHeadcount} />
            </div>
          </>}
        </>}
        {step === 1 && <>
          <p>Use the suggested hours or edit each shift. End times at or before the start fall on the next day. Saturdays and Sundays count as weekends in this sample.</p>
          {active.map((site, i) => <ShiftEditor key={site.name} site={site} update={shifts => updateSite(i, shifts)} />)}
          {!complete && <p role="alert" className="pg-error">Enter a start and end time for every shift.</p>}
        </>}
        {step === 2 && <Preferences rules={rules} update={setRules} />}
        {step === 3 && <Requests personal={personal} other={other} update={setPersonal} />}
        {step === 4 && <>
          <p>This simulation uses your shift times and a preset rotation with your three days off covered. Scores are illustrative. Your rules flag exceptions in the sample schedule.</p>
          <div className="optimizer-summary-grid">{totals.map(([label, value]) => <div key={label}><span>{label}</span><strong>{value}</strong></div>)}</div>
          {active.map(site => <div className="pg-line" key={site.name}>
            <strong><i style={{ background: site.color }} />{site.name}</strong>
            <span>{site.shifts.length} per day · {site.shifts.length * days.length} shifts</span>
          </div>)}
          <p>Dr. Morgan’s requests · {personal.map(item => dateLabel(item.day)).join(' · ')}</p>
        </>}
        <div className="facility-actions pg-actions">
          {step > 0 && <button onClick={() => setStep(step - 1)}>Back</button>}
          <button className="pg-primary" disabled={!ready} onClick={() => step === 4 ? setRunning(true) : setStep(step + 1)}>
            {step === 4 ? 'Run ATLAS Optimizer' : 'Continue'}
          </button>
        </div>
      </>}
    </div>
  </Workspace>
}
