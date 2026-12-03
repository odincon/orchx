import { useState, useEffect, useMemo } from 'react'
import ViewHeader from '../components/ViewHeader'
import ChatPanel from '../components/ChatPanel'
import { useSnapshot, useActions } from '../hooks/orchxHooks'
import { formatTime } from '../utils'

const EMPTY = {
  project_name: '',
  project_path: '',
  objective: '',
  requirements: '',
  constraints: '',
  execution_mode: 'balanced',
}

const MODES = ['balanced', 'fast', 'thorough']

export default function Brief() {
  const snapshot = useSnapshot()
  const { submitBrief, askAssistant, execCommand } = useActions()

  const serverBrief = snapshot?.manager?.brief || {}
  const [view, setView] = useState('split') // 'split' | 'chat' | 'form'

  return (
    <div className="view">
      <ViewHeader
        title="brief & plan"
        subtitle={`status: ${serverBrief.status || 'draft'} · updated: ${formatTime(serverBrief.updated_at) || '—'}`}
        actions={
          <div style={{ display: 'flex', gap: 4 }}>
            <ViewBtn label="split" active={view === 'split'} onClick={() => setView('split')} />
            <ViewBtn label="chat"  active={view === 'chat'}  onClick={() => setView('chat')} />
            <ViewBtn label="form"  active={view === 'form'}  onClick={() => setView('form')} />
          </div>
        }
      />
      <div className="view__body" style={{ padding: 0, display: 'flex', minHeight: 0, gap: 0 }}>
        {view !== 'form' && (
          <div style={{
            flex: view === 'split' ? '1 1 0' : '1 1 100%',
            minWidth: 0,
            display: 'flex',
            flexDirection: 'column',
            borderRight: view === 'split' ? 'var(--border-thin)' : 'none',
          }}>
            <ChatPanel
              snapshot={snapshot}
              onSubmit={submitBrief}
              onAssist={askAssistant}
              onExec={execCommand}
            />
          </div>
        )}
        {view !== 'chat' && (
          <div style={{ flex: '1 1 0', minWidth: 0, display: 'flex', flexDirection: 'column', overflow: 'auto' }}>
            <BriefForm serverBrief={serverBrief} onSubmit={submitBrief} />
          </div>
        )}
      </div>
    </div>
  )
}

function ViewBtn({ label, active, onClick }) {
  return (
    <button
      onClick={onClick}
      style={{
        background: active ? 'var(--bg-2)' : 'transparent',
        color: active ? 'var(--accent)' : 'var(--fg-2)',
        border: active ? '1px solid var(--accent)' : 'var(--border-thin)',
        padding: '2px 10px',
        fontFamily: 'var(--font-mono)',
        fontSize: 'var(--fs-xs)',
        textTransform: 'uppercase',
        cursor: 'pointer',
      }}
    >
      {label}
    </button>
  )
}

function BriefForm({ serverBrief, onSubmit }) {
  const [form, setForm] = useState(() => mergeForm(EMPTY, serverBrief))
  const [busy, setBusy] = useState(null)
  const [err, setErr] = useState(null)
  const [ok, setOk] = useState(null)

  // When server brief changes (e.g. chat submitted a draft), pull changes in
  // unless the local form differs from the last-seen server snapshot.
  const serverKey = useMemo(() => JSON.stringify({
    n: serverBrief.project_name,
    p: serverBrief.project_path,
    o: serverBrief.objective,
    r: serverBrief.requirements,
    c: serverBrief.constraints,
    m: serverBrief.execution_mode,
    u: serverBrief.updated_at,
  }), [serverBrief])

  useEffect(() => {
    setForm(prev => mergeForm(prev, serverBrief))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [serverKey])

  const set = (k, v) => setForm(prev => ({ ...prev, [k]: v }))

  const valid = form.project_name.trim() && form.objective.trim()

  const submit = async (status) => {
    setErr(null); setOk(null)
    setBusy(status)
    try {
      await onSubmit({ ...form }, status)
      setOk(status === 'queued' ? 'dispatched' : 'saved draft')
    } catch (e) {
      setErr(e.message || String(e))
    } finally {
      setBusy(null)
      setTimeout(() => setOk(null), 3000)
    }
  }

  const reset = () => setForm(mergeForm(EMPTY, serverBrief))

  return (
    <form
      onSubmit={e => { e.preventDefault(); if (valid) submit('draft') }}
      style={{ padding: 'var(--sp-4)', display: 'flex', flexDirection: 'column', gap: 'var(--sp-3)' }}
    >
      <SectionTitle>identity</SectionTitle>
      <Field label="project_name" required>
        <input value={form.project_name} onChange={e => set('project_name', e.target.value)} style={inp} placeholder="example-service" />
      </Field>
      <Field label="project_path" hint="absolute path to source checkout">
        <input value={form.project_path} onChange={e => set('project_path', e.target.value)} style={inp} placeholder="/home/you/projects/example-service" />
      </Field>

      <SectionTitle>intent</SectionTitle>
      <Field label="objective" required hint="one-sentence mission">
        <textarea value={form.objective} onChange={e => set('objective', e.target.value)} style={{ ...inp, minHeight: 60 }} placeholder="Ship the new task graph view by EOW." />
      </Field>
      <Field label="requirements" hint="one per line or comma-separated">
        <textarea value={form.requirements} onChange={e => set('requirements', e.target.value)} style={{ ...inp, minHeight: 90 }} placeholder="- supports cycles\n- clickable nodes\n- dark theme" />
      </Field>
      <Field label="constraints" hint="things the executors must respect">
        <textarea value={form.constraints} onChange={e => set('constraints', e.target.value)} style={{ ...inp, minHeight: 60 }} placeholder="no new npm deps; zero external svc calls" />
      </Field>

      <SectionTitle>execution</SectionTitle>
      <Field label="execution_mode">
        <div style={{ display: 'flex', gap: 6 }}>
          {MODES.map(m => (
            <button
              type="button"
              key={m}
              onClick={() => set('execution_mode', m)}
              style={{
                ...modeBtn,
                color: form.execution_mode === m ? 'var(--accent)' : 'var(--fg-2)',
                borderColor: form.execution_mode === m ? 'var(--accent)' : 'var(--border-1)',
                background: form.execution_mode === m ? 'var(--bg-2)' : 'transparent',
              }}
            >
              {m}
            </button>
          ))}
        </div>
      </Field>

      <div style={{ height: 1, background: 'var(--border-1)', margin: 'var(--sp-2) 0' }} />

      <div style={{ display: 'flex', gap: 'var(--sp-2)', alignItems: 'center', flexWrap: 'wrap' }}>
        <button
          type="button"
          onClick={() => submit('draft')}
          disabled={!!busy || !valid}
          style={{ ...btn, color: 'var(--fg-1)', borderColor: 'var(--border-1)' }}
        >
          {busy === 'draft' ? '…' : 'save draft'}
        </button>
        <button
          type="button"
          onClick={() => submit('queued')}
          disabled={!!busy || !valid}
          style={{ ...btn, color: 'var(--accent)', borderColor: 'var(--accent)' }}
        >
          {busy === 'queued' ? '…' : 'queue & dispatch'}
        </button>
        <button
          type="button"
          onClick={reset}
          disabled={!!busy}
          style={{ ...btn, color: 'var(--fg-2)', borderColor: 'var(--border-1)' }}
        >
          reset
        </button>
        {ok && <span style={{ color: 'var(--pass)', fontSize: 'var(--fs-xs)' }}>[PASS] {ok}</span>}
        {err && <span style={{ color: 'var(--block)', fontSize: 'var(--fs-xs)' }}>! {err}</span>}
        {!valid && (
          <span style={{ color: 'var(--warn)', fontSize: 'var(--fs-xs)', marginLeft: 'auto' }}>
            project_name + objective required
          </span>
        )}
      </div>

      <details style={detailsBox}>
        <summary style={{ cursor: 'pointer', color: 'var(--fg-2)', fontSize: 'var(--fs-xs)', textTransform: 'uppercase', letterSpacing: 1 }}>
          raw payload preview
        </summary>
        <pre style={{
          margin: 'var(--sp-2) 0 0 0',
          padding: 'var(--sp-2)',
          background: 'var(--bg-inset)',
          border: 'var(--border-thin)',
          fontSize: 'var(--fs-xs)',
          color: 'var(--fg-2)',
          whiteSpace: 'pre-wrap',
          wordBreak: 'break-all',
        }}>
          {JSON.stringify(form, null, 2)}
        </pre>
      </details>
    </form>
  )
}

function SectionTitle({ children }) {
  return (
    <div style={{
      color: 'var(--fg-2)',
      fontSize: 'var(--fs-xs)',
      textTransform: 'uppercase',
      letterSpacing: 1,
      borderBottom: 'var(--border-thin)',
      paddingBottom: 4,
      marginTop: 'var(--sp-2)',
    }}>
      # {children}
    </div>
  )
}

function Field({ label, required, hint, children }) {
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <span style={{ fontSize: 'var(--fs-xs)', color: 'var(--fg-2)', textTransform: 'uppercase', letterSpacing: 1 }}>
        {label}{required && <span style={{ color: 'var(--block)' }}> *</span>}
        {hint && <span style={{ color: 'var(--fg-3)', textTransform: 'none', letterSpacing: 0, marginLeft: 8 }}>— {hint}</span>}
      </span>
      {children}
    </label>
  )
}

function mergeForm(current, brief) {
  return {
    project_name:   brief.project_name   ?? current.project_name   ?? '',
    project_path:   brief.project_path   ?? current.project_path   ?? '',
    objective:      brief.objective      ?? current.objective      ?? '',
    requirements:   brief.requirements   ?? current.requirements   ?? '',
    constraints:    brief.constraints    ?? current.constraints    ?? '',
    execution_mode: brief.execution_mode || current.execution_mode || 'balanced',
  }
}

const inp = {
  background: 'var(--bg-0)',
  color: 'var(--fg-0)',
  border: 'var(--border-thin)',
  padding: '6px 10px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-sm)',
  resize: 'vertical',
}
const btn = {
  background: 'transparent',
  border: '1px solid var(--border-1)',
  padding: '4px 16px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
  textTransform: 'uppercase',
  letterSpacing: 1,
  cursor: 'pointer',
}
const modeBtn = {
  background: 'transparent',
  border: 'var(--border-thin)',
  padding: '4px 14px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-xs)',
  textTransform: 'lowercase',
  cursor: 'pointer',
}
const detailsBox = {
  marginTop: 'var(--sp-2)',
  border: 'var(--border-thin)',
  padding: '6px var(--sp-2)',
  background: 'var(--bg-1)',
}
