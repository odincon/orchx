import { useEffect, useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import ViewHeader from '../components/ViewHeader'
import StatusChip from '../components/StatusChip'
import { monitorHeaders } from '../hooks/useBoardStream'
import { formatTime } from '../utils'

const EMPTY = { workers: [], summary: {} }

export default function WorkerAudit() {
  const [audit, setAudit] = useState(EMPTY)
  const [providers, setProviders] = useState([])
  const [policy, setPolicy] = useState({ local_models: {}, trace: {} })
  const [error, setError] = useState('')
  const [filters, setFilters] = useState({ provider: '', task: '', blocked: false, critical: false })

  useEffect(() => {
    let cancelled = false
    async function load() {
      setError('')
      try {
        const [auditRes, providersRes] = await Promise.all([
          fetch('/api/workers/audit', { cache: 'no-store', headers: monitorHeaders() }),
          fetch('/api/providers', { cache: 'no-store', headers: monitorHeaders() }),
        ])
        const auditJson = await auditRes.json()
        const providerJson = await providersRes.json()
        if (!auditRes.ok || !auditJson.ok) throw new Error(auditJson.error || `audit HTTP ${auditRes.status}`)
        if (!providersRes.ok || !providerJson.ok) throw new Error(providerJson.error || `providers HTTP ${providersRes.status}`)
        if (cancelled) return
        setAudit(auditJson.audit || EMPTY)
        setProviders(providerJson.providers || [])
        setPolicy({ local_models: providerJson.local_models || {}, trace: providerJson.trace || {} })
      } catch (err) {
        if (!cancelled) setError(err.message || String(err))
      }
    }
    load()
    const timer = setInterval(load, 5000)
    return () => {
      cancelled = true
      clearInterval(timer)
    }
  }, [])

  const rows = useMemo(() => filterWorkers(audit.workers || [], filters), [audit, filters])

  return (
    <div className="view">
      <ViewHeader title="worker audit" subtitle={`${rows.length} / ${(audit.workers || []).length} workers`} />
      <div className="view__body">
        {error && <div className="banner banner--error">{error}</div>}
        <AuditPolicy policy={policy} />
        <ProviderStrip providers={providers} />
        <AuditFilters filters={filters} setFilters={setFilters} providers={providers} />
        <Summary summary={audit.summary || {}} />
        {rows.length === 0 ? (
          <div className="empty"><span>no workers match current filters</span></div>
        ) : (
          <div className="audit-grid">
            {rows.map(worker => <WorkerAuditCard key={worker.worker_id || worker.name} worker={worker} />)}
          </div>
        )}
      </div>
    </div>
  )
}

function AuditPolicy({ policy }) {
  const localModels = policy.local_models || {}
  const trace = policy.trace || {}
  return (
    <div className="audit-switches">
      <SwitchState label="local models" enabled={localModels.enabled} />
      <SwitchState label="raw trace recording" enabled={trace.record_raw_events !== false} />
      <SwitchState label="hidden payload preview" enabled={trace.allow_hidden_payload_preview} />
      <div className="audit-switch">
        <span>hidden mode</span>
        <strong>{trace.hidden_thinking || 'redact'}</strong>
      </div>
    </div>
  )
}

function SwitchState({ label, enabled }) {
  return (
    <div className={`audit-switch ${enabled ? 'audit-switch--on' : 'audit-switch--off'}`}>
      <span>{label}</span>
      <strong>{enabled ? 'on' : 'off'}</strong>
    </div>
  )
}

function filterWorkers(workers, filters) {
  return workers.filter(worker => {
    const receipt = worker.receipt_status || {}
    const provider = worker.provider_id || receipt.provider_id || ''
    if (filters.provider && provider !== filters.provider) return false
    const task = worker.task_id || ''
    if (filters.task && !task.includes(filters.task)) return false
    if (filters.blocked && !(worker.blockers || []).length) return false
    if (filters.critical && Number(worker.evidence?.patch_shape_report?.critical_count || 0) <= 0) return false
    return true
  })
}

function ProviderStrip({ providers }) {
  if (!providers.length) return null
  return (
    <div className="audit-provider-strip">
      {providers.map(provider => {
        const available = provider.available || {}
        return (
          <div className="audit-provider" key={provider.provider_id}>
            <strong>{provider.provider_id}</strong>
            <span>{provider.adapter || '--'}{provider.model ? ` · ${provider.model}` : ''}</span>
            <span>{provider.oss ? 'oss' : 'cloud'}{provider.local_provider ? ` · ${provider.local_provider}` : ''}{provider.role ? ` · ${provider.role}` : ''}</span>
            <span>{provider.enabled === false ? `disabled · ${provider.disabled_reason || 'provider_disabled'}` : 'enabled'}</span>
            <StatusChip status={available.available ? 'ok' : (available.classification || 'unknown')} />
          </div>
        )
      })}
    </div>
  )
}

function AuditFilters({ filters, setFilters, providers }) {
  const providerIds = providers.map(item => item.provider_id).filter(Boolean)
  return (
    <div className="audit-filters">
      <select value={filters.provider} onChange={event => setFilters(prev => ({ ...prev, provider: event.target.value }))}>
        <option value="">all providers</option>
        {providerIds.map(provider => <option key={provider} value={provider}>{provider}</option>)}
      </select>
      <input
        value={filters.task}
        onChange={event => setFilters(prev => ({ ...prev, task: event.target.value }))}
        placeholder="task prefix"
      />
      <label><input type="checkbox" checked={filters.blocked} onChange={event => setFilters(prev => ({ ...prev, blocked: event.target.checked }))} /> blocked</label>
      <label><input type="checkbox" checked={filters.critical} onChange={event => setFilters(prev => ({ ...prev, critical: event.target.checked }))} /> critical</label>
    </div>
  )
}

function Summary({ summary }) {
  return (
    <div className="audit-summary">
      <KV k="total" v={summary.total ?? 0} />
      <KV k="blocked" v={summary.blocked ?? 0} />
      <KV k="advisory" v={summary.advisory ?? 0} />
      <KV k="critical patch-shape" v={summary.critical_patch_shape ?? 0} />
    </div>
  )
}

function WorkerAuditCard({ worker }) {
  const receipt = worker.receipt_status || {}
  const evidence = worker.evidence || {}
  const patch = evidence.patch_shape_report || {}
  const context = worker.context_requests || {}
  const providerText = [
    worker.provider_id || receipt.provider_id || worker.adapter || receipt.adapter || 'unknown',
    worker.model || receipt.model,
    worker.local_provider || receipt.local_provider,
    worker.provider_role || receipt.provider_role,
  ].filter(Boolean).join(' · ')
  const workerCompleted = ['review', 'blocked', 'verified', 'finished', 'failed'].includes(String(worker.status || '').toLowerCase())
  const supervisorAccepted = Boolean(worker.supervisor_accepted)
  const realVerified = worker.task_status === 'verified' && worker.task_verify_status === 'verified'
  return (
    <article className="audit-card">
      <div className="audit-card__top">
        <div>
          <Link to={`/debug/tasks/${encodeURIComponent(worker.task_id || '')}`}>{worker.task_id || worker.name || 'worker'}</Link>
          <p>{worker.task_title || worker.name}</p>
        </div>
        <StatusChip status={worker.task_status || worker.status || 'unknown'} />
      </div>
      <div className="audit-card__meta">
        <span>{providerText}</span>
        <span>{receipt.boundary_grade || worker.boundary_grade || '--'} · sync {String(receipt.can_sync_back ?? '--')}</span>
        <span>worker completed {workerCompleted ? 'yes' : 'no'} · supervisor accepted {supervisorAccepted ? 'yes' : 'no'} · verified {realVerified ? 'yes' : 'no'}</span>
        <span>verify_status {worker.task_verify_status || worker.verify_status || '--'}</span>
        <span>updated {formatTime(worker.updated_at || worker.heartbeat_at) || '--'}</span>
      </div>
      <div className="audit-card__receipts">
        <KV k="run" v={receipt.run_receipt || '--'} />
        <KV k="sync" v={receipt.sync_back || '--'} />
        <KV k="artifact" v={receipt.artifact_manifest || '--'} />
        <KV k="shape" v={`${receipt.patch_shape || '--'} C${patch.critical_count || 0}/W${patch.warning_count || 0}`} />
        <KV k="context" v={`${context.count || 0} req / ${context.denied_count || 0} denied`} />
      </div>
      {(worker.blockers || []).length > 0 && (
        <div className="audit-card__blockers">
          {(worker.blockers || []).map((item, index) => (
            <span key={`${item.kind}-${index}`}>{item.kind}: {item.reason}</span>
          ))}
        </div>
      )}
    </article>
  )
}

function KV({ k, v }) {
  return (
    <div className="audit-kv">
      <span>{k}</span>
      <strong>{v}</strong>
    </div>
  )
}
