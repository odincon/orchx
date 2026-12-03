import { useState } from 'react'
import ViewHeader from '../components/ViewHeader'
import { useProject, useActions } from '../hooks/orchxHooks'
import { formatTime } from '../utils'

export default function ProfileView() {
  const project = useProject()
  const profile = project.profile || {}
  const { activateSprint } = useActions()

  const available = Array.isArray(profile.available_sprints) ? profile.available_sprints : []
  const missions = Array.isArray(profile.missions) ? profile.missions : []

  const [pending, setPending] = useState(null)
  const [err, setErr] = useState(null)
  const [choice, setChoice] = useState(String(profile.active_sprint ?? profile.default_sprint ?? ''))

  const onActivate = async () => {
    setErr(null)
    const n = parseInt(choice, 10)
    if (!Number.isFinite(n) || n < 1) {
      setErr('pick a valid sprint number')
      return
    }
    setPending(n)
    try {
      await activateSprint(n)
    } catch (e) {
      setErr(e.message || String(e))
    } finally {
      setPending(null)
    }
  }

  return (
    <div className="view">
      <ViewHeader
        title="profile / sprint"
        subtitle={`active sprint: ${profile.active_sprint ?? '—'}`}
      />
      <div className="view__body">
        <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 'var(--sp-4)' }}>
          <Block title="workspace">
            <KV k="name"         v={project.workspace_name || '—'} />
            <KV k="root"         v={project.workspace_root || '—'} />
            <KV k="target"       v={project.workspace_target || '—'} />
            <KV k="runtime_root" v={project.workspace_runtime_root || '—'} />
            <KV k="vcs"          v={formatVcs(project.vcs)} />
            <KV k="last_sync"    v={formatSync(project.vcs?.recent_sync_back)} />
          </Block>
          <Block title="profile">
            <KV k="name"           v={profile.name || '—'} />
            <KV k="id"             v={profile.id || '—'} />
            <KV k="task_source"    v={profile.task_source || '—'} />
            <KV k="default_sprint" v={profile.default_sprint ?? '—'} />
            <KV k="active_sprint"  v={profile.active_sprint ?? '—'} />
            <KV k="dir"            v={profile.dir || '—'} />
            <KV k="missions_dir"   v={profile.missions_dir || '—'} />
          </Block>
        </div>

        <div style={{ marginTop: 'var(--sp-4)' }}>
          <Block title="switch active sprint">
            <div style={{ display: 'flex', gap: 'var(--sp-2)', alignItems: 'center', flexWrap: 'wrap' }}>
              <span style={{ color: 'var(--fg-2)', fontSize: 'var(--fs-xs)' }}>available:</span>
              <select
                value={choice}
                onChange={e => setChoice(e.target.value)}
                style={selectEl}
              >
                {available.length === 0 && <option value="">—</option>}
                {available.map(s => (
                  <option key={s} value={String(s)}>sprint-{s}</option>
                ))}
              </select>
              <input
                type="number"
                min="1"
                value={choice}
                onChange={e => setChoice(e.target.value)}
                placeholder="custom"
                style={{ ...selectEl, width: 80 }}
              />
              <button onClick={onActivate} disabled={pending != null} style={btn}>
                {pending != null ? `→ ${pending}…` : 'activate'}
              </button>
              {err && <span style={{ color: 'var(--block)', fontSize: 'var(--fs-xs)' }}>! {err}</span>}
            </div>
            <p style={{ color: 'var(--fg-3)', fontSize: 'var(--fs-xs)', marginTop: 'var(--sp-2)' }}>
              # writes <code style={code}>sprint</code> field in <code style={code}>state/tasks.json</code> — orchestrator picks it up on next dispatch.
            </p>
          </Block>
        </div>

        <div style={{ marginTop: 'var(--sp-4)' }}>
          <Block title={`missions (${missions.length})`}>
            {missions.length === 0 ? (
              <div className="empty" style={{ margin: 0, padding: 'var(--sp-3)' }}>
                <span>no sprint-*.md in missions_dir</span>
              </div>
            ) : (
              <ul style={{ listStyle: 'none', margin: 0, padding: 0 }}>
                {missions.map((m, i) => {
                  const isActive = m.sprint === profile.active_sprint
                  const isCurrent = profile.current_mission && profile.current_mission.path === m.path
                  return (
                    <li key={i} style={{
                      ...missionRow,
                      borderLeft: isActive ? '2px solid var(--accent)' : '2px solid transparent',
                    }}>
                      <span style={{ color: isActive ? 'var(--accent)' : 'var(--fg-1)', width: 100 }}>
                        sprint-{m.sprint}
                      </span>
                      <span style={{ color: 'var(--fg-1)', flex: 1 }}>
                        {m.name || m.path?.split('/').pop() || '—'}
                      </span>
                      <span style={{ color: 'var(--fg-3)', fontSize: 'var(--fs-xs)' }}>
                        {formatTime(m.updated_at) || ''}
                      </span>
                      {isCurrent && (
                        <span style={chipCurrent}>CURRENT</span>
                      )}
                    </li>
                  )
                })}
              </ul>
            )}
          </Block>
        </div>
      </div>
    </div>
  )
}

function Block({ title, children }) {
  return (
    <section style={{ border: 'var(--border-med)', background: 'var(--bg-1)' }}>
      <div style={{
        padding: '6px var(--sp-3)',
        borderBottom: 'var(--border-thin)',
        color: 'var(--fg-2)',
        fontSize: 'var(--fs-xs)',
        textTransform: 'uppercase',
        letterSpacing: 1,
      }}>{title}</div>
      <div style={{ padding: 'var(--sp-3)' }}>{children}</div>
    </section>
  )
}

function KV({ k, v }) {
  return (
    <div style={{
      display: 'grid',
      gridTemplateColumns: '140px 1fr',
      gap: 'var(--sp-2)',
      padding: '4px 0',
      fontSize: 'var(--fs-sm)',
    }}>
      <span style={{ color: 'var(--fg-2)' }}>{k}</span>
      <span style={{ overflow: 'hidden', textOverflow: 'ellipsis' }}>{v}</span>
    </div>
  )
}

function formatVcs(vcs) {
  if (!vcs) return '—'
  if (vcs.status === 'ok') {
    const count = vcs.changed_count || 0
    return `git · ${vcs.dirty ? `${count} changes` : 'clean'}`
  }
  return vcs.reason || vcs.status || 'unavailable'
}

function formatSync(sync) {
  if (!sync) return '—'
  const count = sync.changed_count || 0
  const task = sync.task_id || 'unknown task'
  return `${sync.status || 'unknown'} · ${count} changes · ${task}`
}

const selectEl = {
  background: 'var(--bg-0)',
  color: 'var(--fg-0)',
  border: 'var(--border-thin)',
  padding: '3px 8px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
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
const missionRow = {
  display: 'flex',
  alignItems: 'center',
  gap: 'var(--sp-2)',
  padding: '4px var(--sp-2)',
  borderBottom: '1px solid var(--border-0)',
  fontSize: 'var(--fs-sm)',
}
const chipCurrent = {
  color: 'var(--accent)',
  fontSize: 'var(--fs-xs)',
  padding: '0 6px',
  border: '1px solid var(--accent)',
  letterSpacing: 1,
}
const code = {
  background: 'var(--bg-inset)',
  padding: '0 4px',
  border: 'var(--border-thin)',
}
