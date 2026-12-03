import { useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import ViewHeader from '../components/ViewHeader'
import { useEvents } from '../hooks/orchxHooks'
import { formatTime } from '../utils'

const ANY = '__any__'

const KIND_COLORS = {
  task: 'var(--info)',
  dispatch: 'var(--accent)',
  worker: 'var(--warn)',
  assistant: 'var(--fg-1)',
  exec: 'var(--fg-1)',
  sprint: 'var(--accent)',
  brief: 'var(--info)',
  error: 'var(--block)',
}

const LEVEL_COLORS = {
  info: 'var(--fg-2)',
  success: 'var(--pass)',
  warning: 'var(--warn)',
  warn: 'var(--warn)',
  error: 'var(--block)',
  critical: 'var(--block)',
}

export default function Events() {
  const live = useEvents()
  const navigate = useNavigate()

  const [kind, setKind] = useState(ANY)
  const [source, setSource] = useState(ANY)
  const [level, setLevel] = useState(ANY)
  const [search, setSearch] = useState('')
  const [paused, setPaused] = useState(false)
  const [frozen, setFrozen] = useState(null)

  const togglePause = () => {
    if (paused) {
      setPaused(false)
      setFrozen(null)
    } else {
      setFrozen(live)
      setPaused(true)
    }
  }
  const events = paused && frozen ? frozen : live

  const kinds   = useMemo(() => uniq(events.map(e => e.kind || e.type || 'event')),   [events])
  const sources = useMemo(() => uniq(events.map(e => e.source).filter(Boolean)),       [events])
  const levels  = useMemo(() => uniq(events.map(e => e.level).filter(Boolean)),        [events])

  const filtered = useMemo(() => {
    const q = search.trim().toLowerCase()
    return events.filter(e => {
      const ek = e.kind || e.type || 'event'
      if (kind   !== ANY && ek      !== kind)   return false
      if (source !== ANY && e.source !== source) return false
      if (level  !== ANY && e.level  !== level)  return false
      if (q) {
        const hay = `${ek} ${e.source || ''} ${e.message || e.text || ''}`.toLowerCase()
        if (!hay.includes(q)) return false
      }
      return true
    })
  }, [events, kind, source, level, search])

  const reset = () => { setKind(ANY); setSource(ANY); setLevel(ANY); setSearch('') }

  return (
    <div className="view">
      <ViewHeader
        title="events"
        subtitle={`${filtered.length} / ${events.length}${paused ? ' · PAUSED' : ''}`}
      />
      <div className="view__body">
        <div style={filterBar}>
          <Select label="kind"   value={kind}   onChange={setKind}   options={kinds} />
          <Select label="source" value={source} onChange={setSource} options={sources} />
          <Select label="level"  value={level}  onChange={setLevel}  options={levels} />
          <input
            value={search}
            onChange={e => setSearch(e.target.value)}
            placeholder="search message"
            style={searchInput}
          />
          <button onClick={togglePause} style={{
            ...resetBtn,
            color: paused ? 'var(--warn)' : 'var(--fg-1)',
            borderColor: paused ? 'var(--warn)' : 'var(--border-1)',
          }}>
            {paused ? 'resume' : 'pause'}
          </button>
          <button onClick={reset} style={resetBtn}>reset</button>
        </div>

        {filtered.length === 0 ? (
          <div className="empty"><span>no events match</span></div>
        ) : (
          <ul style={{ listStyle: 'none', margin: 0, padding: 0, fontSize: 'var(--fs-sm)' }}>
            {filtered.map((e, i) => {
              const ek = e.kind || e.type || 'event'
              const taskId = extractTaskId(e)
              return (
                <li key={i} style={row}>
                  <span style={{ color: 'var(--fg-3)' }}>{formatTime(e.at || e.timestamp)}</span>
                  <span
                    onClick={() => setKind(ek)}
                    title="click to filter"
                    style={{ color: KIND_COLORS[ek] || 'var(--info)', cursor: 'pointer' }}
                  >
                    [{ek}]
                  </span>
                  <span style={{ color: LEVEL_COLORS[e.level] || 'var(--fg-2)' }}>
                    {(e.level || 'info').toUpperCase().slice(0, 4)}
                  </span>
                  <span style={{ color: 'var(--fg-2)' }}>{e.source || '—'}</span>
                  <span style={{ color: 'var(--fg-0)' }}>
                    {e.message || e.text || JSON.stringify(e)}
                    {taskId && (
                      <>
                        {' '}
                        <button
                          onClick={() => navigate(`/debug/tasks/${encodeURIComponent(taskId)}`)}
                          style={jumpBtn}
                          title={`jump to task ${taskId}`}
                        >
                          → {taskId}
                        </button>
                      </>
                    )}
                  </span>
                </li>
              )
            })}
          </ul>
        )}
      </div>
    </div>
  )
}

function extractTaskId(e) {
  if (e.task_id) return String(e.task_id)
  const msg = String(e.message || e.text || '')
  // matches "task foo:" or "task 'foo'" or "Task 'foo'"
  const m = msg.match(/[Tt]ask[ '"]+([a-zA-Z0-9_.-]+)[ ':"]/)
  return m ? m[1] : null
}

function Select({ label, value, onChange, options }) {
  return (
    <label style={{ display: 'inline-flex', alignItems: 'center' }}>
      <span style={{ color: 'var(--fg-2)', marginRight: 6 }}>{label}:</span>
      <select value={value} onChange={e => onChange(e.target.value)} style={selectEl}>
        <option value={ANY}>*</option>
        {options.map(o => <option key={o} value={o}>{o}</option>)}
      </select>
    </label>
  )
}

function uniq(arr) { return Array.from(new Set(arr)).sort() }

const filterBar = {
  display: 'flex',
  flexWrap: 'wrap',
  gap: 'var(--sp-2)',
  alignItems: 'center',
  padding: 'var(--sp-2) var(--sp-3)',
  borderBottom: 'var(--border-thin)',
  background: 'var(--bg-1)',
  fontSize: 'var(--fs-xs)',
  marginBottom: 'var(--sp-2)',
}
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
const row = {
  display: 'grid',
  gridTemplateColumns: '140px 100px 60px 120px 1fr',
  gap: 'var(--sp-3)',
  padding: '4px var(--sp-2)',
  borderBottom: '1px solid var(--border-0)',
  fontVariantNumeric: 'tabular-nums',
  alignItems: 'baseline',
}
const jumpBtn = {
  background: 'transparent',
  color: 'var(--accent)',
  border: '1px solid var(--border-1)',
  padding: '0 6px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
  cursor: 'pointer',
  marginLeft: 6,
}
