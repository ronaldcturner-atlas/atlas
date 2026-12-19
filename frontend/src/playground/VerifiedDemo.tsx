import React, { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import '../index.css'
import '../components/Login.css'
import '../components/MobileNavigationPreview.css'
import './playground.css'
import Walkthrough from './Walkthrough'
import { roster } from './scenario'

function session(action: 'check' | 'exit') {
  return fetch('/auth/visitor/' + action, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    cache: 'no-store', keepalive: true, signal: AbortSignal.timeout(5000),
  })
}

function VerifiedDemo() {
  const [sample, setSample] = useState(0)
  const [ended, setEnded] = useState(false)
  function exit() {
    setEnded(true)
    void session('exit').catch(() => {}).finally(() => window.location.replace('/'))
  }

  useEffect(() => {
    if (ended) return
    let lastInput = Date.now()
    let lastCheck = 0
    let expires = Number.POSITIVE_INFINITY
    let deadline: number
    let pending = false
    let disposed = false
    function check(e?: Event) {
      const now = Date.now()
      if (now >= expires || now - lastInput >= 15 * 60000) return exit()
      if (e?.type === 'keydown' || e?.type === 'pointerdown') lastInput = now
      if (pending || (now - lastCheck < 60000 && e?.type !== 'visibilitychange')) return
      // Only active use extends the server idle deadline. No sample data leaves the tab.
      if (lastInput <= lastCheck && e?.type !== 'visibilitychange') return
      pending = true
      lastCheck = now
      void session('check').then(async r => {
        if (!r.ok) throw new Error()
        const { remaining } = await r.json()
        if (disposed) return
        expires = now + remaining
        window.clearTimeout(deadline)
        deadline = window.setTimeout(exit, Math.max(0, expires - Date.now()))
      }).catch(() => { if (!disposed) exit() }).finally(() => { pending = false })
    }
    function restore(e: PageTransitionEvent) {
      if (e.persisted) window.location.reload()
    }
    check()
    const timer = window.setInterval(check, 15000)
    const events = ['keydown', 'pointerdown', 'visibilitychange']
    events.forEach(name => document.addEventListener(name, check))
    window.addEventListener('pageshow', restore)
    return () => {
      disposed = true
      window.clearTimeout(deadline)
      events.forEach(name => document.removeEventListener(name, check))
      window.removeEventListener('pageshow', restore)
      window.clearInterval(timer)
    }
  }, [ended])

  return ended ? null : <Walkthrough key={sample} roster={roster} restart={() => setSample(n => n + 1)} exit={exit} />
}

createRoot(document.getElementById('root')!).render(<VerifiedDemo />)
