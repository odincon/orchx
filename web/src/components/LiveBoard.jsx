import { formatTime, statusBadge } from '../utils'

/**
 * LiveBoard — right side of the Command Center.
 *
 * Shows a real-time "war room" view:
 *  - Agent grid (who is doing what)
 *  - Mini pipeline
 *  - Live event feed
 *  - Key metrics strip
 */

const ROLE_EMOJI = { architect: '🏗️', executor: '⚡', verifier: '✅' }
const ROLE_LABELS = { architect: '架构师', executor: '执行者', verifier: '验证者' }
const STATUS_LABELS = {
  idle: '待命', draft: '草案', ready: '就绪', claimed: '已认领',
  in_progress: '执行中', running: '执行中', review: '待审',
  verified: '已验证', merged: '已合并', blocked: '阻塞',
  failed: '失败', frozen: '冻结', rejected: '被拒',
  superseded: '已替代', skipped: '已跳过', changes_requested: '待修改',
  pending: '待定', queued: '排队',
}
const STATUS_COLOR = {
  idle: 'agent-idle', claimed: 'agent-busy', in_progress: 'agent-busy',
  running: 'agent-busy', review: 'agent-review', verified: 'agent-done',
  merged: 'agent-done', blocked: 'agent-alert', failed: 'agent-alert',
  frozen: 'agent-alert', rejected: 'agent-alert', changes_requested: 'agent-review',
}

const KIND_LABELS = {
  task: '任务', brief: '委派', worker: '执行者', dispatch: '调度',
  assistant: '助手', log: '日志', event: '事件', exec: '命令',
}

export default function LiveBoard({ snapshot }) {
  const { workers, tasks, events, alerts, summary, manager } = snapshot
  const plan = manager?.plan || []
  const brief = manager?.brief || {}

  return (
    <div className="live-board">
      {/* ── Metrics Strip ── */}
      <div className="lb-metrics">
        <MetricPill label="任务" value={summary.task_count || 0} sub={`${summary.status_counts?.in_progress || 0} 执行中`} />
        <MetricPill label="团队" value={summary.total_workers || workers.length} sub={`${summary.active_workers || 0} 活跃`} />
        <MetricPill label="待审" value={(summary.status_counts?.review || 0) + (summary.status_counts?.verified || 0)} />
        <MetricPill label="风险" value={summary.alert_count || 0} accent={!summary.healthy} />
      </div>

      {/* ── Agent Grid ── */}
      <div className="lb-section">
        <div className="lb-section-head">
          <h3>执行团队</h3>
          <span className="lb-section-sub">{workers.length} 人</span>
        </div>
        <div className="agent-grid">
          {workers.length === 0 ? (
            <div className="lb-empty">暂无执行者</div>
          ) : (
            workers.map((w, i) => (
              <AgentCard key={`${w.name}-${i}`} worker={w} />
            ))
          )}
        </div>
      </div>

      {/* ── Pipeline ── */}
      {plan.length > 0 && (
        <div className="lb-section">
          <div className="lb-section-head">
            <h3>执行流水线</h3>
            <span className={`lb-brief-badge ${statusBadge(brief.status || 'draft')}`}>
              {brief.status || 'draft'}
            </span>
          </div>
          <div className="lb-pipeline">
            {plan.map((stage, i) => {
              const done = ['verified', 'merged'].includes(stage.status)
              const active = stage.status === 'in_progress'
              return (
                <div className={`lb-pipe-stage${done ? ' done' : active ? ' active' : ''}`} key={i}>
                  <div className="lb-pipe-dot" />
                  <div className="lb-pipe-info">
                    <span className="lb-pipe-title">{stage.title}</span>
                    <span className="lb-pipe-summary">{stage.summary}</span>
                  </div>
                  {stage.progress > 0 && (
                    <div className="lb-pipe-pct">{stage.progress}%</div>
                  )}
                  {i < plan.length - 1 && <div className="lb-pipe-connector" />}
                </div>
              )
            })}
          </div>
        </div>
      )}

      {/* ── Tasks snapshot ── */}
      {tasks.length > 0 && (
        <div className="lb-section">
          <div className="lb-section-head">
            <h3>任务概览</h3>
            <span className="lb-section-sub">{tasks.length} 个任务</span>
          </div>
          <div className="lb-task-list">
            {tasks.slice(0, 8).map((t, i) => (
              <div className="lb-task-row" key={`${t.id}-${i}`}>
                <span className={`lb-task-pri ${t.priority}`}>{t.priority}</span>
                <span className="lb-task-title">{t.title}</span>
                <span className="lb-task-owner">{t.owner}</span>
                <span className={`badge badge-sm ${statusBadge(t.status)}`}>
                  {STATUS_LABELS[t.status] || t.status}
                </span>
              </div>
            ))}
            {tasks.length > 8 && (
              <div className="lb-task-more">还有 {tasks.length - 8} 个任务…</div>
            )}
          </div>
        </div>
      )}

      {/* ── Alerts ── */}
      {alerts.length > 0 && (
        <div className="lb-section lb-alerts">
          <div className="lb-section-head">
            <h3>⚠ 风险提醒</h3>
          </div>
          <div className="lb-alert-list">
            {alerts.slice(0, 3).map((a, i) => (
              <div className="lb-alert-item" key={i}>
                <span className={`lb-alert-dot ${a.level}`} />
                <span><strong>{a.title}</strong> — {a.message}</span>
              </div>
            ))}
          </div>
        </div>
      )}

      {/* ── Live Event Feed ── */}
      <div className="lb-section lb-events">
        <div className="lb-section-head">
          <h3>实时事件</h3>
          <span className="lb-section-sub">
            {events?.length || 0} 条
          </span>
        </div>
        <div className="lb-event-list">
          {(!events || events.length === 0) ? (
            <div className="lb-empty">暂无事件</div>
          ) : (
            events.slice(0, 12).map((e, i) => (
              <div className={`lb-event-item lb-event-${e.level || 'info'}`} key={i}>
                <span className="lb-event-time">{formatTime(e.timestamp)}</span>
                <span className="lb-event-kind">{KIND_LABELS[e.kind] || e.kind}</span>
                <span className="lb-event-msg">{e.message}</span>
              </div>
            ))
          )}
        </div>
      </div>
    </div>
  )
}

function MetricPill({ label, value, sub, accent }) {
  return (
    <div className={`lb-metric${accent ? ' lb-metric-accent' : ''}`}>
      <span className="lb-metric-val">{value}</span>
      <span className="lb-metric-label">{label}</span>
      {sub && <span className="lb-metric-sub">{sub}</span>}
    </div>
  )
}

function AgentCard({ worker: w }) {
  const emoji = ROLE_EMOJI[w.role] || '⚡'
  const roleLabel = ROLE_LABELS[w.role] || w.role || '执行者'
  const statusLabel = STATUS_LABELS[w.status] || w.status
  const colorCls = STATUS_COLOR[w.status] || 'agent-idle'

  return (
    <div className={`agent-card ${colorCls}`}>
      <div className="agent-card-top">
        <span className="agent-emoji">{emoji}</span>
        <span className="agent-name">{w.name}</span>
        <span className={`agent-status-dot ${colorCls}`} />
      </div>
      <div className="agent-card-body">
        <span className="agent-role">{roleLabel}</span>
        <span className="agent-status-text">{statusLabel}</span>
      </div>
      {w.task_id && w.task_id !== '—' && (
        <div className="agent-task">
          <span className="agent-task-label">任务:</span>
          <span className="agent-task-id">{w.task_id}</span>
        </div>
      )}
      {w.mailbox_count > 0 && (
        <div className="agent-mailbox">📬 {w.mailbox_count} 待处理</div>
      )}
    </div>
  )
}
