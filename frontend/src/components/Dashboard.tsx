import React from 'react'
import { useLocation, useNavigate } from 'react-router-dom'
import Sidebar from './Sidebar'
import Topbar from './Topbar'
import Calendar from './Calendar'
import ShiftsView from './ShiftsView'
import ScheduleBuildWorkspace from './ScheduleBuildWorkspace'
import ScheduleBlocksView from './ScheduleBlocksView'
import ScheduleBlockUsersView from './ScheduleBlockUsersView'
import ScheduleVersionViolationReport from './ScheduleVersionViolationReport'
import ContractsView from './ContractsView'
import FacilitiesView from './FacilitiesView'
import PhysiciansView from './PhysiciansView'
import StatsView from './StatsView'
import OrganizationView from './OrganizationView'
import RolesView from './RolesView'
import UserDirectoryView from './UserDirectoryView'
import NotificationsView from './NotificationsView'
import CalendarSyncView from './CalendarSyncView'
import OrgSetupView from './OrgSetupView'
import { useAuth } from '../contexts/AuthContext'

type AppView = 'my-schedule' | 'stats' | 'shift-builder' | 'schedule-blocks' | 'contracts' | 'facilities' | 'physicians' | 'roles' | 'organization' | 'notifications' | 'calendar-sync' | 'org-setup'

const VIEW_PATHS: Record<AppView, string> = {
  'my-schedule': '/',
  stats: '/stats',
  'shift-builder': '/shift-builder',
  'schedule-blocks': '/schedule-blocks',
  contracts: '/contracts',
  facilities: '/facilities',
  physicians: '/physicians',
  roles: '/roles',
  organization: '/organization',
  notifications: '/notifications',
  'calendar-sync': '/calendar-sync',
  'org-setup': '/support/org-setup',
}

function viewFromPath(pathname: string): AppView | null {
  if (pathname === '/notifications') return 'notifications'
  if (pathname === '/calendar-sync') return 'calendar-sync'
  if (pathname === '/support/org-setup' || pathname === '/support/user-onboarding') return 'org-setup'
  if (pathname === '/') {
    return 'my-schedule'
  }
  if (pathname === '/shift-builder') {
    return 'shift-builder'
  }
  if (pathname === '/stats') {
    return 'stats'
  }
  if (
    pathname === '/schedule-blocks'
    || /^\/schedule-blocks\/\d+\/requests$/.test(pathname)
    || /^\/schedule-blocks\/\d+\/approvals$/.test(pathname)
    || /^\/schedule-blocks\/\d+\/users$/.test(pathname)
    || /^\/schedule-blocks\/\d+\/build$/.test(pathname)
    || /^\/schedule-versions\/\d+\/violations$/.test(pathname)
  ) {
    return 'schedule-blocks'
  }
  if (pathname === '/contracts') {
    return 'contracts'
  }
  if (pathname === '/facilities') {
    return 'facilities'
  }
  if (pathname === '/physicians') {
    return 'physicians'
  }
  if (pathname === '/roles') {
    return 'roles'
  }
  if (pathname === '/organization') {
    return 'organization'
  }
  return null
}

export default function Dashboard() {
  const { user } = useAuth()
  const location = useLocation()
  const navigate = useNavigate()
  const activeView = viewFromPath(location.pathname) ?? 'my-schedule'
  const requestBuilderMatch = location.pathname.match(/^\/schedule-blocks\/(\d+)\/requests$/)
  const requestBlockId = requestBuilderMatch ? Number(requestBuilderMatch[1]) : null
  const approvalMatch = location.pathname.match(/^\/schedule-blocks\/(\d+)\/approvals$/)
  const approvalBlockId = approvalMatch ? Number(approvalMatch[1]) : null
  const buildWorkspaceMatch = location.pathname.match(/^\/schedule-blocks\/(\d+)\/build$/)
  const buildBlockId = buildWorkspaceMatch ? Number(buildWorkspaceMatch[1]) : null
  const blockUsersMatch = location.pathname.match(/^\/schedule-blocks\/(\d+)\/users$/)
  const blockUsersId = blockUsersMatch ? Number(blockUsersMatch[1]) : null
  const blockUsersSearch = new URLSearchParams(location.search)
  const blockUsersWorkloadVersionId = blockUsersSearch.get('workload_version_id')
  const blockUsersOptimizerRunId = blockUsersSearch.get('optimizer_run_id')
  const blockUsersReturnPath = blockUsersId !== null && blockUsersWorkloadVersionId
    ? `/schedule-blocks/${blockUsersId}/build${blockUsersOptimizerRunId ? `?optimizer_run_id=${encodeURIComponent(blockUsersOptimizerRunId)}` : ''}`
    : '/schedule-blocks'
  const violationReportMatch = location.pathname.match(/^\/schedule-versions\/(\d+)\/violations$/)
  const violationVersionId = violationReportMatch ? Number(violationReportMatch[1]) : null
  const [facilitiesRefreshToken, setFacilitiesRefreshToken] = React.useState(0)
  const [shiftsRefreshToken, setShiftsRefreshToken] = React.useState(0)
  const canManageSchedules = Boolean(user?.can_manage_schedules)
  const canManageShiftTemplates = Boolean(user?.is_org_admin || user?.permissions.includes('manage_shift_templates'))
  const canManageFacilities = Boolean(user?.is_org_admin || user?.permissions.includes('manage_regional_facilities'))
  const canManageContracts = Boolean(user?.is_org_admin || user?.permissions.includes('manage_build_workspace'))
  const [userView, setUserView] = React.useState(() => {
    try {
      return window.localStorage.getItem('atlas-interface-view') === 'user'
    } catch {
      return false
    }
  })
  const effectiveUserView = !canManageSchedules || userView

  const changeUserView = React.useCallback((nextUserView: boolean) => {
    setUserView(nextUserView)
    try {
      window.localStorage.setItem('atlas-interface-view', nextUserView ? 'user' : 'scheduler')
    } catch {
      // The selected view still works for this session without browser storage.
    }
  }, [])

  const pageTitle =
    blockUsersId !== null
      ? 'Schedule Block Users'
      : buildBlockId !== null
      ? 'Schedule Build Workspace'
      : violationVersionId !== null
      ? 'Optimizer Violation Report'
      : requestBlockId !== null
      ? 'Request Builder'
      : approvalBlockId !== null
      ? 'Schedule Block Approvals'
      : activeView === 'my-schedule'
      ? 'Schedule'
      : activeView === 'notifications'
      ? 'Notifications'
      : activeView === 'calendar-sync'
      ? 'Calendar Sync'
      : activeView === 'org-setup'
      ? 'ATLAS Support · Org Setup'
      : activeView === 'stats'
      ? 'Stats'
        : activeView === 'shift-builder'
          ? 'Shift Builder'
        : activeView === 'schedule-blocks'
          ? 'Schedule Blocks'
        : activeView === 'contracts'
          ? 'Contracts'
        : activeView === 'facilities'
          ? 'Facilities'
        : activeView === 'physicians'
          ? 'Users'
        : activeView === 'roles'
          ? 'Roles'
          : 'Organization'

  React.useEffect(() => {
    if (viewFromPath(location.pathname) === null) {
      navigate('/', { replace: true })
      return
    }
    const schedulerOnlyView = ['shift-builder', 'contracts', 'facilities', 'roles', 'organization', 'org-setup'].includes(activeView)
    if (effectiveUserView && (schedulerOnlyView || violationVersionId !== null || blockUsersId !== null)) {
      navigate('/', { replace: true })
      return
    }
    if (
      (!canManageShiftTemplates && activeView === 'shift-builder')
      || (!canManageFacilities && activeView === 'facilities')
      || (!canManageContracts && activeView === 'contracts')
      || (!user?.can_manage_org_setup && activeView === 'org-setup')
    ) {
      navigate('/', { replace: true })
    }
  }, [activeView, blockUsersId, buildBlockId, canManageContracts, canManageFacilities, canManageShiftTemplates, effectiveUserView, location.pathname, navigate, user?.can_manage_org_setup, violationVersionId])

  const handleFacilitiesChanged = React.useCallback(() => {
    setFacilitiesRefreshToken((current) => current + 1)
  }, [])

  return (
    <div className="app-root schedule-light-theme">
      <Sidebar
        activeView={activeView}
        onSelectView={(view) => navigate(VIEW_PATHS[view])}
        userView={effectiveUserView}
        canManageOrganization={Boolean(user?.is_org_admin)}
        canViewRoles={Boolean(user?.is_org_admin || user?.permissions.includes('view_roles'))}
        canManageShiftTemplates={canManageShiftTemplates}
        canManageFacilities={canManageFacilities}
        canManageContracts={canManageContracts}
        canManageOrgSetup={Boolean(user?.can_manage_org_setup)}
      />
      <div className="main-area">
        {activeView !== 'my-schedule' && (
          <Topbar
            canSwitchView={canManageSchedules}
            userView={effectiveUserView}
            onUserViewChange={changeUserView}
          />
        )}
        <main className={`content${activeView === 'my-schedule' ? ' schedule-page-content' : ''}`}>
          {activeView === 'my-schedule' ? (
            <div className="schedule-page-heading">
              <h1 className="page-title">{pageTitle}</h1>
              <Topbar
                compact
                canSwitchView={canManageSchedules}
                userView={effectiveUserView}
                onUserViewChange={changeUserView}
              />
            </div>
          ) : (
            <h1 className="page-title">{pageTitle}</h1>
          )}
          {activeView === 'my-schedule' && <Calendar shiftsRefreshToken={shiftsRefreshToken} forceUserView={effectiveUserView} />}
          {activeView === 'notifications' && <NotificationsView />}
          {activeView === 'calendar-sync' && <CalendarSyncView />}
          {!effectiveUserView && activeView === 'org-setup' && user?.can_manage_org_setup && <OrgSetupView />}
          {activeView === 'stats' && <StatsView limitedToHours={effectiveUserView} />}
          {!effectiveUserView && canManageShiftTemplates && activeView === 'shift-builder' && <ShiftsView />}
          {!effectiveUserView && activeView === 'schedule-blocks' && violationVersionId !== null && (
            <ScheduleVersionViolationReport versionId={violationVersionId} />
          )}
          {!effectiveUserView && activeView === 'schedule-blocks' && violationVersionId === null && blockUsersId !== null && (
            <ScheduleBlockUsersView
              blockId={blockUsersId}
              onBack={() => navigate(blockUsersReturnPath)}
              backLabel={blockUsersWorkloadVersionId ? 'Back to Schedule Build Workspace' : 'Back to Schedule Blocks'}
            />
          )}
          {activeView === 'schedule-blocks' && violationVersionId === null && blockUsersId === null && buildBlockId !== null && (
            <ScheduleBuildWorkspace
              blockId={buildBlockId}
              onBack={() => navigate('/schedule-blocks')}
            />
          )}
          {activeView === 'schedule-blocks' && violationVersionId === null && blockUsersId === null && buildBlockId === null && (
            <ScheduleBlocksView
              requestUserView={effectiveUserView}
              previewPhysicianId={effectiveUserView ? user?.physician_id ?? null : null}
              requestBlockId={requestBlockId}
              approvalBlockId={approvalBlockId}
              onOpenRequests={(blockId) => navigate(`/schedule-blocks/${blockId}/requests`)}
              onCloseRequests={() => navigate('/schedule-blocks')}
              onOpenApprovals={(blockId) => navigate(`/schedule-blocks/${blockId}/approvals`)}
              onCloseApprovals={() => navigate('/schedule-blocks')}
              onOpenBuild={(blockId) => navigate(`/schedule-blocks/${blockId}/build`)}
              onOpenUsers={(blockId) => navigate(`/schedule-blocks/${blockId}/users`)}
            />
          )}
          {!effectiveUserView && canManageContracts && activeView === 'contracts' && <ContractsView />}
          {!effectiveUserView && canManageFacilities && activeView === 'facilities' && (
            <FacilitiesView onFacilitiesChanged={handleFacilitiesChanged} />
          )}
          {activeView === 'physicians' && (effectiveUserView ? <UserDirectoryView /> : <PhysiciansView />)}
          {!effectiveUserView && activeView === 'roles' && (user?.is_org_admin || user?.permissions.includes('view_roles')) && <RolesView />}
          {!effectiveUserView && activeView === 'organization' && user?.is_org_admin && <OrganizationView />}
        </main>
      </div>
    </div>
  )
}
