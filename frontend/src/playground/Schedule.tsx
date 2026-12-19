import React, { useEffect, useState } from 'react'
import { cells, inMonth, weekdays } from './MonthGrid'
import { type Assignment, dateLabel, days, month, timeLabel } from './scenario'
import { Dialog } from './Workspace'

type Props = { schedule: Assignment[]; names: string[]; actions: React.ReactNode; stats: () => void; published: boolean }
const time = (shift: Assignment) => timeLabel(shift.start) + '–' + timeLabel(shift.end)
const color = (shift: Assignment) => ({ '--facility-color': shift.color } as React.CSSProperties)

function ScheduleGuide({ published, schedule, actions, open, mobile = false }: Pick<Props, 'published' | 'schedule' | 'actions'> & {
  open: (shift: Assignment) => void; mobile?: boolean
}) {
  const own = schedule.find(shift => shift.person === 0)
  return <div className="pg-guide pg-note pg-stage" role="note">
    {published ? <span>
      <strong>Published.</strong> This is the final, live schedule your group would use in ATLAS.
      {own && <> Select {mobile ? 'one of your shifts' : 'a blue shift'} to see your options, or{' '}
        <button className="pg-inline" onClick={() => open(own)}>open your {dateLabel(own.day)} shift</button>.</>}
    </span> : <span>
      <strong>Preview.</strong> Group members can view this schedule block, but they can’t post or trade shifts yet.
      When you’re ready to make the schedule live, select <strong>Publish</strong>.
    </span>}
    {(!mobile || !published) && actions}
  </div>
}

const shiftActions = [
  ['Post this shift', 'Make your shift available for pickup, or choose Trade only to ask for another shift in return.'],
  ['Propose a trade', 'Choose a colleague and the shift you’d like in exchange for yours.'],
  ['Split shift', 'Choose a time within your shift to divide it into two parts.'],
]

function OwnShiftMenu({ mobile }: { mobile: boolean }) {
  const [expanded, setExpanded] = useState('')
  return <>
    <small className="pg-footnote">These are your options as a group member. This example can’t change a shift or send a request.</small>
    {mobile ? <div className="mobile-shift-actions">
      <strong>Shift actions</strong>
      {shiftActions.map(([title, description]) => <React.Fragment key={title}>
        <button aria-expanded={expanded === title} onClick={() => setExpanded(expanded === title ? '' : title)}>
          {title}<span aria-hidden="true">{expanded === title ? '−' : '›'}</span>
        </button>
        {expanded === title && <p>{description}</p>}
      </React.Fragment>)}
    </div> : <fieldset className="schedule-shift-actions pg-example-actions" disabled aria-label="Sample shift actions">
      <div className="shift-post-controls">
        <strong>Post this shift</strong>
        <label><input type="radio" /> Trade only</label>
        <button>Post</button>
        <label className="shift-post-comment">Comment (optional)<textarea placeholder="Add a note for other clinicians" /></label>
      </div>
      <strong>Split shift</strong>
      <div className="pg-example-split"><input type="time" aria-label="Split at" /><button>Split</button></div>
      <div className="propose-trade-controls">
        <strong>Propose a trade</strong>
        <label>Trade with<select><option>Choose user</option></select></label>
        <label>Shift requested<select><option>Choose shift</option></select></label>
        <label>Comments (optional)<textarea /></label>
        <button>Send trade proposal</button>
      </div>
    </fieldset>}
  </>
}

function MobileSchedule({ schedule, names, open, actions, stats, published }: Props & { open: (shift: Assignment) => void }) {
  const [day, setDay] = useState(() => published ? schedule.find(s => s.person === 0)?.day ?? 1 : 1)
  const [list, setList] = useState(false)
  const [mine, setMine] = useState(false)
  const [menu, setMenu] = useState<'users' | 'more' | null>(null)
  const week = Math.floor(cells.indexOf(day) / 7)
  const dates = list ? cells.slice(week * 7, week * 7 + 7).filter(inMonth) : [day]
  return <div className="mobile-preview-phone">
    <div className="mobile-preview-content">
      <header className="mobile-schedule-toolbar">
        <div className="mobile-display-switcher">
          <button className={list ? 'active' : ''} onClick={() => setList(true)}>List</button>
          <button className={list ? '' : 'active'} onClick={() => setList(false)}>Month</button>
        </div>
        <div className="mobile-schedule-view-switcher">
          <button className={mine ? '' : 'active'} onClick={() => setMine(false)}>Group</button>
          <button className={mine ? 'active' : ''} onClick={() => setMine(true)}>My schedule</button>
        </div>
        <div className="mobile-month-heading">
          <button disabled={!list || week === 0} aria-label="Previous week" onClick={() => setDay(Math.max(1, day - 7))}>‹</button>
          <strong>{month}</strong>
          <button disabled={!list || week === cells.length / 7 - 1} aria-label="Next week" onClick={() => setDay(Math.min(days.length, day + 7))}>›</button>
        </div>
      </header>
      <ScheduleGuide published={published} schedule={schedule} actions={actions} open={open} mobile />
      <section className="mobile-month-preview">
        {!list && <>
          <div className="mobile-shift-legend"><span><i className="own" />My shifts</span>{published && !mine && <span><i className="other-status" />Available or open</span>}</div>
          <div className="mobile-weekdays">{weekdays.map(label => <span key={label}>{label[0]}</span>)}</div>
          <div className="mobile-month-grid">
            {cells.map(d => <button key={d} className={d === day ? 'selected' : ''} disabled={!inMonth(d)} aria-label={dateLabel(d)} onClick={() => setDay(d)}>
              {inMonth(d) && <><span>{d}</span>{schedule.some(s => s.day === d && s.person === 0) &&
                <i className="mobile-date-shift-dots"><b className="own" aria-label="My shift" /></i>}</>}
            </button>)}
          </div>
        </>}
        {dates.map(d => {
          const assigned = schedule.filter(s => s.day === d && (!mine || s.person === 0))
            .sort((a, b) => (list ? 0 : Number(b.person === 0) - Number(a.person === 0)) || a.start.localeCompare(b.start))
          return <section className="mobile-day-schedule" key={d}>
            <header><span>{list ? 'Schedule' : 'Selected date'}</span><strong>{new Date(2027, 3, d).toLocaleDateString('en-US', { weekday: 'long', month: 'long', day: 'numeric' })}</strong></header>
            {!assigned.length && <div className="mobile-no-shifts">No shifts scheduled</div>}
            {assigned.map(shift =>
              <button key={shift.person} style={color(shift)} onClick={() => open(shift)}
                className={shift.person === 0 ? 'shift-tone-own calendar-own-highlight' : 'shift-tone-standard'}>
                <i style={{ backgroundColor: shift.color }} /><span><strong>{shift.shortName}</strong><small>{time(shift)}</small></span>
                <b>{shift.person ? names[shift.person] : 'Avery Morgan'}<small>MD</small></b><em>›</em>
              </button>)}
          </section>
        })}
      </section>
    </div>
    <nav className="mobile-bottom-nav" aria-label="Primary mobile navigation">
      <button className="active" onClick={() => { setMine(false); setList(false) }}><span aria-hidden="true">▦</span>Schedule</button>
      <button onClick={stats}><span aria-hidden="true">▥</span>Stats</button>
      <button onClick={() => setMenu('users')}><span aria-hidden="true">●</span>Users</button>
      <button onClick={() => setMenu('more')}><span aria-hidden="true">•••</span>More</button>
    </nav>
    {menu && <Dialog title={menu === 'users' ? 'Users' : 'North Coast / Physician'} close={() => setMenu(null)}>
      {menu === 'users' ? [...names].sort().map(name => <strong key={name}>{name}</strong>) : actions}
    </Dialog>}
  </div>
}

// Mirror Calendar's display markup with the shared Atlas stylesheet. Mounting
// Calendar itself would load real schedules and persist the visitor's filters.
export default function Schedule({ schedule, names, actions, stats, published }: Props) {
  const [compact, setCompact] = useState(() => matchMedia('(max-width: 820px)').matches)
  const [selected, setSelected] = useState<Assignment | null>(null)
  const [people, setPeople] = useState<number[]>([])
  const [available, setAvailable] = useState(false)
  const [tradeInfo, setTradeInfo] = useState(false)
  useEffect(() => {
    const media = matchMedia('(max-width: 820px)')
    const resize = () => setCompact(media.matches)
    media.addEventListener('change', resize)
    return () => media.removeEventListener('change', resize)
  }, [])
  const all = !people.length
  const mine = people.length === 1 && people[0] === 0 && !available
  const label = all ? 'Group Schedule' : available ? 'Mine & Available Shifts' : mine ? 'My Schedule' : people.length + ' Selected User Schedule' + (people.length === 1 ? '' : 's')
  function filter(ids: number[], includeAvailable = false) {
    setPeople(ids)
    setAvailable(includeAvailable)
  }

  return <>
    {compact ? <MobileSchedule schedule={schedule} names={names} open={setSelected} actions={actions} stats={stats} published={published} /> :
    <div className="calendar-card">
      <ScheduleGuide published={published} schedule={schedule} actions={actions} open={setSelected} />
      <div className="calendar-sticky-controls">
        <div className="schedule-scope-toolbar">
          <div className="schedule-scope-field"><span>Region</span><strong>North Coast</strong></div>
          <div className="schedule-scope-field"><span>Domain</span><strong>Physician</strong></div>
        </div>
        <div className="calendar-header">
          <div className="calendar-heading-row">
            <div className="calendar-month-navigation" title="Only April 2027 is included in the demo">
              <button className="return-current-month" disabled>▦ This Month</button>
              <button disabled aria-label="Previous month">◀</button>
              <div className="month-label">
                <select aria-label="Calendar month" disabled><option>April</option></select>
                <select aria-label="Calendar year" disabled><option>2027</option></select>
              </div>
              <button disabled aria-label="Next month">▶</button>
            </div>
          </div>
          <div className="schedule-toolbar">
            {published && <button className="trade-center-button" onClick={() => setTradeInfo(true)}>Trade requests</button>}
            <button className={`schedule-view-button ${mine ? 'selected' : ''}`} onClick={() => filter([0])}>My Schedule</button>
            {published && <button className={`schedule-view-button ${available ? 'selected' : ''}`} onClick={() => filter([0], true)}>Mine &amp; Available Shifts</button>}
            <button className={`schedule-view-button ${all ? 'selected' : ''}`} onClick={() => filter([])}>Group Schedule</button>
            <details className="physician-filter-menu" onBlur={event => {
              if (!event.currentTarget.contains(event.relatedTarget)) event.currentTarget.open = false
            }}>
              <summary>{all ? 'All Users' : available ? 'Mine & Available Shifts' : people.length + (people.length === 1 ? ' physician' : ' physicians')}</summary>
              <div className="physician-filter-popover">
                <div className="physician-filter-heading"><strong>Show schedules</strong><button onClick={() => filter([])} disabled={all}>Clear</button></div>
                <div className="physician-filter-list">
                  {names.map((name, i) => ({ name, i })).sort((a, b) => a.name.localeCompare(b.name)).map(({ name, i }) =>
                    <label key={i}><input type="checkbox" checked={people.includes(i)}
                      onChange={e => filter(e.target.checked ? [...people, i] : people.filter(id => id !== i))} /><span>{name}</span></label>)}
                </div>
              </div>
            </details>
          </div>
        </div>
        <div className="schedule-filter-status schedule-view-banner"><strong>{label}</strong>
          {available && <span>No open or posted shifts in this sample.</span>}
        </div>
        <div className="calendar-weekday-banner">{weekdays.map(weekday => <span key={weekday}>{weekday}</span>)}</div>
      </div>
      <div className="grid">
        {cells.map(day => {
          const shifts = schedule.filter(s => s.day === day && (all || people.includes(s.person)))
          return <div key={day} className={inMonth(day) ? 'day-cell' : 'day-cell day-cell-adjacent'}>
            <div className="day-number">{inMonth(day) ? day : dateLabel(day).split(', ')[1]}</div>
            {!!shifts.length && <div className="shifts-container">
              <section className="calendar-domain-group" style={{ '--domain-ribbon': '#8b5cf6' } as React.CSSProperties}>
                {shifts.map(shift => (
                  <button key={shift.person} style={color(shift)} onClick={() => setSelected(shift)}
                    className={`shift-item shift-item-compact facility-bordered-shift clickable ${shift.person === 0 ? 'shift-status-own' : ''}`}>
                    <span className="calendar-shift-label">
                      <span className="calendar-shift-name">{shift.shortName} {time(shift)}</span>
                      <span className="calendar-shift-user">{names[shift.person]}</span>
                    </span>
                  </button>
                ))}
              </section>
            </div>}
          </div>
        })}
      </div>
    </div>}
    {selected && <Dialog title="Shift details" close={() => setSelected(null)}>
      <div className="detail-row"><span>Facility</span><span>{selected.facility}</span></div>
      <div className="detail-row"><span>User</span><span>{selected.person ? names[selected.person] : 'Avery Morgan (you)'}</span></div>
      <div className="detail-row"><span>Role</span><span>Physician</span></div>
      <div className="detail-row"><span>Date</span><span>{dateLabel(selected.day)}, 2027</span></div>
      <div className="detail-row"><span>Time</span><span>{time(selected)}{selected.end <= selected.start && ' · Next day'}</span></div>
      {published && selected.person === 0 && <OwnShiftMenu mobile={compact} />}
    </Dialog>}
    {tradeInfo && <Dialog title="Trade requests" close={() => setTradeInfo(false)}>
      There are no trade requests in this sample. Trades are unavailable in the demo.
    </Dialog>}
  </>
}
