import { useState } from 'react'
import { useParams, Link } from 'react-router-dom'
import { useTasks, useActions } from '../hooks/orchxHooks'
import ViewHeader from '../components/ViewHeader'
import StatusChip from '../components/StatusChip'
import { formatTime } from '../utils'

export default function TaskDetail() {
  const { id } = useParams()
  const tasks = useTasks()
  const { mutateTask } = useActions()
  const task = tasks.find(t => t.id === id)

  const [busy, setBusy] = useState(null)
  const [err, setErr] = useState(null)

  const run = async (action, promptArgs) => {
    setErr(null)
    const payload = {}
    if (promptArgs?.owner) {
      const owner = window.prompt(`new owner for ${id}`, task?.owner || '')
      if (!owner) return
      payload.owner = owner.trim()
    }
    if (promptArgs?.reason) {
      const reason = window.prompt(`reason (${action})`, '')
      if (reason == null) return
      payload.reason = reason.trim()
    }
    setBusy(action)
    try {
      await mutateTask(id, action, payload)
    } catch (e) {
      setErr(e.message || String(e))
    } finally {
      setBusy(null)
    }
  }

  if (!task) {
    return (
      <div className="view">
        <ViewHeader title={`task · ${id}`} subtitle="not found" />
        <div className="view__body">
          <div className="empty">
            <span className="empty__title">task not found</span>
            <span>it may have been removed from state/tasks.json.</span>
            <Link to="/debug/tasks" style={{ color: 'var(--accent)' }}>← back to tasks</Link>
          </div>
        </div>
      </div>
    )
  }

  const evidence = task.evidence || null
  const hasEvidence = evidence && Object.keys(evidence).length > 0

  return (
    <div className="view">
      <ViewHeader
        title={`task · ${task.id}`}
        subtitle={task.title}
        actions={
          <>
            <StatusChip status={task.status} />
            <StatusChip status={task.verify_status || 'unverified'} />
          </>
        }
      />
      <div className="view__body">
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 'var(--sp-4)' }}>
          {/* Meta */}
          <Block title="meta">
            <KV k="owner" v={task.owner || '—'} />
            <KV k="priority" v={task.priority ?? '—'} />
            <KV k="updated" v={formatTime(task.updated_at)} />
            <KV k="created" v={formatTime(task.created_at)} />
            <KV k="sprint" v={task.sprint ?? '—'} />
            <KV
              k="patch_shape"
              v={task.patch_shape ? `${task.patch_shape.status || '—'} C${task.patch_shape.critical_count || 0}/W${task.patch_shape.warning_count || 0}` : '—'}
            />
          </Block>

          {/* Scopes */}
          <Block title="scopes & contract">
            <KV k="write_scope" v={arr(task.write_scope)} multiline />
            <KV k="read_scope"  v={arr(task.read_scope)}  multiline />
            <KV k="depends_on"  v={arr(task.depends_on)}  multiline />
            <KV k="acceptance"  v={arr(task.acceptance)}  multiline />
            <KV k="risk"        v={task.risk || '—'} multiline />
          </Block>
        </div>

        {/* Evidence */}
        <Block title="evidence (supervisor verifies THIS, not self-reports)" style={{ marginTop: 'var(--sp-4)' }}>
          {task.patch_shape?.top_findings?.length > 0 && (
            <div style={{ marginBottom: 'var(--sp-3)' }}>
              <div style={{ color: 'var(--warn)', fontSize: 'var(--fs-xs)', marginBottom: 4 }}>
                patch-shape findings:
              </div>
              <pre style={pre}>{JSON.stringify(task.patch_shape.top_findings, null, 2)}</pre>
            </div>
          )}
          {!hasEvidence && task.verify_status !== 'verified' && (
            <div style={{
              padding: 'var(--sp-3)',
              border: '1px solid var(--block)',
              color: 'var(--block)',
              background: 'var(--block-bg)',
              fontWeight: 600,
            }}>
              [NO EVIDENCE] verify_status = {task.verify_status || 'unverified'} — DO NOT MERGE
            </div>
          )}
          {hasEvidence ? (
            <pre style={pre}>{JSON.stringify(evidence, null, 2)}</pre>
          ) : task.notes ? (
            <div>
              <div style={{ color: 'var(--warn)', fontSize: 'var(--fs-xs)', marginBottom: 4 }}>
                self-report only (treat as claim, not proof):
              </div>
              <pre style={pre}>{task.notes}</pre>
            </div>
          ) : (
            <div className="empty"><span>no evidence recorded.</span></div>
          )}
        </Block>

        {/* Raw */}
        <Block title="raw record" style={{ marginTop: 'var(--sp-4)' }}>
          <pre style={{ ...pre, fontSize: 'var(--fs-xs)', color: 'var(--fg-2)' }}>
            {JSON.stringify(task, null, 2)}
          </pre>
        </Block>

        <div style={{
          marginTop: 'var(--sp-4)',
          display: 'flex',
          flexWrap: 'wrap',
          gap: 'var(--sp-2)',
          alignItems: 'center',
        }}>
          <span style={{ color: 'var(--fg-3)', fontSize: 'var(--fs-xs)', marginRight: 'var(--sp-2)' }}>
            # actions:
          </span>
          <ActionBtn label="claim"    action="claim"    onRun={run} busy={busy} promptArgs={{ owner: true }} />
          <ActionBtn label="approve"  action="approve"  onRun={run} busy={busy} tone="pass" />
          <ActionBtn label="request changes" action="request_changes" onRun={run} busy={busy} promptArgs={{ reason: true }} />
          {task.status === 'verified' && (
            <ActionBtn label="merge" action="merge" onRun={run} busy={busy} tone="pass" />
          )}
          <ActionBtn label="reject"   action="reject"   onRun={run} busy={busy} tone="block" promptArgs={{ reason: true }} />
          <ActionBtn label="reassign" action="reassign" onRun={run} busy={busy} promptArgs={{ owner: true }} />
          <ActionBtn label="block"    action="block"    onRun={run} busy={busy} tone="block" promptArgs={{ reason: true }} />
          <ActionBtn label="unblock"  action="unblock"  onRun={run} busy={busy} />
          {err && (
            <span style={{ marginLeft: 'auto', color: 'var(--block)', fontSize: 'var(--fs-xs)' }}>
              ! {err}
            </span>
          )}
        </div>
      </div>
    </div>
  )
}

function ActionBtn({ label, action, onRun, busy, tone, promptArgs }) {
  const isBusy = busy === action
  const color =
    tone === 'pass' ? 'var(--pass)' :
    tone === 'block' ? 'var(--block)' : 'var(--fg-0)'
  return (
    <button
      disabled={!!busy}
      onClick={() => onRun(action, promptArgs)}
      style={{
        color: isBusy ? 'var(--fg-3)' : color,
        borderColor: tone === 'pass' ? 'var(--pass)' : tone === 'block' ? 'var(--block)' : 'var(--border-1)',
        padding: '4px 12px',
        fontSize: 'var(--fs-xs)',
        textTransform: 'uppercase',
        letterSpacing: 1,
        opacity: busy && !isBusy ? 0.4 : 1,
        cursor: busy ? 'wait' : 'pointer',
      }}
    >
      {isBusy ? '...' : label}
    </button>
  )
}

function Block({ title, children, style }) {
  return (
    <section style={{ border: 'var(--border-med)', background: 'var(--bg-1)', ...style }}>
      <div style={{
        padding: '6px var(--sp-3)',
        borderBottom: 'var(--border-thin)',
        color: 'var(--fg-2)',
        fontSize: 'var(--fs-xs)',
        textTransform: 'uppercase',
        letterSpacing: 1,
      }}>
        {title}
      </div>
      <div style={{ padding: 'var(--sp-3)' }}>{children}</div>
    </section>
  )
}

function KV({ k, v, multiline }) {
  return (
    <div style={{
      display: 'grid',
      gridTemplateColumns: multiline ? '120px 1fr' : '120px 1fr',
      gap: 'var(--sp-2)',
      fontSize: 'var(--fs-sm)',
      padding: '3px 0',
      alignItems: multiline ? 'start' : 'center',
    }}>
      <span style={{ color: 'var(--fg-2)' }}>{k}</span>
      <span style={{
        color: 'var(--fg-0)',
        whiteSpace: multiline ? 'pre-wrap' : 'nowrap',
        overflow: 'hidden',
        textOverflow: 'ellipsis',
      }}>
        {v}
      </span>
    </div>
  )
}

function arr(v) {
  if (!v) return '—'
  if (Array.isArray(v)) return v.length ? v.join('\n') : '—'
  return String(v)
}

const pre = {
  margin: 0,
  padding: 'var(--sp-3)',
  background: 'var(--bg-inset)',
  border: 'var(--border-thin)',
  fontSize: 'var(--fs-sm)',
  whiteSpace: 'pre-wrap',
  wordBreak: 'break-all',
  maxHeight: 400,
  overflow: 'auto',
}
