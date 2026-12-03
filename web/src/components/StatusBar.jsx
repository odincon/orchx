import { useConnection, useProject, useSummary, useSnapshot } from '../hooks/orchxHooks'
import { formatTime } from '../utils'

export default function StatusBar() {
  const { connState, refresh } = useConnection()
  const project = useProject()
  const summary = useSummary()
  const snapshot = useSnapshot()

  const profile = project.profile || {}

  const connLabel =
    connState === 'live' ? 'LIVE' :
    connState === 'polling' ? 'POLL' :
    connState === 'error' ? 'DOWN' : 'CONN'

  const tasksOpen = (summary.task_count || 0) - (summary.verify_counts?.verified || 0)

  return (
    <div className="statusbar">
      <div className="statusbar__cell" title="connection">
        <span className={`statusbar__dot ${connState}`} />
        <span>{connLabel}</span>
      </div>
      <div className="statusbar__cell statusbar__cell--dim" title="profile">
        profile: {profile.name || '—'}
      </div>
      <div className="statusbar__cell statusbar__cell--dim" title="sprint">
        sprint: {profile.active_sprint ?? '—'}
      </div>
      <div className="statusbar__cell" title="workers">
        workers: {summary.active_workers || 0}/{summary.total_workers || 0}
      </div>
      <div className="statusbar__cell" title="tasks open">
        tasks: {tasksOpen}/{summary.task_count || 0}
      </div>
      <div
        className="statusbar__cell"
        title="alerts"
        style={{ color: summary.alert_count ? 'var(--block)' : undefined }}
      >
        alerts: {summary.alert_count || 0}
      </div>
      <div className="statusbar__cell statusbar__cell--dim" title="last tick">
        <span>tick {formatTime(snapshot.generated_at) || '--'}</span>
        {connState === 'error' && (
          <button
            onClick={refresh}
            style={{
              marginLeft: 8, padding: '0 6px', fontSize: 10,
              borderColor: 'var(--block)', color: 'var(--block)',
            }}
          >
            retry
          </button>
        )}
      </div>
    </div>
  )
}
