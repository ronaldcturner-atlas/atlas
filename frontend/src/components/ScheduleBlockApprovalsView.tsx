import React, { useCallback, useEffect, useRef, useState } from 'react'
import { API_BASE } from '../api'

type AssignmentSummary = {
  id: number
  physician_name: string
  date: string
  facility: string
  shift?: string
  start_time: string
  end_time: string
}

type Approval = {
  id: number
  trade_type: 'PICKUP' | 'TRADE'
  note: string
  requester_name: string
  recipient_name: string | null
  offered_assignment: AssignmentSummary | null
  requested_assignment: AssignmentSummary | null
  open_shift: AssignmentSummary | null
  can_review: boolean
}

type ScheduleBlockApprovalsViewProps = {
  blockId: number
  onChanged?: (pendingCount: number) => void
}

function shiftLabel(assignment: AssignmentSummary | null) {
  if (!assignment) return 'Shift details unavailable'
  return [assignment.date, assignment.facility, assignment.shift, assignment.physician_name]
    .filter(Boolean)
    .join(' · ')
}

export default function ScheduleBlockApprovalsView({ blockId, onChanged }: ScheduleBlockApprovalsViewProps) {
  const onChangedRef = useRef(onChanged)
  onChangedRef.current = onChanged
  const currentBlock = useRef(blockId)
  currentBlock.current = blockId
  const linkedTradeId = Number(new URLSearchParams(window.location.search).get('trade_id'))
  const [approvals, setApprovals] = useState<Approval[]>([])
  const [isLoading, setIsLoading] = useState(true)
  const [actingId, setActingId] = useState<number | null>(null)
  const [error, setError] = useState<string | null>(null)

  const loadApprovals = useCallback(async () => {
    try {
      // Keep the current list visible while refreshing decisions.
      setError(null)
      const response = await fetch(`${API_BASE}/schedule-blocks/${blockId}/approvals/`, {
        credentials: 'include',
        cache: 'no-store',
      })
      const data = await response.json().catch(() => ({}))
      if (!response.ok) throw new Error(data.detail ?? 'Unable to load approvals.')
      if (currentBlock.current !== blockId) return
      setApprovals(data.approvals ?? [])
      onChangedRef.current?.((data.approvals ?? []).length)
    } catch (loadError) {
      if (currentBlock.current !== blockId) return
      setError(loadError instanceof Error ? loadError.message : 'Unable to load approvals.')
    } finally {
      if (currentBlock.current === blockId) setIsLoading(false)
    }
  }, [blockId])

  useEffect(() => {
    setIsLoading(true)
    setApprovals([])
    void loadApprovals()
    const timer = window.setInterval(() => void loadApprovals(), 30_000)
    return () => window.clearInterval(timer)
  }, [loadApprovals])

  useEffect(() => {
    if (!isLoading && linkedTradeId) document.getElementById(`approval-${linkedTradeId}`)?.scrollIntoView({ block: 'center' })
  }, [isLoading, linkedTradeId])

  const decide = async (approval: Approval, action: 'approve' | 'reject', force = false) => {
    try {
      setActingId(approval.id)
      setError(null)
      const response = await fetch(`${API_BASE}/shift-trades/${approval.id}/${action}/`, {
        method: 'POST',
        credentials: 'include',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(force ? { force: true } : {}),
      })
      const data = await response.json().catch(() => ({}))
      if (
        response.status === 409
        && data.requires_confirmation
        && !force
        && window.confirm(data.detail ?? 'This approval creates a schedule conflict. Proceed anyway?')
      ) {
        await decide(approval, action, true)
        return
      }
      if (!response.ok) throw new Error(data.detail ?? `Unable to ${action} this request.`)
      await loadApprovals()
    } catch (actionError) {
      setError(actionError instanceof Error ? actionError.message : `Unable to ${action} this request.`)
    } finally {
      setActingId(null)
    }
  }

  if (isLoading) return <div className="empty-state">Loading approvals...</div>

  return (
    <div className="schedule-block-approvals">
      {error && <div className="facilities-error">{error}</div>}
      {!approvals.length && <div className="empty-state">No requests are awaiting your approval in this Schedule Block.</div>}
      {approvals.map((approval) => {
        const requestedShift = approval.open_shift ?? approval.offered_assignment
        return (
          <article className={`schedule-block-approval-card${linkedTradeId === approval.id ? ' notification-linked-request' : ''}`} id={`approval-${approval.id}`} key={approval.id}>
            <div className="schedule-block-approval-summary">
              <strong>{approval.trade_type === 'PICKUP' ? 'Pickup request' : 'Trade request'}</strong>
              <span><b>{approval.requester_name}</b> requests {shiftLabel(requestedShift)}</span>
              {approval.requested_assignment && <span>Offers {shiftLabel(approval.requested_assignment)}</span>}
              {approval.note && <span className="trade-request-note">{approval.note}</span>}
            </div>
            <div className="schedule-block-approval-actions">
              <button type="button" disabled={actingId === approval.id} onClick={() => void decide(approval, 'approve')}>Approve</button>
              <button type="button" className="secondary" disabled={actingId === approval.id} onClick={() => void decide(approval, 'reject')}>Deny</button>
            </div>
          </article>
        )
      })}
    </div>
  )
}
