import { useState, useEffect } from 'react'
import { Link } from 'react-router-dom'
import ViewHeader from '../components/ViewHeader'
import StatusChip from '../components/StatusChip'
import { useWorkers, useActions } from '../hooks/orchxHooks'
import { formatTime } from '../utils'

export default function Workers() {
  const workers = useWorkers()
  const { addWorker, removeWorker } = useActions()

  const [selected, setSelected] = useState(null)
  const [newName, setNewName] = useState('')
  const [newRole, setNewRole] = useState('executor')
  const [addErr, setAddErr] = useState(null)
  const [adding, setAdding] = useState(false)

  // keep selection alive across snapshots if the worker still exists
  useEffect(() => {
    if (selected && !workers.find(w => w.name === selected)) {
      setSelected(null)
    }
  }, [workers, selected])

  const onAdd = async (e) => {
    e.preventDefault()
    setAddErr(null)
    if (!newName.trim()) return
    setAdding(true)
    try {
      await addWorker(newName.trim(), newRole.trim() || 'executor')
      setNewName('')
    } catch (err) {
      setAddErr(err.message || String(err))
    } finally {
      setAdding(false)
    }
  }

  const onRemove = async (name) => {
    if (!window.confirm(`remove worker '${name}'?`)) return
    try {
      await removeWorker(name)
      if (selected === name) setSelected(null)
    } catch (err) {
      setAddErr(err.message || String(err))
    }
  }

  return (
    <div className="view">
      <ViewHeader title="workers" subtitle={`${workers.length} total`} />
      <div className="view__body">
        <div style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 'var(--sp-2)' }}>
          <Link to="/debug/workers/audit" style={btn}>open audit</Link>
        </div>
        <form onSubmit={onAdd} style={formBar}>
          <input
            value={newName}
            onChange={e => setNewName(e.target.value)}
            placeholder="name"
            style={inp}
          />
          <input
            value={newRole}
            onChange={e => setNewRole(e.target.value)}
            placeholder="role"
            style={{ ...inp, maxWidth: 140 }}
          />
          <button type="submit" disabled={adding || !newName.trim()} style={btn}>
            {adding ? '...' : 'add'}
          </button>
          {addErr && <span style={{ color: 'var(--block)', fontSize: 'var(--fs-xs)' }}>! {addErr}</span>}
        </form>

        {workers.length === 0 ? (
          <div className="empty"><span>no workers registered</span></div>
        ) : (
          <div style={{
            display: 'grid',
            gridTemplateColumns: selected ? '1fr 1fr' : '1fr',
            gap: 'var(--sp-3)',
          }}>
            <div style={{
              display: 'grid',
              gridTemplateColumns: selected
                ? 'repeat(auto-fill, minmax(220px, 1fr))'
                : 'repeat(auto-fill, minmax(260px, 1fr))',
              gap: 'var(--sp-3)',
              alignContent: 'start',
            }}>
              {workers.map(w => (
                <WorkerCard
                  key={w.name}
                  w={w}
                  active={selected === w.name}
                  onSelect={() => setSelected(w.name === selected ? null : w.name)}
                  onRemove={() => onRemove(w.name)}
                />
              ))}
            </div>

            {selected && (
              <WorkerDetail
                worker={workers.find(w => w.name === selected)}
                onClose={() => setSelected(null)}
              />
            )}
          </div>
        )}
      </div>
    </div>
  )
}

function WorkerCard({ w, active, onSelect, onRemove }) {
  return (
    <div
      onClick={onSelect}
      style={{
        border: active ? '1px solid var(--accent)' : 'var(--border-med)',
        background: active ? 'var(--bg-2)' : 'var(--bg-1)',
        padding: 'var(--sp-3)',
        cursor: 'pointer',
        display: 'flex',
        flexDirection: 'column',
        gap: 6,
      }}
    >
      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
        <span style={{ fontWeight: 600 }}>{w.name}</span>
        <StatusChip status={w.status || 'unverified'} />
      </div>
      <div style={{ color: 'var(--fg-2)', fontSize: 'var(--fs-xs)' }}>role: {w.role || '—'}</div>
      <div style={{ color: 'var(--fg-2)', fontSize: 'var(--fs-xs)' }}>
        task: <span style={{ color: 'var(--fg-1)' }}>{w.current_task || w.task_id || '—'}</span>
      </div>
      <div style={{ color: 'var(--fg-2)', fontSize: 'var(--fs-xs)' }}>
        mailbox: {w.mailbox_count ?? 0}
      </div>
      <div style={{ color: 'var(--fg-3)', fontSize: 'var(--fs-xs)' }}>
        seen: {formatTime(w.last_seen || w.added_at) || '—'}
      </div>
      <div
        style={{ marginTop: 4, display: 'flex', gap: 6 }}
        onClick={(e) => e.stopPropagation()}
      >
        <button onClick={onRemove} style={{ ...btnSm, color: 'var(--block)', borderColor: 'var(--block)' }}>
          remove
        </button>
      </div>
    </div>
  )
}

function WorkerDetail({ worker, onClose }) {
  const { fetchMailbox } = useActions()
  const [mailbox, setMailbox] = useState([])
  const [err, setErr] = useState(null)
  const [loading, setLoading] = useState(false)
  const [tick, setTick] = useState(0)

  const workerName = worker?.name
  const currentTask = worker?.current_task || worker?.task_id || null

  useEffect(() => {
    if (!workerName) return
    let cancelled = false
    const targets = Array.from(new Set([workerName, currentTask].filter(Boolean)))
    Promise.all(targets.map(t => fetchMailbox(t).catch(() => [])))
      .then(results => {
        if (cancelled) return
        const merged = targets.flatMap((t, i) => (results[i] || []).map(e => ({ ...e, _target: t })))
        setMailbox(merged)
        setErr(null)
        setLoading(false)
      })
      .catch(e => {
        if (cancelled) return
        setErr(e.message || String(e))
        setLoading(false)
      })
    return () => { cancelled = true }
  }, [workerName, currentTask, tick, fetchMailbox])

  const load = () => { setLoading(true); setTick(t => t + 1) }
  const targets = Array.from(new Set([workerName, currentTask].filter(Boolean)))

  if (!worker) return null

  return (
    <aside style={panel}>
      <div style={panelHeader}>
        <span>worker · {worker.name}</span>
        <div style={{ display: 'flex', gap: 6 }}>
          <button onClick={load} style={btnSm}>{loading ? '…' : 'refresh'}</button>
          <button onClick={onClose} style={btnSm}>close</button>
        </div>
      </div>
      <div style={{ padding: 'var(--sp-3)', display: 'flex', flexDirection: 'column', gap: 'var(--sp-3)' }}>
        <div style={{ fontSize: 'var(--fs-sm)' }}>
          <KV k="role" v={worker.role || '—'} />
          <KV k="status" v={worker.status || 'unverified'} />
          <KV k="current task" v={worker.current_task || worker.task_id || '—'} />
          <KV k="pid" v={worker.pid ?? '—'} />
          <KV k="last seen" v={formatTime(worker.last_seen || worker.added_at) || '—'} />
        </div>

        <section>
          <div style={sectionTitle}>mailbox ({mailbox.length})</div>
          {err && <div style={{ color: 'var(--block)', fontSize: 'var(--fs-xs)' }}>! {err}</div>}
          {mailbox.length === 0 ? (
            <div style={emptyLine}>no fix-*.md in state/mailbox/{'{' + targets.join('|') + '}'}/</div>
          ) : (
            <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
              {mailbox.map((m, i) => (
                <li key={i} style={{ marginBottom: 'var(--sp-2)', border: 'var(--border-thin)', padding: 'var(--sp-2)' }}>
                  <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 'var(--fs-xs)', color: 'var(--fg-2)' }}>
                    <span>{m._target}/{m.name}</span>
                    <span>{formatTime(m.updated_at)}</span>
                  </div>
                  <pre style={pre}>{m.body.slice(0, 1200)}{m.body.length > 1200 ? '…' : ''}</pre>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </aside>
  )
}

function KV({ k, v }) {
  return (
    <div style={{
      display: 'grid',
      gridTemplateColumns: '120px 1fr',
      gap: 'var(--sp-2)',
      padding: '3px 0',
    }}>
      <span style={{ color: 'var(--fg-2)' }}>{k}</span>
      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>{v}</span>
    </div>
  )
}

const formBar = {
  display: 'flex',
  gap: 'var(--sp-2)',
  alignItems: 'center',
  padding: 'var(--sp-2) var(--sp-3)',
  borderBottom: 'var(--border-thin)',
  background: 'var(--bg-1)',
  marginBottom: 'var(--sp-3)',
}
const inp = {
  flex: '1 1 160px',
  background: 'var(--bg-0)',
  color: 'var(--fg-0)',
  border: 'var(--border-thin)',
  padding: '4px 8px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
  maxWidth: 260,
}
const btn = {
  background: 'transparent',
  color: 'var(--accent)',
  border: '1px solid var(--accent)',
  padding: '3px 14px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
  textTransform: 'uppercase',
  cursor: 'pointer',
}
const btnSm = {
  background: 'transparent',
  color: 'var(--fg-1)',
  border: 'var(--border-thin)',
  padding: '2px 8px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
  textTransform: 'uppercase',
  cursor: 'pointer',
}
const panel = {
  border: 'var(--border-med)',
  background: 'var(--bg-1)',
  display: 'flex',
  flexDirection: 'column',
  alignSelf: 'start',
  position: 'sticky',
  top: 0,
}
const panelHeader = {
  display: 'flex',
  justifyContent: 'space-between',
  alignItems: 'center',
  padding: '6px var(--sp-3)',
  borderBottom: 'var(--border-thin)',
  fontSize: 'var(--fs-xs)',
  textTransform: 'uppercase',
  letterSpacing: 1,
  color: 'var(--fg-2)',
}
const sectionTitle = {
  color: 'var(--fg-2)',
  fontSize: 'var(--fs-xs)',
  textTransform: 'uppercase',
  letterSpacing: 1,
  marginBottom: 6,
}
const emptyLine = { color: 'var(--fg-3)', fontSize: 'var(--fs-xs)' }
const pre = {
  margin: '6px 0 0 0',
  fontSize: 'var(--fs-xs)',
  whiteSpace: 'pre-wrap',
  wordBreak: 'break-all',
  color: 'var(--fg-1)',
  background: 'var(--bg-inset)',
  padding: 'var(--sp-2)',
  border: 'var(--border-thin)',
  maxHeight: 260,
  overflow: 'auto',
}
