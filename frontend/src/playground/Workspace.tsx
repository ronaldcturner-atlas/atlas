import React, { useEffect, useRef, useState } from 'react'
import Sidebar from '../components/Sidebar'

export type SessionControls = { exit: () => void; restart: () => void }
type View = React.ComponentProps<typeof Sidebar>['activeView']

export function Dialog({ title, close, children }: {
  title: string; close: () => void; children: React.ReactNode
}) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current!
    dialog.showModal()
    return () => dialog.close()
  }, [])
  return <dialog className="shift-modal pg-modal" ref={ref} onCancel={close} aria-labelledby="pg-dialog-title">
    <div className="shift-modal-header">
      <h2 id="pg-dialog-title">{title}</h2>
      <button type="button" aria-label="Close" onClick={close}>×</button>
    </div>
    <div className="shift-modal-body">{children}</div>
  </dialog>
}

// The shared sidebar receives only in-memory handlers. No router, authenticated
// account, API client or saved view preference is mounted in this document.
export default function Workspace({ title, active, select, exit, restart, children, published, names }: SessionControls & {
  title: string; active: View; select: (view: View) => boolean; children: React.ReactNode
  published?: boolean; names: string[]
}) {
  const [userView, setUserView] = useState(!!published)
  const [notice, setNotice] = useState('')
  const [users, setUsers] = useState(false)
  const calendar = active === 'my-schedule'
  useEffect(() => { setUserView(!!published) }, [published])
  useEffect(() => {
    setNotice('')
    window.scrollTo(0, 0)
  }, [title, published])

  const topbar = <header className={calendar ? 'topbar topbar-compact' : 'topbar'}>
    {!calendar && <div className="topbar-spacer" />}
    <div className="topbar-actions">
      <span className="pg-status">Demo · {published ? 'Simulated publication' : 'Simulation'} · Schedule not saved</span>
      <button className="topbar-logout" onClick={restart}>Start over</button>
      {calendar && <div className="view-mode-toggle" role="group" aria-label="Interface view">
        <button className={!userView ? 'active' : ''} aria-pressed={!userView} onClick={() => setUserView(false)}>Scheduler view</button>
        <button className={userView ? 'active' : ''} aria-pressed={userView} onClick={() => setUserView(true)}>User view</button>
      </div>}
      <span className="pg-name">Avery Morgan</span>
      <button className="topbar-logout" onClick={exit}>Exit</button>
    </div>
  </header>
  return <div className="app-root schedule-light-theme pg-workspace">
    <Sidebar activeView={active} userView={calendar && userView} persistCollapse={false}
      canManageOrganization canViewRoles canManageShiftTemplates canManageFacilities canManageContracts canManageOrgSetup={false}
      onSelectView={view => {
        setNotice('')
        if (view === 'physicians' && names.length) setUsers(true)
        else if (!select(view)) setNotice('This page is outside the guided simulation. Continue with the current step or start over.')
      }} />
    <div className="main-area">
      {!calendar && topbar}
      <main className={calendar ? 'content schedule-page-content' : 'content'}>
        {calendar
          ? <div className="schedule-page-heading"><h1 className="page-title">{title}</h1>{topbar}</div>
          : <h1 className="page-title">{title}</h1>}
        {notice && <div role="status" className="pg-guide">{notice}<button onClick={() => setNotice('')}>Dismiss</button></div>}
        {children}
      </main>
    </div>
    {users && <Dialog title="Users" close={() => setUsers(false)}>
      <span>North Coast / Physician · Fictional roster</span>
      {[...names].sort().map(name => <strong key={name}>{name === 'Morgan' ? 'Avery Morgan (you)' : name}</strong>)}
    </Dialog>}
  </div>
}
