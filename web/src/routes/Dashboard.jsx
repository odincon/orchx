import { useSummary, useTasks, useAlerts, useEvents, useProject } from '../hooks/orchxHooks'
import StatusChip from '../components/StatusChip'
import { formatTime } from '../utils'
import ViewHeader from '../components/ViewHeader'

export default function Dashboard() {
  const summary = useSummary()
  const tasks = useTasks()
  const alerts = useAlerts()
  const events = useEvents()
  const project = useProject()

  const blocked = tasks.filter(t => t.status === 'blocked')
  const review = tasks.filter(t => t.status === 'review')

  return (
    <div className="view">
      <ViewHeader title="dashboard" subtitle="health · pressure · last 12 events" />
      <div className="view__body">
        <div style={grid}>
          <Metric label="tasks total" value={summary.task_count || 0} />
          <Metric label="workers active" value={`${summary.active_workers || 0}/${summary.total_workers || 0}`} />
          <Metric label="in review" value={review.length} tone={review.length ? 'warn' : null} />
          <Metric label="blocked" value={blocked.length} tone={blocked.length ? 'block' : null} />
          <Metric label="workspace vcs" value={vcsLabel(project.vcs)} tone={project.vcs?.dirty ? 'warn' : null} />
          <Metric label="alerts" value={summary.alert_count || 0} tone={summary.alert_count ? 'block' : null} />
          <Metric label="health" value={summary.healthy ? 'OK' : 'DEGRADED'} tone={summary.healthy ? 'pass' : 'block'} />
        </div>

        <Section title="blocked / review queue">
          {blocked.length + review.length === 0 ? (
            <div className="empty"><span className="empty__title">no pressure</span><span>nothing blocked, nothing in review.</span></div>
          ) : (
            <ul style={list}>
              {[...review, ...blocked].slice(0, 8).map(t => (
                <li key={t.id} style={row}>
                  <StatusChip status={t.status} />
                  <span style={{ color: 'var(--fg-2)', minWidth: 80 }}>{t.id}</span>
                  <span style={{ flex: 1 }}>{t.title}</span>
                  <span style={{ color: 'var(--fg-2)' }}>{t.owner || '—'}</span>
                </li>
              ))}
            </ul>
          )}
        </Section>

        <Section title="alerts">
          {alerts.length === 0 ? (
            <div className="empty"><span>no alerts</span></div>
          ) : (
            <ul style={list}>
              {alerts.slice(0, 5).map((a, i) => (
                <li key={i} style={row}>
                  <StatusChip status="blocked" />
                  <span style={{ flex: 1 }}>{a.message || a.text || JSON.stringify(a)}</span>
                  <span style={{ color: 'var(--fg-2)' }}>{formatTime(a.at || a.timestamp)}</span>
                </li>
              ))}
            </ul>
          )}
        </Section>

        <Section title="recent events">
          {events.length === 0 ? (
            <div className="empty"><span>no events</span></div>
          ) : (
            <ul style={{ ...list, fontSize: 'var(--fs-xs)' }}>
              {events.slice(0, 12).map((e, i) => (
                <li key={i} style={row}>
                  <span style={{ color: 'var(--fg-2)', minWidth: 80 }}>{formatTime(e.at || e.timestamp)}</span>
                  <span style={{ color: 'var(--info)', minWidth: 100 }}>{e.kind || e.type || 'event'}</span>
                  <span style={{ flex: 1, color: 'var(--fg-1)' }}>{e.message || e.text || JSON.stringify(e).slice(0, 180)}</span>
                </li>
              ))}
            </ul>
          )}
        </Section>
      </div>
    </div>
  )
}

function vcsLabel(vcs) {
  if (!vcs) return '—'
  if (vcs.status === 'ok') {
    return vcs.dirty ? `${vcs.changed_count || 0} changed` : 'clean'
  }
  const sync = vcs.recent_sync_back
  if (sync?.changed_count) return `${sync.changed_count} synced`
  return 'no git'
}

function Metric({ label, value, tone }) {
  const color =
    tone === 'block' ? 'var(--block)' :
    tone === 'warn' ? 'var(--warn)' :
    tone === 'pass' ? 'var(--pass)' : 'var(--fg-0)'
  return (
    <div style={{
      border: 'var(--border-med)',
      padding: 'var(--sp-3)',
      background: 'var(--bg-1)',
      minWidth: 140,
    }}>
      <div style={{ fontSize: 'var(--fs-xs)', color: 'var(--fg-2)', textTransform: 'uppercase', letterSpacing: 1 }}>{label}</div>
      <div style={{ fontSize: 'var(--fs-2xl)', color, fontVariantNumeric: 'tabular-nums', marginTop: 4 }}>{value}</div>
    </div>
  )
}

function Section({ title, children }) {
  return (
    <section style={{ marginTop: 'var(--sp-5)' }}>
      <h3 style={{
        fontSize: 'var(--fs-sm)',
        color: 'var(--fg-2)',
        textTransform: 'uppercase',
        letterSpacing: 1,
        margin: '0 0 var(--sp-2)',
      }}>
        <span style={{ color: 'var(--fg-3)' }}>─── </span>{title}<span style={{ color: 'var(--fg-3)' }}> ───</span>
      </h3>
      {children}
    </section>
  )
}

const grid = {
  display: 'grid',
  gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))',
  gap: 'var(--sp-3)',
}
const list = { listStyle: 'none', margin: 0, padding: 0, display: 'flex', flexDirection: 'column', gap: 2 }
const row = {
  display: 'flex', alignItems: 'center', gap: 'var(--sp-3)',
  padding: '4px var(--sp-2)',
  borderBottom: '1px solid var(--border-0)',
  fontVariantNumeric: 'tabular-nums',
}
