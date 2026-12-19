import React, { useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import Login from './Login'
import './LandingPage.css'

const mobile = [
  {
    image: '/screenshots/mobile-schedule.png',
    width: 780,
    height: 1480,
    title: 'Monthly schedule',
    description: 'Spot your shifts in blue and available shifts in amber. Select a date to see who’s working.',
    alt: 'April calendar with April 6 selected and five shifts at Bay and Hill listed below.',
  },
  {
    image: '/screenshots/mobile-trades.png',
    width: 780,
    height: 1480,
    title: 'Trade requests',
    description: 'Compare both sides of a proposed trade, read your colleague’s note and respond.',
    alt: 'A request to trade Wednesday for Friday with Accept and Decline actions, plus an outgoing request.',
  },
  {
    image: '/screenshots/mobile-stats.png',
    width: 780,
    height: 1480,
    title: 'My Stats',
    description: 'Check your monthly hours, night hours and shift count against the list of assignments.',
    alt: 'April totals of 128 hours, 40 night hours and 14 shifts, followed by a dated shift list.',
  },
]

const desktop = [
  {
    image: '/screenshots/group-schedule.png',
    width: 2220,
    height: 1794,
    title: 'Group schedule',
    description: 'See coverage across facilities for the whole month. Color highlights distinguish your assignments, open shifts and trade activity.',
    alt: 'Group calendar with physician assignments by facility and a legend for shift and trade status.',
  },
  {
    image: '/screenshots/requests.png',
    width: 1959,
    height: 1080,
    title: 'Request Builder',
    description: 'Choose days or specific shifts, set a priority and see how the request affects your limits before saving.',
    alt: 'Three dates selected for a High priority Day Off request with projected request counts.',
  },
  {
    image: '/screenshots/optimizer.png',
    width: 2220,
    height: 1203,
    title: 'Schedule optimizer',
    description: 'Start fresh or improve a previous schedule. Compare penalties, check coverage and review violations before moving to preview.',
    alt: 'Schedule Build Workspace showing the starting and final penalties for Run 3, with 155 assignments and no unfilled shifts.',
  },
  {
    image: '/screenshots/calendar-sync.png',
    width: 1998,
    height: 1122,
    title: 'Calendar Sync',
    description: 'See your published shifts in Google Calendar, Outlook or iCloud. Changes to your ATLAS schedule flow one way into a separate Atlas Shifts calendar.',
    alt: 'Calendar Sync with a sample Google Calendar connection, Outlook and iCloud setup options, and a private calendar subscription.',
  },
]

const screenshots = [...mobile, ...desktop]

export default function LandingPage() {
  const demoURL = import.meta.env.DEV && ['localhost', '127.0.0.1'].includes(window.location.hostname)
    ? '/demo'
    : import.meta.env.VITE_PUBLIC_DEMO === 'enabled' ? 'https://demo.atlasscheduling.com/' : ''
  const location = useLocation()
  const dialog = useRef<HTMLDialogElement>(null)
  const [index, setIndex] = useState(0)
  const current = screenshots[index]

  useEffect(() => {
    const previousTitle = document.title
    document.title = 'ATLAS Physician Scheduling'
    return () => { document.title = previousTitle }
  }, [])

  useEffect(() => {
    if (location.hash === '#desktop') {
      document.getElementById('desktop')?.scrollIntoView()
    } else {
      window.scrollTo(0, 0)
    }
  }, [location])

  function step(direction: number) {
    setIndex(value => (value + direction + screenshots.length) % screenshots.length)
  }

  function screenshot(item: typeof current) {
    return (
      <figure key={item.image}>
        <button
          type="button"
          className="demo-preview"
          aria-label={`Enlarge ${item.title} screenshot`}
          aria-haspopup="dialog"
          onClick={() => {
            setIndex(screenshots.indexOf(item))
            dialog.current?.showModal()
          }}
        >
          <img src={item.image} width={item.width} height={item.height} alt={item.alt} loading="lazy" />
        </button>
        <figcaption>
          <h3>{item.title}</h3>
          <p>{item.description}</p>
        </figcaption>
      </figure>
    )
  }

  return (
    <div className="atlas-landing">
      <header>
        <div className="demo-width demo-bar">
          <div className="landing-brand">
            <img src="/icons/atlas-192.png" alt="" width="58" height="58" />
            <h1>ATLAS <span>Physician Scheduling</span></h1>
          </div>
          {demoURL && (
            <a className="landing-demo" href={demoURL} referrerPolicy="no-referrer">
              <svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path fill="currentColor" d="M3 1.5v13L14 8z" /></svg>
              Demo
            </a>
          )}
          <Login />
        </div>
      </header>
      <main>
        <section className="demo-mobile" id="mobile">
          <div className="demo-width">
            <div className="demo-heading">
              <div>
                <h2>ATLAS on mobile</h2>
                <p>Select a screenshot to enlarge it.</p>
              </div>
              <button type="button" onClick={() => document.getElementById('desktop')?.scrollIntoView()}>Desktop screenshots <span aria-hidden="true">↓</span></button>
            </div>
            <div className="demo-phones">{mobile.map(screenshot)}</div>
          </div>
        </section>
        <section className="demo-desktop demo-width" id="desktop">
          <div className="demo-heading">
            <h2>ATLAS on desktop</h2>
            <button type="button" onClick={() => document.getElementById('mobile')?.scrollIntoView()}>Mobile screenshots <span aria-hidden="true">↑</span></button>
          </div>
          {desktop.map(screenshot)}
        </section>
      </main>
      <footer>All screenshots use fictional names and sample schedules. <button type="button" onClick={() => document.getElementById('email')?.focus()}>Back to login ↑</button></footer>
      <dialog
        className="demo-viewer"
        ref={dialog}
        aria-labelledby="demo-image-title"
        onClick={event => {
          if (event.target === event.currentTarget) dialog.current?.close()
        }}
        onKeyDown={event => {
          if (event.key === 'ArrowLeft') step(-1)
          if (event.key === 'ArrowRight') step(1)
        }}
      >
        <div className="demo-tools">
          <button type="button" aria-label="Previous screenshot" onClick={() => step(-1)}>‹</button>
          <strong id="demo-image-title" aria-live="polite">{current.title}</strong>
          <button type="button" aria-label="Next screenshot" onClick={() => step(1)}>›</button>
          <button type="button" aria-label="Close screenshot" onClick={() => dialog.current?.close()}>×</button>
        </div>
        <a href={current.image} target="_blank" rel="noopener" aria-label={`Open ${current.title} at full size in a new tab`}>
          <img src={current.image} alt={current.alt} />
        </a>
      </dialog>
    </div>
  )
}
