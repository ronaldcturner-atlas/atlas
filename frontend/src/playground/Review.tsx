import React, { useState } from 'react'
import MonthGrid from './MonthGrid'
import Schedule from './Schedule'
import Workspace, { Dialog, type SessionControls } from './Workspace'
import { type Assignment, type DayOff, type Rules, canAssign, dateLabel, describeSchedule, month, timeLabel } from './scenario'

const tabs = ['Workspace', 'Requests', 'Workload', 'Violations']
const guide = [
  'Schedulers can review the optimized schedule, adjust assignments or run the optimizer again. Select a shift below to edit it. When you’re satisfied, choose Preview.',
  'Check your three days off, then review the rest of the group’s requests.',
  'Compare hours, shifts, nights and weekends across the group.',
  'Review exceptions to the rules you chose, then preview the schedule.',
]

type Props = SessionControls & {
  initial: Assignment[]
  names: string[]
  requests: DayOff[]
  rules: Rules
  onSetup: (step: number) => void
}

export default function Review({ initial, names, requests, rules, onSetup, ...session }: Props) {
  const [schedule, setSchedule] = useState(initial)
  const [tab, setTab] = useState(0)
  const [target, setTarget] = useState<Assignment | null>(null)
  const [physician, setPhysician] = useState('')
  const [showSchedule, setShowSchedule] = useState(false)
  const [published, setPublished] = useState(false)
  const [message, setMessage] = useState('')
  const { outcomes, workload, issues } = describeSchedule(schedule, names, requests, rules)
  const granted = outcomes.filter(item => item.person === 0 && item.granted).length
  const changed = initial.some((shift, i) => shift.person !== schedule[i].person)

  function changeTab(index: number) {
    setTab(index)
    setShowSchedule(false)
    setMessage('')
    window.scrollTo(0, 0)
  }

  function reassign(shift: Assignment, person: number) {
    if (published || !canAssign(schedule, shift, person)) return
    setSchedule(schedule.map(item => item === shift ? { ...shift, person } : item))
    setMessage(`${dateLabel(shift.day)} · ${shift.facility} reassigned from ${names[shift.person]} to ${names[person]}. Workload and violations updated.`)
    setTarget(null)
  }

  const scheduleActions = <div className="facility-actions pg-schedule-actions">
    {published ? <button onClick={() => changeTab(0)}>Run summary</button> : <>
      <button onClick={() => changeTab(0)}>Return to editing</button>
      <button className="pg-primary" onClick={() => setPublished(true)}>Publish</button>
    </>}
  </div>

  return <Workspace {...session} names={names} published={published}
    title={showSchedule ? (published ? 'Schedule' : 'Preview') : tab === 2 ? 'Stats' : 'Schedule Build Workspace'}
    active={showSchedule ? 'my-schedule' : tab === 2 ? 'stats' : 'schedule-blocks'}
    select={view => {
      if (view === 'my-schedule') setShowSchedule(true)
      else if (view === 'stats') changeTab(2)
      else if (view === 'schedule-blocks') changeTab(0)
      else if (!published && view === 'facilities') onSetup(0)
      else if (!published && view === 'shift-builder') onSetup(1)
      else if (!published && view === 'contracts') onSetup(2)
      else return false
      return true
    }}>
    {showSchedule ? <Schedule key={String(published)} schedule={schedule} names={names} actions={scheduleActions} published={published}
      stats={() => changeTab(2)} /> :
    <div className="facilities-view-card build-workspace">
      <div className="build-workspace-header">
        <div>
          <div className="build-workspace-scope">North Coast / Physician</div>
          <h2>{month}</h2>
          <div className="build-workspace-subtitle">Apr 1 – Apr 30, 2027 · {published ? 'Published sample' : 'Build'} · Run 1</div>
        </div>
        <div className="facility-actions">
          {!published && <button onClick={() => onSetup(0)}>Revise setup</button>}
          {!published && changed && <button onClick={() => { setSchedule(initial); setMessage('Original rotation restored.') }}>Undo all edits</button>}
          <button className="pg-primary" onClick={() => setShowSchedule(true)}>{published ? 'View schedule' : 'Preview'}</button>
        </div>
      </div>
      <div className="build-workspace-tabs">
        {tabs.map((title, i) => <button key={title} className={tab === i ? 'active' : ''} aria-pressed={tab === i} onClick={() => changeTab(i)}>{title}</button>)}
      </div>
      <section className="optimizer-summary-card">
        <div className="optimizer-summary-grid">
          <div><span>Staged starting penalty</span><strong>18,742,500</strong></div>
          <div><span>Staged final penalty</span><strong>{changed ? 'Edited' : '1,684,200'}</strong></div>
          <div><span>Assignments made</span><strong>{schedule.length}</strong></div>
          <div><span>Unfilled shifts</span><strong>0</strong></div>
          <div><span>Your days off granted</span><strong>{granted} / 3</strong></div>
          <div><span>Violations</span><strong>{issues.length}</strong></div>
        </div>
      </section>
      {!published && <div className="pg-guide pg-note">
        <span>{guide[tab]}</span>
        <div className="facility-actions">
          <button onClick={() => tab === 3 ? setShowSchedule(true) : changeTab(tab + 1)}>Next · {tabs[tab + 1] ?? 'Preview'} →</button>
        </div>
      </div>}
      {message && <div className="contract-saved-banner" role="status">{message}</div>}
      {tab === 0 && <>
        <div className="build-calendar-toolbar">
          <button disabled>Previous</button><strong>{month}</strong><button disabled>Next</button>
          <label className="build-calendar-physician-filter"><span>Physician</span>
            <select value={physician} onChange={e => setPhysician(e.target.value)}>
              <option value="">All physicians</option>
              {names.map((name, i) => <option value={i} key={i}>{name}</option>)}
            </select>
          </label>
        </div>
        <MonthGrid kind="build" render={day => {
          const requested = outcomes.filter(item => item.day === day && (physician === '' || item.person === Number(physician)))
          return <div className="build-day">
            <div className="build-day-heading">
              <div className="build-day-number">{day}</div>
              {!!requested.length && <span className="build-request-icon" title={requested.map(r =>
                names[r.person] + ' · ' + r.priority + ' · ' + (r.granted ? 'Granted' : 'Denied')).join('\n')}>R</span>}
            </div>
            {schedule.filter(s => s.day === day && (physician === '' || s.person === Number(physician))).map(shift =>
              <button key={shift.person} className="build-shift-chip" onClick={() => setTarget(shift)}>
                {shift.shortName} {timeLabel(shift.start)}–{timeLabel(shift.end)} {names[shift.person]} 1/1
              </button>)}
          </div>
        }} />
        {target && <Dialog title={published ? 'Published shift' : 'Edit a shift'} close={() => setTarget(null)}>
          <strong>{dateLabel(target.day)} · {target.facility}</strong>
          <span>{timeLabel(target.start)}–{timeLabel(target.end)}{target.night && ' · Night'}</span>
          {published ? <span>{names[target.person]}</span> :
            <label>Assign physician
              <select value={target.person} onChange={e => reassign(target, Number(e.target.value))}>
                {names.map((name, person) => canAssign(schedule, target, person) && <option key={name} value={person}>{name}</option>)}
              </select>
            </label>}
        </Dialog>}
      </>}
      {tab === 1 && <div className="pg-table">
        <table>
          <thead><tr><th>Physician</th><th>Day off</th><th>Priority</th><th>Outcome</th></tr></thead>
          <tbody>{outcomes.map(item => <tr key={`${item.person}-${item.day}`}>
            <td>{item.person === 0 ? 'Morgan (you)' : names[item.person]}</td>
            <td>{dateLabel(item.day)}</td><td>{item.priority}</td>
            <td className={item.granted ? 'pg-success' : 'pg-error'}>{item.granted ? 'Granted' : 'Denied'}</td>
          </tr>)}</tbody>
        </table>
      </div>}
      {tab === 2 && <div className="pg-table">
        <table>
          <thead><tr><th>Physician</th><th>Hours</th><th>Shifts</th><th>Nights</th><th>Weekend shifts</th></tr></thead>
          <tbody>{workload.map(row => <tr key={row.name}>
            <td>{row.name}</td><td>{row.hours}</td><td>{row.shifts}</td><td>{row.nights}</td><td>{row.weekends}</td>
          </tr>)}</tbody>
        </table>
      </div>}
      {tab === 3 && <>
        <p>These checks reflect the displayed assignments and your sample rules. The staged penalty is illustrative.</p>
        {issues.length === 0 ? <p>No violations of the selected rules.</p> : <div className="pg-table">
          <table>
            <thead><tr><th>Physician</th><th>Rule</th><th>Details</th></tr></thead>
            <tbody>{issues.map((issue, i) => <tr key={i}>
              <td>{names[issue.person]}</td><td>{issue.label}</td><td>{issue.detail}</td>
            </tr>)}</tbody>
          </table>
        </div>}
      </>}
    </div>}
  </Workspace>
}
