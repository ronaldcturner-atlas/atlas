import React from 'react'
import { days, firstWeekday } from './scenario'

export const weekdays = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday']
export const cells = Array.from({ length: Math.ceil((firstWeekday + days.length) / 7) * 7 }, (_, i) => i + 1 - firstWeekday)
export const inMonth = (day: number) => day >= 1 && day <= days.length

export default function MonthGrid({ kind, render }: {
  kind: 'request' | 'build'; render: (day: number) => React.ReactNode
}) {
  const prefix = kind === 'request' ? 'request-builder' : 'build-calendar'
  return <section className={kind === 'request' ? 'request-builder-calendar' : 'build-calendar'}>
    <div className={prefix + '-weekdays'}>{weekdays.map(day => <span key={day}>{day.slice(0, 3)}</span>)}</div>
    <div className={prefix + '-grid'}>
      {cells.map(day => inMonth(day)
        ? <React.Fragment key={day}>{render(day)}</React.Fragment>
        : <div key={day} className={kind === 'request' ? 'request-day-cell request-day-cell-empty' : 'build-day build-day-empty'} />)}
    </div>
  </section>
}
