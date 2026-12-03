import { useState, useEffect, useCallback } from 'react'
import ViewHeader from '../components/ViewHeader'
import { useActions } from '../hooks/orchxHooks'
import { formatTime } from '../utils'

const DEFAULT_POLICY = {
  enabled: false,
  interval_seconds: 15,
  auto_approve_verified: true,
  auto_reject_failing: false,
  reject_reason: 'autopilot: verify_status=failing',
  auto_unblock_after_seconds: 0,
  max_actions_per_tick: 5,
}

export default function Autopilot() {
  const {
    fetchAutopilot,
    updateAutopilotPolicy,
    startAutopilot,
    stopAutopilot,
  } = useActions()

  const [policy, setPolicy] = useState(DEFAULT_POLICY)
  const [running, setRunning] = useState(false)
  const [history, setHistory] = useState([])
  const [lastTick, setLastTick] = useState(null)
  const [lastError, setLastError] = useState(null)
  const [busy, setBusy] = useState(null)
  const [err, setErr] = useState(null)
  const [ok, setOk] = useState(null)
  const [dirty, setDirty] = useState(false)

  const load = useCallback(async (force = false) => {
    try {
      const data = await fetchAutopilot()
      setRunning(!!data.running)
      setHistory(data.history || [])
      setLastTick(data.last_tick || null)
      setLastError(data.last_error || null)
      if (force && data.policy) {
        setPolicy({ ...DEFAULT_POLICY, ...data.policy })
      } else if (data.policy) {
        // only pull if user hasn't edited
        setPolicy(prev => (dirty ? prev : { ...DEFAULT_POLICY, ...data.policy }))
      }
    } catch (e) {
      setErr(e.message || String(e))
    }
  }, [fetchAutopilot, dirty])

  useEffect(() => {
    load()
    const id = setInterval(load, 4000)
    return () => clearInterval(id)
  }, [load])

  const set = (k, v) => {
    setDirty(true)
    setPolicy(prev => ({ ...prev, [k]: v }))
  }

  const run = async (label, fn) => {
    setErr(null); setOk(null); setBusy(label)
    try {
      const data = await fn()
      setRunning(!!data.running)
      setHistory(data.history || [])
      setLastTick(data.last_tick || null)
      setLastError(data.last_error || null)
      if (data.policy) setPolicy({ ...DEFAULT_POLICY, ...data.policy })
      setDirty(false)
      setOk(label)
      setTimeout(() => setOk(null), 2500)
    } catch (e) {
      setErr(e.message || String(e))
    } finally {
      setBusy(null)
    }
  }

  const save    = () => run('saved', () => updateAutopilotPolicy(policy))
  const doStart = () => run('started', () => startAutopilot())
  const doStop  = () => run('stopped', () => stopAutopilot())
  const panic   = () => run('panic stopped', async () => {
    const r = await stopAutopilot()
    setDirty(false)
    return r
  })

  const pill = running
    ? <span className="chip" style={{ color: 'var(--accent)', borderColor: 'var(--accent)' }}>[LIVE]</span>
    : <span className="chip chip--muted">[OFF]</span>

  return (
    <div className="view">
      <ViewHeader
        title="autopilot"
        subtitle={`coffee mode · last tick: ${formatTime(lastTick) || '—'}`}
        actions={pill}
      />
      <div className="view__body" style={{ padding: 0, display: 'flex', minHeight: 0 }}>
        {/* Left: policy form */}
        <div style={{
          flex: '1 1 0', minWidth: 0,
          borderRight: 'var(--border-thin)',
          display: 'flex', flexDirection: 'column', overflow: 'auto',
        }}>
          <div style={{ padding: 'var(--sp-4)', display: 'flex', flexDirection: 'column', gap: 'var(--sp-3)' }}>
            <Section>policy</Section>

            <Toggle
              label="auto_approve_verified"
              hint="status=review & verify_status=verified → approve"
              value={policy.auto_approve_verified}
              onChange={v => set('auto_approve_verified', v)}
            />
            <Toggle
              label="auto_reject_failing"
              hint="status=review & verify_status=failing → reject"
              value={policy.auto_reject_failing}
              onChange={v => set('auto_reject_failing', v)}
            />

            <Field label="reject_reason" hint="attached to rejected tasks">
              <input
                value={policy.reject_reason}
                onChange={e => set('reject_reason', e.target.value)}
                style={inp}
                disabled={!policy.auto_reject_failing}
              />
            </Field>

            <Field label="auto_unblock_after_seconds" hint="0 = never; unblocks stale blocked/failed tasks">
              <input
                type="number" min={0}
                value={policy.auto_unblock_after_seconds}
                onChange={e => set('auto_unblock_after_seconds', Math.max(0, Number(e.target.value) || 0))}
                style={inp}
              />
            </Field>

            <Section>cadence</Section>

            <Field label="interval_seconds" hint="tick period (min 3s)">
              <input
                type="number" min={3}
                value={policy.interval_seconds}
                onChange={e => set('interval_seconds', Math.max(3, Number(e.target.value) || 3))}
                style={inp}
              />
            </Field>

            <Field label="max_actions_per_tick" hint="safety cap, 1-50">
              <input
                type="number" min={1} max={50}
                value={policy.max_actions_per_tick}
                onChange={e => set('max_actions_per_tick', Math.max(1, Math.min(50, Number(e.target.value) || 1)))}
                style={inp}
              />
            </Field>

            <div style={{ height: 1, background: 'var(--border-1)', margin: 'var(--sp-2) 0' }} />

            <div style={{ display: 'flex', gap: 'var(--sp-2)', flexWrap: 'wrap', alignItems: 'center' }}>
              <button type="button" onClick={save}  disabled={!!busy} style={{ ...btn, color: 'var(--fg-1)' }}>
                {busy === 'saved' ? '…' : 'save policy'}
              </button>
              {!running && (
                <button type="button" onClick={doStart} disabled={!!busy} style={{ ...btn, color: 'var(--accent)', borderColor: 'var(--accent)' }}>
                  {busy === 'started' ? '…' : 'start'}
                </button>
              )}
              {running && (
                <button type="button" onClick={doStop} disabled={!!busy} style={{ ...btn, color: 'var(--warn)', borderColor: 'var(--warn)' }}>
                  {busy === 'stopped' ? '…' : 'stop'}
                </button>
              )}
              <button type="button" onClick={panic} disabled={!!busy} style={{ ...btn, color: 'var(--block)', borderColor: 'var(--block)', marginLeft: 'auto' }}>
                panic stop
              </button>
            </div>

            {ok  && <span style={{ color: 'var(--pass)',  fontSize: 'var(--fs-xs)' }}>[PASS] {ok}</span>}
            {err && <span style={{ color: 'var(--block)', fontSize: 'var(--fs-xs)' }}>! {err}</span>}
            {lastError && !err && (
              <span style={{ color: 'var(--warn)', fontSize: 'var(--fs-xs)' }}>
                [WARN] last tick: {lastError}
              </span>
            )}
            {dirty && !busy && (
              <span style={{ color: 'var(--fg-3)', fontSize: 'var(--fs-xs)' }}>
                unsaved policy changes · save to apply
              </span>
            )}
          </div>
        </div>

        {/* Right: action history */}
        <div style={{
          flex: '1 1 0', minWidth: 0,
          display: 'flex', flexDirection: 'column', overflow: 'hidden',
        }}>
          <div style={{
            padding: 'var(--sp-3) var(--sp-4)',
            borderBottom: 'var(--border-thin)',
            color: 'var(--fg-2)', fontSize: 'var(--fs-xs)',
            textTransform: 'uppercase', letterSpacing: 1,
            display: 'flex', justifyContent: 'space-between',
          }}>
            <span># action history</span>
            <span>{history.length} entries</span>
          </div>
          <div style={{ flex: 1, overflow: 'auto', fontFamily: 'var(--font-mono)' }}>
            {history.length === 0 && (
              <div style={{ padding: 'var(--sp-4)', color: 'var(--fg-3)', fontSize: 'var(--fs-sm)' }}>
                no actions yet. {running ? 'waiting for next tick…' : 'autopilot is off.'}
              </div>
            )}
            {[...history].reverse().map((h, i) => (
              <div
                key={`${h.ts}-${i}`}
                style={{
                  padding: '6px var(--sp-4)',
                  borderBottom: 'var(--border-thin)',
                  fontSize: 'var(--fs-xs)',
                  display: 'grid',
                  gridTemplateColumns: '90px 70px 70px 1fr',
                  gap: 'var(--sp-2)',
                  alignItems: 'baseline',
                  color: h.ok ? 'var(--fg-1)' : 'var(--block)',
                }}
              >
                <span style={{ color: 'var(--fg-3)' }}>{formatTime(h.ts)}</span>
                <span style={{ color: actionColor(h.action), textTransform: 'uppercase' }}>{h.action}</span>
                <span style={{ color: 'var(--fg-2)' }}>{h.task_id}</span>
                <span style={{ color: h.ok ? 'var(--fg-2)' : 'var(--block)', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
                  {h.ok ? h.detail : `[FAIL] ${h.detail}`}
                </span>
              </div>
            ))}
          </div>
        </div>
      </div>
    </div>
  )
}

function actionColor(action) {
  if (action === 'approve') return 'var(--pass)'
  if (action === 'reject')  return 'var(--block)'
  if (action === 'unblock') return 'var(--accent)'
  return 'var(--fg-1)'
}

function Section({ children }) {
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

function Field({ label, hint, children }) {
  return (
    <label style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <span style={{ fontSize: 'var(--fs-xs)', color: 'var(--fg-2)', textTransform: 'uppercase', letterSpacing: 1 }}>
        {label}
        {hint && <span style={{ color: 'var(--fg-3)', textTransform: 'none', letterSpacing: 0, marginLeft: 8 }}>— {hint}</span>}
      </span>
      {children}
    </label>
  )
}

function Toggle({ label, hint, value, onChange }) {
  return (
    <label style={{
      display: 'flex', alignItems: 'flex-start', gap: 'var(--sp-2)',
      cursor: 'pointer', userSelect: 'none',
    }}>
      <button
        type="button"
        onClick={() => onChange(!value)}
        style={{
          width: 36, height: 16,
          background: value ? 'var(--accent)' : 'var(--bg-2)',
          border: 'var(--border-thin)',
          padding: 0,
          position: 'relative',
          flexShrink: 0,
          marginTop: 2,
          cursor: 'pointer',
        }}
        aria-pressed={value}
      >
        <span style={{
          position: 'absolute',
          top: 1, left: value ? 20 : 1,
          width: 14, height: 12,
          background: value ? 'var(--bg-0)' : 'var(--fg-2)',
          transition: 'left 0.1s',
        }} />
      </button>
      <span style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
        <span style={{ fontSize: 'var(--fs-xs)', color: 'var(--fg-1)', textTransform: 'uppercase', letterSpacing: 1 }}>
          {label}
        </span>
        {hint && <span style={{ fontSize: 'var(--fs-xs)', color: 'var(--fg-3)' }}>{hint}</span>}
      </span>
    </label>
  )
}

const inp = {
  background: 'var(--bg-0)',
  color: 'var(--fg-0)',
  border: 'var(--border-thin)',
  padding: '6px 10px',
  fontFamily: 'var(--font-mono)',
  fontSize: 'var(--fs-sm)',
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
