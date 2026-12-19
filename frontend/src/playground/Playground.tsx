import React, { useEffect, useState } from 'react'
import Walkthrough from './Walkthrough'
import { roster } from './scenario'
import './playground.css'

export default function Playground() {
  const [signedIn, setSignedIn] = useState(false)
  const [session, setSession] = useState(0)
  const [expired, setExpired] = useState(false)

  useEffect(() => {
    // A restored tab must never revive a signed-in playground or its data.
    const restore = (event: PageTransitionEvent) => {
      if (event.persisted) window.location.reload()
    }
    window.addEventListener('pageshow', restore)
    return () => window.removeEventListener('pageshow', restore)
  }, [])

  useEffect(() => {
    if (!signedIn) return
    const end = Date.now() + 60 * 60_000
    let idle = Date.now() + 15 * 60_000
    let timer: number
    function check(event?: Event) {
      window.clearTimeout(timer)
      const now = Date.now()
      if (now >= Math.min(end, idle)) {
        setSignedIn(false)
        setExpired(true)
        return
      }
      if (event?.type === 'keydown' || event?.type === 'pointerdown') idle = now + 15 * 60_000
      timer = window.setTimeout(check, Math.min(end, idle) - now)
    }
    const events = ['keydown', 'pointerdown', 'visibilitychange']
    events.forEach(name => document.addEventListener(name, check))
    check()
    return () => {
      window.clearTimeout(timer)
      events.forEach(name => document.removeEventListener(name, check))
    }
  }, [signedIn])

  if (signedIn) return <Walkthrough key={session} roster={roster}
    restart={() => setSession(session + 1)} exit={() => setSignedIn(false)} />

  return (
    <main className="login-container schedule-light-theme">
      <div className="login-card">
        <div className="login-header">
          <img className="login-logo" src="/atlas-logo.png" alt="Atlas" />
          <h1 className="login-subtitle">ATLAS Scheduling Demo</h1>
        </div>
        {expired && <div className="login-error" role="status">Your session ended. Sign in again to start a new walkthrough.</div>}
        <p className="pg-login-note">Walk through a month of scheduling, from setting up facilities to publishing a schedule for your group.</p>
        <p className="pg-login-note"><strong>This is a simulation.</strong> Only selected ATLAS features are available. The optimizer results are staged and nothing is saved.</p>
        <button className="login-button" onClick={() => { setExpired(false); setSignedIn(true) }}>Sign in as guest</button>
        <a className="login-demo-link" href="/">Back to ATLAS</a>
      </div>
    </main>
  )
}
