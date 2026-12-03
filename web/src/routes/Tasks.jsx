import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useTasks } from '../hooks/orchxHooks'
import ViewHeader from '../components/ViewHeader'
import StatusChip from '../components/StatusChip'
import { formatTime } from '../utils'

const ANY = '__any__'

export default function Tasks() {
  const tasks = useTasks()

  const [status, setStatus] = useState(ANY)
  const [verify, setVerify] = useState(ANY)
  const [owner, setOwner] = useState(ANY)
  const [priority, setPriority] = useState(ANY)
  const [search, setSearch] = useState('')

  const statuses = useMemo(() => uniq(tasks.map(t => t.status)), [tasks])
  const verifies = useMemo(() => uniq(tasks.map(t => t.verify_status || 'unverified')), [tasks])
  const owners = useMemo(() => uniq(tasks.map(t => t.owner).filter(Boolean)), [tasks])
  const priorities = useMemo(
    () => uniq(tasks.map(t => (t.priority ?? '').toString()).filter(Boolean)),
    [tasks]
  )

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    return tasks.filter(t => {
      if (status !== ANY && t.status !== status) return false
      if (verify !== ANY && (t.verify_status || 'unverified') !== verify) return false
      if (owner !== ANY && t.owner !== owner) return false
      if (priority !== ANY && String(t.priority ?? '') !== priority) return false
      if (q) {
        const hay = `${t.id} ${t.title || ''} ${t.owner || ''}`.toLowerCase()
        if (!hay.includes(q)) return false
      }
      return true
    })
  }, [tasks, status, verify, owner, priority, search])

  const reset = () => {
    setStatus(ANY); setVerify(ANY); setOwner(ANY); setPriority(ANY); setSearch('')
  }

  return (
    <div className="view">
      <ViewHeader
        title="tasks"
        subtitle={`${filtered.length} / ${tasks.length}`}
        actions={<Link to="/debug/tasks/graph" className="kbd">graph →</Link>}
      />
      <div className="view__body">
        <div style={filterBar}>
          <Select label="status"  value={status}   onChange={setStatus}   options={statuses} />
          <Select label="verify"  value={verify}   onChange={setVerify}   options={verifies} />
          <Select label="owner"   value={owner}    onChange={setOwner}    options={owners} />
          <Select label="prio"    value={priority} onChange={setPriority} options={priorities} />
          <input
            value={search}
            onChange={e => setSearch(e.target.value)}
            placeholder="search id / title / owner"
            style={searchInput}
          />
          <button onClick={reset} style={resetBtn}>reset</button>
        </div>

        {filtered.length === 0 ? (
          <div className="empty">
            <span className="empty__title">no tasks match</span>
            <span>{tasks.length === 0 ? 'brief not submitted, or worker hasn\'t written to state/tasks.json yet.' : 'clear filters to see all tasks.'}</span>
          </div>
        ) : (
          <div style={{ overflowX: 'auto' }}>
            <table style={tbl}>
              <thead>
                <tr>
                  <th style={th}>status</th>
                  <th style={th}>verify</th>
                  <th style={th}>id</th>
                  <th style={th}>title</th>
                  <th style={th}>owner</th>
                  <th style={th}>prio</th>
                  <th style={th}>updated</th>
                </tr>
              </thead>
              <tbody>
                {filtered.map(t => (
                  <tr key={t.id} style={tr}>
                    <td style={td}><StatusChip status={t.status} /></td>
                    <td style={td}><StatusChip status={t.verify_status || 'unverified'} /></td>
                    <td style={{ ...td, color: 'var(--fg-2)' }}>
                      <Link to={`/debug/tasks/${encodeURIComponent(t.id)}`} style={{ color: 'var(--accent)' }}>
                        {t.id}
                      </Link>
                    </td>
                    <td style={td}>{t.title}</td>
                    <td style={{ ...td, color: 'var(--fg-1)' }}>{t.owner || '—'}</td>
                    <td style={{ ...td, color: 'var(--fg-2)' }}>{t.priority ?? '—'}</td>
                    <td style={{ ...td, color: 'var(--fg-2)' }}>{formatTime(t.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  )
}

function Select({ label, value, onChange, options }) {
  return (
    <label style={selectLabel}>
      <span style={{ color: 'var(--fg-2)', marginRight: 6 }}>{label}:</span>
      <select value={value} onChange={e => onChange(e.target.value)} style={selectEl}>
        <option value={ANY}>*</option>
        {options.map(o => <option key={o} value={o}>{o}</option>)}
      </select>
    </label>
  )
}

function uniq(arr) {
  return Array.from(new Set(arr)).sort()
}

const filterBar = {
  display: 'flex',
  flexWrap: 'wrap',
  gap: 'var(--sp-2)',
  alignItems: 'center',
  padding: 'var(--sp-2) var(--sp-3)',
  borderBottom: 'var(--border-thin)',
  background: 'var(--bg-1)',
  fontSize: 'var(--fs-xs)',
  textTransform: 'lowercase',
}
const selectLabel = { display: 'inline-flex', alignItems: 'center' }
const selectEl = {
  background: 'var(--bg-0)',
  color: 'var(--fg-0)',
  border: 'var(--border-thin)',
  padding: '2px 6px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
}
const searchInput = {
  flex: '1 1 180px',
  minWidth: 160,
  background: 'var(--bg-0)',
  color: 'var(--fg-0)',
  border: 'var(--border-thin)',
  padding: '4px 8px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
}
const resetBtn = {
  background: 'transparent',
  color: 'var(--fg-2)',
  border: 'var(--border-thin)',
  padding: '3px 10px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
  textTransform: 'uppercase',
  cursor: 'pointer',
}

const tbl = {
  width: '100%',
  borderCollapse: 'collapse',
  fontSize: 'var(--fs-sm)',
  fontVariantNumeric: 'tabular-nums',
}
const th = {
  textAlign: 'left',
  padding: '6px 10px',
  borderBottom: '1px solid var(--border-1)',
  color: 'var(--fg-2)',
  fontWeight: 600,
  textTransform: 'uppercase',
  fontSize: 'var(--fs-xs)',
  letterSpacing: 1,
  whiteSpace: 'nowrap',
}
const tr = { borderBottom: '1px solid var(--border-0)' }
const td = { padding: '6px 10px', whiteSpace: 'nowrap' }
