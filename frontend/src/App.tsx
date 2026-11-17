import React from 'react'
import { BrowserRouter } from 'react-router-dom'
import { AuthProvider } from './contexts/AuthContext'
import { ProtectedRoute } from './contexts/ProtectedRoute'
import Dashboard from './components/Dashboard'
import ChangePassword from './components/ChangePassword'
import NotificationsView from './components/NotificationsView'
import CalendarSyncView from './components/CalendarSyncView'
import MobileNavigationPreview from './components/MobileNavigationPreview'
import ScheduleBlocksView from './components/ScheduleBlocksView'
import ScheduleBlockApprovalsView from './components/ScheduleBlockApprovalsView'
import { useAuth } from './contexts/AuthContext'
import { useLocation, useNavigate } from 'react-router-dom'

const MOBILE_APPLICATION_QUERY = '(max-width: 820px), (display-mode: standalone)'

function useMobileApplication() {
  const [isMobileApplication, setIsMobileApplication] = React.useState(() => window.matchMedia(MOBILE_APPLICATION_QUERY).matches)

  React.useEffect(() => {
    const mediaQuery = window.matchMedia(MOBILE_APPLICATION_QUERY)
    const updateApplication = () => setIsMobileApplication(mediaQuery.matches)
    updateApplication()
    mediaQuery.addEventListener('change', updateApplication)
    return () => mediaQuery.removeEventListener('change', updateApplication)
  }, [])

  return isMobileApplication
}

function AuthenticatedApplication() {
  const { user } = useAuth()
  const location = useLocation()
  const navigate = useNavigate()
  const isMobileApplication = useMobileApplication()
  const requestMatch = location.pathname.match(/^\/schedule-blocks\/(\d+)\/requests$/)
  const approvalMatch = location.pathname.match(/^\/schedule-blocks\/(\d+)\/approvals$/)
  if (user?.must_change_password) return <ChangePassword required />
  if (location.pathname === '/notifications' && isMobileApplication) return <main style={{ padding: 16 }}><a href="/">Back to schedule</a><h1>Notifications</h1><NotificationsView /></main>
  if (location.pathname === '/calendar-sync' && isMobileApplication) return <main style={{ padding: 16 }}><a href="/">Back to schedule</a><h1>Calendar Sync</h1><CalendarSyncView /></main>
  if (requestMatch && isMobileApplication) return <main><ScheduleBlocksView requestUserView requestBlockId={Number(requestMatch[1])} onOpenRequests={(id) => navigate(`/schedule-blocks/${id}/requests`)} onCloseRequests={() => navigate('/')} /></main>
  if (approvalMatch && isMobileApplication) return <main style={{ padding: 16 }}><a href="/">Back to schedule</a><h1>Trade &amp; pickup approvals</h1><ScheduleBlockApprovalsView blockId={Number(approvalMatch[1])} /></main>
  if (location.pathname === '/mobile-preview' || isMobileApplication) return <MobileNavigationPreview />
  return <Dashboard />
}

export default function App() {
  return (
    <BrowserRouter>
      <AuthProvider>
        <ProtectedRoute>
          <AuthenticatedApplication />
        </ProtectedRoute>
      </AuthProvider>
    </BrowserRouter>
  )
}

