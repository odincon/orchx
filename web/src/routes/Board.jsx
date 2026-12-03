import { useEffect, useMemo, useRef, useState } from 'react'
import { Link } from 'react-router-dom'
import AgentLiveDrawer from '../components/AgentLiveDrawer'
import ProjectLaunchpad from '../components/ProjectLaunchpad'
import StatusChip from '../components/StatusChip'
import { monitorHeaders, useBoardStream } from '../hooks/useBoardStream'
import { formatTime } from '../utils'

const COLUMN_LABELS = {
  ready: '就绪',
  running: '运行中',
  review: '待审',
  blocked: '阻塞',
  verified: '已验证',
  other: '其他',
}

const PROJECT_KEY = 'orchx_monitor_project'

function initialProjectId() {
  if (typeof window === 'undefined') return ''
  const params = new URLSearchParams(window.location.search)
  return String(params.get('project') || sessionStorage.getItem(PROJECT_KEY) || '').trim()
}

function mergeTaskColumns(current, historical) {
  const merged = {}
  Object.keys(COLUMN_LABELS).forEach(key => {
    merged[key] = [...(current?.[key] || []), ...(historical?.[key] || [])]
  })
  return merged
}

function scopeText(scope) {
  const mode = scope?.mode || 'all'
  const sprint = scope?.sprint ? `sprint-${scope.sprint}` : ''
  if (mode === 'current-supervisor') return sprint ? `supervisor/${sprint}` : 'supervisor'
  if (mode === 'current-run') return sprint ? `run/${sprint}` : 'current run'
  if (mode === 'active-sprint') return sprint || 'active sprint'
  if (mode === 'latest-open-sprint') return sprint ? `latest/${sprint}` : 'latest'
  return 'all'
}

export default function Board() {
  const [selectedProject, setSelectedProject] = useState(initialProjectId)
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState('')
  const [actionError, setActionError] = useState('')
  const [selectedWorker, setSelectedWorker] = useState(null)
  const [launchpadOpen, setLaunchpadOpen] = useState(false)
  const [interactionHold, setInteractionHold] = useState(false)
  const [showHistorical, setShowHistorical] = useState(false)
  const boardPaused = launchpadOpen || interactionHold
  const { board, projects, projectCapabilities, connection, authRequired, error, saveToken, post } = useBoardStream(selectedProject, { paused: boardPaused, includeHistorical: showHistorical })

  const columns = useMemo(
    () => showHistorical ? mergeTaskColumns(board.task_columns || {}, board.historical_task_columns || {}) : (board.task_columns || {}),
    [board.task_columns, board.historical_task_columns, showHistorical],
  )
  const pressure = (board.alerts?.length || 0) + (board.interventions?.length || 0) + (board.change_requests?.length || 0) + (board.agent_requests?.length || 0)
  const health = board.summary?.healthy && pressure === 0 ? '正常' : '关注'
  const currentProjectId = board.project_selector?.current_project_id || selectedProject
  const riskScope = board.risk_scope || {}
  const hiddenHistoricalTasks = board.summary?.hidden_task_count ?? riskScope.hidden_task_count ?? 0
  const scopeLabel = scopeText(riskScope)
  const nowTick = useNowTick(1000)
  const runtimeElapsed = runtimeElapsedSeconds(board.runtime, nowTick)

  useEffect(() => {
    const current = board.project_selector?.current_project_id
    if (!selectedProject && current) {
      setSelectedProject(current)
      sessionStorage.setItem(PROJECT_KEY, current)
    }
  }, [board.project_selector, selectedProject])

  const changeProject = (value) => {
    const next = String(value || '').trim()
    setSelectedProject(next)
    setSelectedWorker(null)
    if (next) sessionStorage.setItem(PROJECT_KEY, next)
    else sessionStorage.removeItem(PROJECT_KEY)
    if (typeof window !== 'undefined') {
      const params = new URLSearchParams(window.location.search)
      if (next) params.set('project', next)
      else params.delete('project')
      const query = params.toString()
      window.history.replaceState({}, '', `${window.location.pathname}${query ? `?${query}` : ''}${window.location.hash}`)
    }
  }

  const run = async (label, fn) => {
    setBusy(label)
    setActionError('')
    try {
      await fn()
    } catch (err) {
      setActionError(err.message || String(err))
    } finally {
      setBusy('')
    }
  }

  if (authRequired) {
    return (
      <div className="board-auth">
        <div className="board-auth__panel">
          <div className="board-kicker">局域网监控</div>
          <h1>需要 OrchX 访问令牌</h1>
          <p>这个监控端口已开放到局域网，需要输入本机设置的 ORCHX_MONITOR_TOKEN。</p>
          <form onSubmit={(event) => { event.preventDefault(); saveToken(token) }}>
            <input
              value={token}
              onChange={event => setToken(event.target.value)}
              placeholder="监控令牌"
              autoFocus
            />
            <button type="submit">连接</button>
          </form>
          {error && <div className="board-error">{error}</div>}
        </div>
      </div>
    )
  }

  return (
    <div className="board">
      <header className="board-top">
        <div>
          <div className="board-kicker">OrchX 监工战情板</div>
          <h1>{board.project?.profile_name || board.project?.workspace_name || 'OrchX'}</h1>
        </div>
        <div className="board-top__meta">
          <Metric label="健康" value={health} tone={health === '正常' ? 'pass' : 'warn'} />
          <Metric label="Worker" value={`${board.summary?.active_workers || 0}/${board.summary?.total_workers || 0}`} />
          <Metric label="风险" value={pressure} tone={pressure ? 'block' : 'pass'} />
          <Metric label="自动驾驶" value={board.autopilot?.running ? '运行' : '关闭'} tone={board.autopilot?.running ? 'pass' : 'muted'} />
          <Metric label="监工" value={board.supervisor?.running ? '运行' : (board.supervisor?.status || 'none')} tone={board.supervisor?.status === 'completed' ? 'pass' : (board.supervisor?.running ? 'pass' : 'muted')} />
          <Metric label="长跑时长" value={runtimeElapsed ? formatDuration(runtimeElapsed) : '--'} tone={board.runtime?.stale_reason ? 'warn' : (board.runtime?.running ? 'pass' : 'muted')} />
          <Metric label="视野" value={scopeLabel} tone={showHistorical ? 'warn' : 'normal'} />
          <Metric label="历史隐藏" value={hiddenHistoricalTasks} tone={hiddenHistoricalTasks ? 'muted' : 'pass'} />
        </div>
        <div className="board-top__status">
          {hiddenHistoricalTasks > 0 && (
            <button className="board-launchpad-btn" onClick={() => setShowHistorical(value => !value)}>
              {showHistorical ? '隐藏历史任务' : 'show all historical'}
            </button>
          )}
          {projectCapabilities.project_create && (
            <button className="board-launchpad-btn" onClick={() => setLaunchpadOpen(true)}>
              新建项目 / 启动任务
            </button>
          )}
          {projects.length > 1 && (
            <select
              className="board-project-select"
              value={currentProjectId || ''}
              onChange={event => changeProject(event.target.value)}
              aria-label="切换 OrchX 项目"
            >
              {projects.map(project => (
                <option key={project.id} value={project.id}>
                  {project.label || project.id}
                </option>
              ))}
            </select>
          )}
          <span className={`board-dot ${connection}`} />
          <span>{connection}</span>
          <span>{formatTime(board.generated_at) || '--'}</span>
          <Link to="/debug">调试</Link>
        </div>
      </header>

      <main className="board-grid">
        <section className="board-panel board-panel--supervisor">
          <PanelHead title="Supervisor Run" meta={board.supervisor?.run_id || '暂无运行'} />
          <SupervisorPanel
            supervisor={board.supervisor || {}}
            autopilot={board.autopilot || {}}
            busy={busy}
            run={run}
            post={post}
            projectId={currentProjectId}
            paused={boardPaused}
            setInteractionHold={setInteractionHold}
            runtime={board.runtime || {}}
            landingAuditSummary={board.landing_audit_summary || {}}
            requirementAlignmentAdvisory={board.requirement_alignment_advisory || {}}
          />
        </section>

        <section className="board-panel board-panel--pipeline">
          <PanelHead
            title="任务流水线"
            meta={`${showHistorical ? board.summary?.total_task_count || 0 : board.summary?.task_count || 0} 个任务${showHistorical ? ' · 历史只读' : ''}`}
          />
          <div className="board-columns">
            {Object.keys(COLUMN_LABELS).map(key => (
              <TaskColumn key={key} name={key} tasks={columns[key] || []} busy={busy} run={run} post={post} readOnly={showHistorical} />
            ))}
          </div>
        </section>

        <section className="board-panel board-panel--workers">
          <PanelHead title="活跃 Worker" meta={`${board.active_workers?.length || 0} 个活跃`} />
          <WorkerCards workers={board.active_workers || []} onSelect={setSelectedWorker} />
        </section>

        <section className="board-panel board-panel--risk">
          <PanelHead title="风险队列" meta={`${pressure} 个信号`} />
          <RiskPanel board={board} busy={busy} run={run} post={post} />
          {actionError && <div className="board-error">{actionError}</div>}
        </section>

        <section className="board-panel board-panel--events">
          <PanelHead title="事件流" meta={`${board.recent_events?.length || 0} 条事件`} />
          <EventDock events={board.recent_events || []} logs={board.recent_logs || []} onSelectWorker={setSelectedWorker} />
        </section>
      </main>
      {selectedWorker && (
        <AgentLiveDrawer worker={selectedWorker} projectId={currentProjectId} onClose={() => setSelectedWorker(null)} />
      )}
      <ProjectLaunchpad
        open={launchpadOpen}
        canCreate={!!projectCapabilities.project_create}
        onClose={() => setLaunchpadOpen(false)}
        onProjectReady={(project) => {
          if (project?.id) changeProject(project.id)
        }}
      />
    </div>
  )
}

function Metric({ label, value, tone = 'normal' }) {
  return (
    <div className={`board-metric board-metric--${tone}`}>
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  )
}

function PanelHead({ title, meta }) {
  return (
    <div className="board-panel__head">
      <h2>{title}</h2>
      <span>{meta}</span>
    </div>
  )
}

function TaskColumn({ name, tasks, busy, run, post, readOnly = false }) {
  return (
    <div className="task-col">
      <div className="task-col__head">
        <span>{COLUMN_LABELS[name]}</span>
        <strong>{tasks.length}</strong>
      </div>
      <div className="task-col__body">
        {tasks.length === 0 ? (
          <div className="board-empty">暂无</div>
        ) : tasks.slice(0, 8).map(task => (
          <TaskCard key={task.id} task={task} busy={busy} run={run} post={post} readOnly={readOnly} />
        ))}
      </div>
    </div>
  )
}

function TaskCard({ task, busy, run, post, readOnly = false }) {
  const canApprove = !readOnly && task.status === 'review'
  const canRequest = !readOnly && task.status === 'review'
  const canReject = !readOnly && (task.status === 'review' || task.status === 'blocked')
  return (
    <article className="task-card">
      <div className="task-card__top">
        <StatusChip status={task.status} />
        <span>{task.id}</span>
      </div>
      <h3>{task.title || task.id}</h3>
      <div className="task-card__meta">
        <span>{task.owner || '未认领'}</span>
        <span>{formatTime(task.updated_at) || '--'}</span>
      </div>
      {task.blocked_reason && <p>{task.blocked_reason}</p>}
      {task.latest_evidence?.length > 0 && (
        <div className="task-card__evidence">{task.latest_evidence[task.latest_evidence.length - 1]}</div>
      )}
      {(canApprove || canRequest || canReject) && (
        <div className="task-card__actions">
          {canApprove && (
            <button disabled={!!busy} onClick={() => run(`approve-${task.id}`, () => post(`/api/tasks/${encodeURIComponent(task.id)}/decisions`, { decision: 'approve', evidence: ['lan-ui: approved from board'], evidence_ids: ['lan-ui-board-review'] }))}>批准</button>
          )}
          {canRequest && (
            <button disabled={!!busy} onClick={() => {
              const reason = window.prompt('要求修改的原因', '需要更多证据')
              if (reason) run(`request-${task.id}`, () => post(`/api/tasks/${encodeURIComponent(task.id)}/decisions`, { decision: 'request_changes', reason }))
            }}>要求修改</button>
          )}
          {canReject && (
            <button disabled={!!busy} onClick={() => {
              const reason = window.prompt('拒绝原因', '不接受当前结果')
              if (reason) run(`reject-${task.id}`, () => post(`/api/tasks/${encodeURIComponent(task.id)}/decisions`, { decision: 'reject', reason }))
            }}>拒绝</button>
          )}
        </div>
      )}
    </article>
  )
}

function WorkerCards({ workers, onSelect }) {
  if (workers.length === 0) return <div className="board-empty">暂无 Worker 状态</div>
  return (
    <div className="worker-grid">
      {workers.map(worker => (
        <article
          className="worker-card"
          key={`${worker.name}-${worker.task_id}`}
          role="button"
          tabIndex={0}
          onClick={() => onSelect(worker)}
          onKeyDown={(event) => {
            if (event.key === 'Enter' || event.key === ' ') onSelect(worker)
          }}
        >
          <div className="worker-card__top">
            <strong>{worker.name}</strong>
            <StatusChip status={worker.status || 'idle'} />
          </div>
          <div className="worker-card__task">{worker.task_id || '无任务'} · {worker.task_title || '未命名'}</div>
          {(worker.provider_id || worker.adapter || worker.model) && (
            <div className="worker-card__provider">
              <span>{worker.provider_id || worker.adapter || 'provider'}</span>
              {worker.model && <strong>{worker.model}</strong>}
              {worker.boundary_grade && <span>{worker.boundary_grade}{worker.jail_enabled === '1' ? ' · jail' : ''}</span>}
            </div>
          )}
          <div className="worker-card__meta">
            <span>心跳 {formatTime(worker.heartbeat_at) || '--'}</span>
            <span>本轮落盘 {formatTime(worker.last_write_scope_change_at) || '--'}</span>
          </div>
          {worker.latest_progress?.summary && (
            <div className="worker-card__progress">
              <span>{worker.latest_progress.phase || worker.latest_progress.event_kind || '进度'}</span>
              <p>{worker.latest_progress.summary}</p>
            </div>
          )}
          {!worker.latest_progress?.summary && worker.latest_log_line && (
            <div className="worker-card__progress worker-card__progress--muted">
              <span>日志</span>
              <p>{worker.latest_log_line}</p>
            </div>
          )}
          {worker.write_scope_artifacts?.length > 0 && (
            <ul className="worker-card__artifacts">
              {worker.write_scope_artifacts.slice(0, 4).map(item => (
                <li key={item.path} className={item.changed_in_task ? 'changed' : (item.exists ? 'exists' : '')}>{item.path}</li>
              ))}
            </ul>
          )}
        </article>
      ))}
    </div>
  )
}

function monitorApiPath(path, projectId) {
  const value = String(projectId || '').trim()
  if (!value) return path
  return `${path}${path.includes('?') ? '&' : '?'}project=${encodeURIComponent(value)}`
}

function SupervisorPanel({ supervisor, autopilot, busy, run, post, projectId, paused, setInteractionHold, runtime, landingAuditSummary, requirementAlignmentAdvisory }) {
  const evidence = supervisor.evidence || {}
  const checkpoint = supervisor.checkpoint || {}
  const backup = supervisor.backup || {}
  const policy = supervisor.policy || {}
  const longrun = supervisor.longrun || autopilot.cli_run?.longrun || autopilot.longrun || {}
  const nowTick = useNowTick(1000)
  const runtimeElapsed = runtimeElapsedSeconds(runtime, nowTick)
  const [providers, setProviders] = useState([])
  const [providerConfig, setProviderConfig] = useState({ worker: {}, local_models: {} })
  const [providerDraft, setProviderDraft] = useState(null)
  const [launchOptions, setLaunchOptions] = useState({
    tasks: [],
    prefixes: [],
    historical_tasks: [],
    historical_prefixes: [],
    recommended_prefixes: [],
    active_sprint: '',
    summary: {},
  })
  const [launch, setLaunch] = useState({
    task_prefix: '',
    provider: '',
    mode: 'supervisor',
    parallel: '1',
    budget_hours: '3',
    stop_on: 'none',
    git_cadence: 'off',
    git_cadence_minutes: '60',
    completion_policy: 'stop',
  })
  const [launchStopOnTouched, setLaunchStopOnTouched] = useState(false)
  const [showHistoricalLaunch, setShowHistoricalLaunch] = useState(false)
  const [launchPreferencesLoaded, setLaunchPreferencesLoaded] = useState(false)
  const [launchSaveStatus, setLaunchSaveStatus] = useState('loading')
  const [launchSaveError, setLaunchSaveError] = useState('')
  const [launchResult, setLaunchResult] = useState(null)
  const [registrationResult, setRegistrationResult] = useState(null)
  const [providerSaveResult, setProviderSaveResult] = useState(null)
  const launchTouchedRef = useRef(false)

  useEffect(() => {
    let cancelled = false
    launchTouchedRef.current = false
    setLaunchPreferencesLoaded(false)
    setLaunchSaveStatus('loading')
    fetchLaunchOptions(
      projectId,
      setProviders,
      setLaunchOptions,
      setProviderConfig,
      setProviderDraft,
      () => cancelled,
      (preferences, source) => {
        if (!launchTouchedRef.current && preferences) {
          setLaunch(launchStateFromPreferences(preferences))
          setShowHistoricalLaunch(!!preferences.show_historical)
          setLaunchStopOnTouched(source !== 'defaults')
        }
        setLaunchPreferencesLoaded(true)
        setLaunchSaveStatus('saved')
        setLaunchSaveError('')
      },
    )
    return () => {
      cancelled = true
    }
  }, [projectId])

  const refreshLaunchOptions = () => {
    fetchLaunchOptions(projectId, setProviders, setLaunchOptions, setProviderConfig, setProviderDraft, () => false)
  }

  const updateLaunch = (field, value) => {
    launchTouchedRef.current = true
    if (field === 'stop_on') setLaunchStopOnTouched(true)
    setLaunchSaveStatus('dirty')
    setLaunch(current => {
      const next = { ...current, [field]: value }
      if (field === 'mode' && !launchStopOnTouched) {
        next.stop_on = value === 'supervisor' ? 'none' : 'failure'
      }
      return next
    })
  }

  const toggleShowHistoricalLaunch = () => {
    launchTouchedRef.current = true
    setLaunchSaveStatus('dirty')
    setShowHistoricalLaunch(value => !value)
  }

  const saveLaunchPreferencesNow = async (source, failHard = false) => {
    const payload = normalizeLaunchPreferencePayload(source, showHistoricalLaunch)
    setLaunchSaveStatus('saving')
    setLaunchSaveError('')
    try {
      const res = await fetch(monitorApiPath('/api/monitor/launch-preferences', projectId), {
        method: 'POST',
        headers: monitorHeaders({ 'Content-Type': 'application/json' }),
        body: JSON.stringify(payload),
      })
      const contentType = res.headers.get('content-type') || ''
      if (!contentType.includes('application/json')) {
        throw new Error(`HTTP ${res.status}: monitor API returned ${contentType || 'non-JSON response'}`)
      }
      const data = await res.json()
      if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
      setLaunchSaveStatus('saved')
      setLaunchSaveError('')
      return data.launch_preferences || payload
    } catch (err) {
      setLaunchSaveStatus('failed')
      setLaunchSaveError(err.message || String(err))
      if (failHard) throw err
      return null
    }
  }

  useEffect(() => {
    if (!launchPreferencesLoaded || !launchTouchedRef.current) return undefined
    const timer = window.setTimeout(() => {
      saveLaunchPreferencesNow(launch, false)
    }, 600)
    return () => window.clearTimeout(timer)
  }, [launch, showHistoricalLaunch, launchPreferencesLoaded])

  const registerMission = (dryRun) => {
    const taskPrefix = launch.task_prefix.trim()
    if (!taskPrefix) {
      setRegistrationResult({ status: 'failed', error: 'task prefix is required before registration' })
      return
    }
    if (!dryRun) {
      const ok = window.confirm(`注册 mission 中缺失的任务：${taskPrefix}？这会写入 state/tasks.json。`)
      if (!ok) return
    }
    run(dryRun ? 'mission-register-dry-run' : 'mission-register-apply', async () => {
      const result = await post('/api/autopilot/register-mission', {
        task_prefix: taskPrefix,
        dry_run: dryRun,
      })
      setRegistrationResult(result.registration || result)
      refreshLaunchOptions()
    })
  }

  const submitLaunch = (dryRun) => {
    const payload = {
      task_prefix: launch.task_prefix.trim(),
      provider: launch.provider.trim(),
      parallel: Number(launch.parallel || 1),
      budget_hours: Number(launch.budget_hours || 3),
      stop_on: launch.stop_on || (launch.mode === 'supervisor' ? 'none' : 'failure'),
      git_cadence: launch.git_cadence || 'off',
      git_cadence_minutes: Number(launch.git_cadence_minutes || 60),
      completion_policy: launch.completion_policy || 'stop',
      dry_run: dryRun,
    }
    if (!payload.task_prefix) {
      setLaunchResult({ status: 'failed', stderr: 'task prefix is required' })
      return
    }
    if (!dryRun) {
      const ok = window.confirm(`启动${launch.mode === 'supervisor' ? '监工长跑' : '自动驾驶'}：${payload.task_prefix} / ${payload.provider || 'default'}？`)
      if (!ok) return
    }
    const path = launch.mode === 'supervisor' ? '/api/supervisor/launch' : '/api/autopilot/launch'
    run(dryRun ? `${launch.mode}-launch-dry-run` : `${launch.mode}-launch`, async () => {
      await saveLaunchPreferencesNow({ ...launch, ...payload, mode: launch.mode }, true)
      const result = await post(path, payload)
      setLaunchResult(result.launch || result)
    })
  }

  const saveProviderSettings = () => {
    if (!providerDraft) return
    const baseline = buildProviderDraft(providers, providerConfig.worker || {}, providerConfig.local_models || {})
    const payload = buildProviderSettingsPayload(providerDraft, baseline)
    const ok = window.confirm('保存 agent / provider 默认设置到 config.toml？')
    if (!ok) return
    run('provider-settings-save', async () => {
      const result = await post('/api/providers/settings', payload)
      setProviderSaveResult(result.settings || result)
      if (result.providers) setProviders(result.providers)
      setProviderConfig({
        worker: result.worker || {},
        local_models: result.local_models || {},
      })
      setProviderDraft(buildProviderDraft(result.providers || providers, result.worker || {}, result.local_models || {}))
      refreshLaunchOptions()
    })
  }

  const launchSummary = useMemo(
    () => summarizeLaunchSelection(launch.task_prefix, launchOptions, showHistoricalLaunch),
    [launch.task_prefix, launchOptions, showHistoricalLaunch],
  )
  const visibleLaunchPrefixes = showHistoricalLaunch
    ? [...(launchOptions.prefixes || []), ...(launchOptions.historical_prefixes || [])]
    : (launchOptions.prefixes || [])
  const visibleLaunchTasks = showHistoricalLaunch
    ? [...(launchOptions.tasks || []), ...(launchOptions.historical_tasks || [])]
    : (launchOptions.tasks || [])

  const providerOptions = providers.length > 0 ? providers : [
    { provider_id: 'codex54', model: 'gpt-5.4' },
    { provider_id: 'codex55', model: 'gpt-5.5' },
    { provider_id: 'claude', model: 'claude' },
    { provider_id: 'qwen_local', model: 'local' },
  ]

  return (
    <div className="supervisor-panel">
      <div className="supervisor-panel__grid">
        <KV label="状态" value={supervisor.status || 'none'} />
        <KV label="阶段" value={supervisor.phase || '--'} />
        <KV label="策略" value={policy.name || '--'} />
        <KV label="截图" value={`${evidence.screenshot_count || 0}`} />
        <KV label="报告" value={`${evidence.report_count || 0}`} />
        <KV label="变更路径" value={`${evidence.changed_path_count || 0}`} />
        <KV label="Checkpoint" value={checkpoint.status || '--'} />
        <KV label="Backup" value={backup.status || '--'} />
        <KV label="Git 周期" value={longrun.git_cadence || '--'} />
        <KV label="结束后" value={longrun.completion_policy || '--'} />
        <KV label="长跑时长" value={runtimeElapsed ? formatDuration(runtimeElapsed) : '--'} />
        <KV label="最后更新" value={formatTime(runtime.updated_at) || '--'} />
      </div>
      <RunVisibility runtime={runtime} elapsed={runtimeElapsed} />
      <AuditAndAdvisory audit={landingAuditSummary} advisory={requirementAlignmentAdvisory} />
      {(supervisor.stop_reason || checkpoint.reason) && (
        <div className="supervisor-panel__reason">{supervisor.stop_reason || checkpoint.reason}</div>
      )}
      <div className="supervisor-panel__actions">
        {supervisor.running && (
          <button disabled={!!busy} onClick={() => run('stop-supervisor', () => post('/api/supervisor/stop', { reason: 'stopped from board' }))}>停止监工</button>
        )}
        {runtime.run_id && runtime.running && (
          <button disabled={!!busy} onClick={() => run('stop-run', () => post(`/api/runs/${encodeURIComponent(runtime.run_id)}/stop`, { reason: 'stopped from board' }))}>停止当前 Run</button>
        )}
        <button disabled={!!busy} onClick={() => run('checkpoint-dry-run', () => post('/api/supervisor/checkpoint', { message: 'checkpoint: supervisor verified work' }))}>Checkpoint 预检</button>
        <button disabled={!!busy} onClick={() => run('source-backup', () => post('/api/supervisor/backup', {}))}>源码冷备份</button>
      </div>
      <InteractionFreezeZone className="supervisor-launch" setInteractionHold={setInteractionHold}>
        <div className="supervisor-launch__head">
          <strong>指定任务启动</strong>
          <span>{paused ? '交互中，实时刷新已暂停' : '先注册缺失任务，再 dry-run，最后启动'}</span>
        </div>
        <div className="supervisor-launch__grid">
          <label>
            <span>task prefix</span>
            <input
              list="orchx-launch-task-options"
              value={launch.task_prefix}
              onChange={event => updateLaunch('task_prefix', event.target.value)}
              placeholder="输入或选择，例如 example-s1"
              spellCheck="false"
            />
            <datalist id="orchx-launch-task-options">
              {visibleLaunchPrefixes.slice(0, 120).map(item => (
                <option key={`prefix-${item.prefix}`} value={item.prefix}>
                  {`${item.sprint ? `s${item.sprint} · ` : ''}${item.registered_count || 0} registered / ${item.configured_only_count || 0} configured-only`}
                </option>
              ))}
              {visibleLaunchTasks.slice(0, 300).map(item => (
                <option key={`task-${item.id}`} value={item.id}>
                  {`${item.sprint ? `s${item.sprint} · ` : ''}${item.registered ? item.status : '未注册'} · ${item.title || item.source || ''}`}
                </option>
              ))}
            </datalist>
          </label>
          <label>
            <span>provider</span>
            <select value={launch.provider} onChange={event => updateLaunch('provider', event.target.value)}>
              <option value="">default</option>
              {providerOptions.map(provider => (
                <option key={provider.provider_id} value={provider.provider_id}>
                  {provider.provider_id}{provider.role ? ` · ${provider.role}` : ''}{provider.model ? ` · ${provider.model}` : ''}
                </option>
              ))}
            </select>
          </label>
          <label>
            <span>mode</span>
            <select value={launch.mode} onChange={event => updateLaunch('mode', event.target.value)}>
              <option value="supervisor">Supervisor 监工</option>
              <option value="autopilot">Autopilot 自动驾驶</option>
            </select>
          </label>
          <label>
            <span>parallel</span>
            <input type="number" min="1" max="4" value={launch.parallel} onChange={event => updateLaunch('parallel', event.target.value)} />
          </label>
          <label>
            <span>budget hours</span>
            <input type="number" min="0.1" max="12" step="0.25" value={launch.budget_hours} onChange={event => updateLaunch('budget_hours', event.target.value)} />
          </label>
          <label>
            <span>stop on</span>
            <select value={launch.stop_on} onChange={event => updateLaunch('stop_on', event.target.value)}>
              <option value="failure">failure</option>
              <option value="critical">critical</option>
              <option value="none">none</option>
            </select>
          </label>
          <label>
            <span>git cadence</span>
            <select value={launch.git_cadence} onChange={event => updateLaunch('git_cadence', event.target.value)}>
              <option value="off">off</option>
              <option value="per-task">按任务</option>
              <option value="timed">按时间</option>
            </select>
          </label>
          <label>
            <span>git minutes</span>
            <input type="number" min="1" max="1440" step="5" value={launch.git_cadence_minutes} onChange={event => updateLaunch('git_cadence_minutes', event.target.value)} />
          </label>
          <label>
            <span>after cards done</span>
            <select value={launch.completion_policy} onChange={event => updateLaunch('completion_policy', event.target.value)}>
              <option value="stop">停止</option>
              <option value="residual-tasks">制定遗留任务卡</option>
              <option value="continue-project">按项目定位续跑</option>
            </select>
          </label>
          <label>
            <span>launch scope</span>
            <button type="button" onClick={toggleShowHistoricalLaunch}>
              {showHistoricalLaunch ? 'hide historical' : `show historical (${launchOptions.summary?.historical_task_count || 0})`}
            </button>
          </label>
        </div>
        {launchSummary && (
          <div className={`supervisor-launch__hint supervisor-launch__hint--${launchSummary.tone}`}>
            {launchSummary.text}
          </div>
        )}
        <div className="supervisor-launch__actions">
          <button disabled={!!busy} onClick={() => registerMission(true)}>注册预演</button>
          <button disabled={!!busy || !launchSummary?.canRegister} onClick={() => registerMission(false)}>注册缺失任务</button>
          <button disabled={!!busy} onClick={() => submitLaunch(true)}>预演计划</button>
          <button disabled={!!busy || autopilot.running || supervisor.running} onClick={() => submitLaunch(false)}>
            {launch.mode === 'supervisor' ? '启动监工长跑' : '启动长跑'}
          </button>
          {autopilot.running && (
            <button disabled={!!busy} onClick={() => run('stop-autopilot', () => post('/api/autopilot/stop'))}>停止自动驾驶</button>
          )}
          <span className={`supervisor-launch__save supervisor-launch__save--${launchSaveStatus}`}>
            {launchSaveStatusText(launchSaveStatus)}
            {launchSaveError ? `: ${launchSaveError}` : ''}
          </span>
        </div>
        {registrationResult && (
          <pre className={`supervisor-launch__result supervisor-launch__result--${registrationResult.status === 'applied' || registrationResult.status === 'ok' ? 'ok' : 'warn'}`}>
{[
  `registration ${registrationResult.dry_run ? 'dry-run' : 'apply'} status=${registrationResult.status || '--'}`,
  `configured=${registrationResult.counts?.configured ?? '--'} existing=${registrationResult.counts?.existing ?? '--'} registerable=${registrationResult.counts?.registerable ?? '--'}`,
  registrationResult.applied_task_ids?.length ? `applied: ${registrationResult.applied_task_ids.join(', ')}` : '',
  registrationResult.missing_from_mission?.length ? `missing from mission: ${registrationResult.missing_from_mission.join(', ')}` : '',
  registrationResult.error || '',
].filter(Boolean).join('\n')}
          </pre>
        )}
        {launchResult && (
          <pre className={`supervisor-launch__result supervisor-launch__result--${launchResult.status === 'ok' ? 'ok' : 'warn'}`}>
{[
  `${launchResult.dry_run ? 'dry-run' : 'start'} ${launchResult.status || ''} exit=${launchResult.exit_code ?? '--'}`,
  launchResult.matched_task_count != null ? `matched registered tasks: ${launchResult.matched_task_count}` : '',
  launchResult.git_cadence ? `git cadence: ${launchResult.git_cadence} (${launchResult.git_cadence_minutes || 60}m)` : '',
  launchResult.completion_policy ? `after cards done: ${launchResult.completion_policy}` : '',
  launchResult.command_label || '',
  launchResult.stdout || '',
  launchResult.stderr || '',
].filter(Boolean).join('\n')}
          </pre>
        )}
        <ProviderSettingsPanel
          providers={providerOptions}
          providerConfig={providerConfig}
          draft={providerDraft}
          setDraft={setProviderDraft}
          busy={busy}
          onSave={saveProviderSettings}
          result={providerSaveResult}
        />
      </InteractionFreezeZone>
    </div>
  )
}

function InteractionFreezeZone({ className, setInteractionHold, children }) {
  const [releaseTimer, setReleaseTimer] = useState(null)

  const hold = () => {
    if (releaseTimer) window.clearTimeout(releaseTimer)
    setReleaseTimer(null)
    setInteractionHold(true)
  }

  const releaseSoon = () => {
    if (releaseTimer) window.clearTimeout(releaseTimer)
    const timer = window.setTimeout(() => {
      setInteractionHold(false)
      setReleaseTimer(null)
    }, 800)
    setReleaseTimer(timer)
  }

  useEffect(() => () => {
    if (releaseTimer) window.clearTimeout(releaseTimer)
  }, [releaseTimer])

  return (
    <div
      className={className}
      onFocusCapture={hold}
      onBlurCapture={releaseSoon}
      onMouseEnter={hold}
      onMouseLeave={releaseSoon}
      onPointerDownCapture={hold}
    >
      {children}
    </div>
  )
}

function fetchLaunchOptions(projectId, setProviders, setLaunchOptions, setProviderConfig, setProviderDraft, isCancelled, onPreferences) {
  fetch(monitorApiPath('/api/autopilot/launch-options', projectId), { cache: 'no-store', headers: monitorHeaders() })
      .then(res => (res.ok ? res.json() : null))
      .then(data => {
        if (!isCancelled() && data) {
          if (data.providers) setProviders(data.providers)
          setProviderConfig({
            worker: data.worker || {},
            local_models: data.local_models || {},
          })
          setProviderDraft(buildProviderDraft(data.providers || [], data.worker || {}, data.local_models || {}))
          setLaunchOptions({
            tasks: data.tasks || [],
            prefixes: data.prefixes || [],
            historical_tasks: data.historical_tasks || [],
            historical_prefixes: data.historical_prefixes || [],
            recommended_prefixes: data.recommended_prefixes || [],
            active_sprint: data.active_sprint || '',
            summary: data.summary || {},
          })
          if (onPreferences) onPreferences(data.launch_preferences || null, data.preferences_source || '')
        }
      })
      .catch(() => {
        if (!isCancelled()) {
          setProviders([])
          setProviderConfig({ worker: {}, local_models: {} })
          setProviderDraft(null)
          setLaunchOptions({ tasks: [], prefixes: [], historical_tasks: [], historical_prefixes: [], recommended_prefixes: [], active_sprint: '', summary: {} })
          if (onPreferences) onPreferences(null, '')
        }
      })
}

function launchStateFromPreferences(preferences) {
  return {
    task_prefix: String(preferences?.task_prefix || ''),
    provider: String(preferences?.provider || ''),
    mode: String(preferences?.mode || 'supervisor'),
    parallel: String(preferences?.parallel ?? 1),
    budget_hours: String(preferences?.budget_hours ?? 3),
    stop_on: String(preferences?.stop_on || 'none'),
    git_cadence: String(preferences?.git_cadence || 'off'),
    git_cadence_minutes: String(preferences?.git_cadence_minutes ?? 60),
    completion_policy: String(preferences?.completion_policy || 'stop'),
  }
}

function normalizeLaunchPreferencePayload(source, showHistorical) {
  return {
    task_prefix: String(source?.task_prefix || '').trim(),
    provider: String(source?.provider || '').trim(),
    mode: String(source?.mode || 'supervisor'),
    parallel: Number(source?.parallel || 1),
    budget_hours: Number(source?.budget_hours || 3),
    stop_on: String(source?.stop_on || (source?.mode === 'autopilot' ? 'failure' : 'none')),
    git_cadence: String(source?.git_cadence || 'off'),
    git_cadence_minutes: Number(source?.git_cadence_minutes || 60),
    completion_policy: String(source?.completion_policy || 'stop'),
    show_historical: !!showHistorical,
  }
}

function launchSaveStatusText(status) {
  if (status === 'loading') return '读取设置'
  if (status === 'dirty') return '未保存'
  if (status === 'saving') return '保存中'
  if (status === 'failed') return '保存失败'
  return '已保存'
}

function useNowTick(intervalMs) {
  const [tick, setTick] = useState(() => Date.now())
  useEffect(() => {
    const id = window.setInterval(() => setTick(Date.now()), intervalMs)
    return () => window.clearInterval(id)
  }, [intervalMs])
  return tick
}

function runtimeElapsedSeconds(runtime, nowTick) {
  const started = Date.parse(runtime?.started_at || '')
  if (!started || Number.isNaN(started)) return Number(runtime?.elapsed_seconds || 0)
  return Math.max(0, Math.floor((nowTick - started) / 1000))
}

function formatDuration(totalSeconds) {
  const seconds = Math.max(0, Number(totalSeconds || 0))
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor((seconds % 3600) / 60)
  const rest = Math.floor(seconds % 60)
  if (hours > 0) return `${hours}h ${String(minutes).padStart(2, '0')}m`
  if (minutes > 0) return `${minutes}m ${String(rest).padStart(2, '0')}s`
  return `${rest}s`
}

function buildProviderDraft(providers, worker, localModels) {
  const router = worker?.router || {}
  const providerMap = {}
  ;(providers || []).forEach(provider => {
    const providerId = provider.provider_id
    if (!providerId) return
    providerMap[providerId] = {
      provider_id: providerId,
      model: provider.model || '',
      reasoning_effort: provider.reasoning_effort || '',
      reasoning_summary: provider.reasoning_summary || '',
      permission_mode: provider.permission_mode || '',
      enabled: provider.enabled !== false,
    }
  })
  return {
    default_provider: worker?.default_provider || '',
    local_models_enabled: !!localModels?.enabled,
    router: {
      enabled: !!router.enabled,
      implementation_provider: router.implementation_provider || '',
      high_risk_provider: router.high_risk_provider || '',
      review_provider: router.review_provider || '',
      concurrent_provider: router.concurrent_provider || '',
    },
    providers: providerMap,
  }
}

function ProviderSettingsPanel({ providers, providerConfig, draft, setDraft, busy, onSave, result }) {
  const providerIds = (providers || []).map(provider => provider.provider_id).filter(Boolean)
  const worker = providerConfig.worker || {}
  if (!draft) {
    return (
      <div className="provider-settings provider-settings--empty">
        <strong>Agent / provider 设置</strong>
        <span>正在读取配置...</span>
      </div>
    )
  }

  const update = (path, value) => {
    setDraft(current => setDraftPath(current || {}, path, value))
  }

  return (
    <details className="provider-settings">
      <summary>
        <span>Agent / 模型默认设置</span>
        <strong>{worker.default_provider || draft.default_provider || 'default'}</strong>
      </summary>
      <div className="provider-settings__grid">
        <label>
          <span>默认 provider</span>
          <select value={draft.default_provider || ''} onChange={event => update(['default_provider'], event.target.value)}>
            <option value="">legacy default</option>
            {providerIds.map(providerId => <option key={providerId} value={providerId}>{providerId}</option>)}
          </select>
        </label>
        <label className="provider-settings__check">
          <input
            type="checkbox"
            checked={!!draft.local_models_enabled}
            onChange={event => update(['local_models_enabled'], event.target.checked)}
          />
          <span>启用本地模型 provider</span>
        </label>
        <label className="provider-settings__check">
          <input
            type="checkbox"
            checked={!!draft.router?.enabled}
            onChange={event => update(['router', 'enabled'], event.target.checked)}
          />
          <span>启用 worker router</span>
        </label>
      </div>
      <div className="provider-settings__routes">
        <ProviderRouteSelect label="普通实现" value={draft.router?.implementation_provider} providerIds={providerIds} onChange={value => update(['router', 'implementation_provider'], value)} />
        <ProviderRouteSelect label="高风险审查" value={draft.router?.high_risk_provider} providerIds={providerIds} onChange={value => update(['router', 'high_risk_provider'], value)} />
        <ProviderRouteSelect label="Review / verifier" value={draft.router?.review_provider} providerIds={providerIds} onChange={value => update(['router', 'review_provider'], value)} />
        <ProviderRouteSelect label="并发 worker" value={draft.router?.concurrent_provider} providerIds={providerIds} onChange={value => update(['router', 'concurrent_provider'], value)} />
      </div>
      <div className="provider-settings__providers">
        {(providers || []).map(provider => (
          <ProviderModelRow
            key={provider.provider_id}
            provider={provider}
            value={draft.providers?.[provider.provider_id] || {}}
            onChange={(key, value) => update(['providers', provider.provider_id, key], value)}
          />
        ))}
      </div>
      <div className="provider-settings__actions">
        <button disabled={!!busy} onClick={onSave}>保存 provider 设置</button>
        {result && (
          <span>{result.changed ? `已写入 ${result.changed_keys?.length || 0} 项` : '配置无变化'}</span>
        )}
      </div>
    </details>
  )
}

function ProviderRouteSelect({ label, value, providerIds, onChange }) {
  return (
    <label>
      <span>{label}</span>
      <select value={value || ''} onChange={event => onChange(event.target.value)}>
        <option value="">--</option>
        {providerIds.map(providerId => <option key={providerId} value={providerId}>{providerId}</option>)}
      </select>
    </label>
  )
}

function ProviderModelRow({ provider, value, onChange }) {
  const adapter = provider.adapter || ''
  const modelOptions = modelOptionsForProvider(provider, value.model || '')
  return (
    <div className="provider-settings__provider">
      <div>
        <strong>{provider.provider_id}</strong>
        <span>{adapter || '--'}{provider.local_provider ? ` · ${provider.local_provider}` : ''}{provider.role ? ` · ${provider.role}` : ''}</span>
      </div>
      <label>
        <span>model</span>
        <select value={value.model || ''} onChange={event => onChange('model', event.target.value)}>
          <option value="">--</option>
          {modelOptions.map(model => <option key={model} value={model}>{model}</option>)}
        </select>
      </label>
      {adapter === 'codex' && (
        <>
          <label>
            <span>reasoning</span>
            <select value={value.reasoning_effort || ''} onChange={event => onChange('reasoning_effort', event.target.value)}>
              <option value="">--</option>
              <option value="low">low</option>
              <option value="medium">medium</option>
              <option value="high">high</option>
              <option value="xhigh">xhigh</option>
            </select>
          </label>
          <label>
            <span>summary</span>
            <select value={value.reasoning_summary || ''} onChange={event => onChange('reasoning_summary', event.target.value)}>
              <option value="">--</option>
              <option value="auto">auto</option>
              <option value="detailed">detailed</option>
              <option value="none">none</option>
            </select>
          </label>
        </>
      )}
      {adapter === 'claude' && (
        <label>
          <span>permission</span>
          <select value={value.permission_mode || ''} onChange={event => onChange('permission_mode', event.target.value)}>
            <option value="">--</option>
            <option value="bypassPermissions">bypassPermissions</option>
            <option value="acceptEdits">acceptEdits</option>
            <option value="default">default</option>
          </select>
        </label>
      )}
      <label className="provider-settings__check provider-settings__check--compact">
        <input type="checkbox" checked={value.enabled !== false} onChange={event => onChange('enabled', event.target.checked)} />
        <span>enabled</span>
      </label>
    </div>
  )
}

function modelOptionsForProvider(provider, currentValue) {
  const adapter = provider.adapter || ''
  const localProvider = provider.local_provider || ''
  const options = []
  if (adapter === 'codex' && localProvider) {
    options.push('qwen3.6:latest', 'qwen3.6-coder:latest', 'qwen3-coder:latest', 'deepseek-coder:latest', 'llama3.1:latest')
  } else if (adapter === 'codex') {
    options.push('gpt-5.5', 'gpt-5.4', 'gpt-5.3-codex', 'gpt-5.3-codex-spark', 'gpt-5.2')
  } else if (adapter === 'claude') {
    options.push('claude-opus-4-7', 'claude-sonnet-4-6', 'claude-opus-4-6', 'claude-sonnet-4-5')
  }
  const current = String(currentValue || '').trim()
  if (current && !options.includes(current)) options.unshift(current)
  return options
}

function setDraftPath(current, path, value) {
  const next = Array.isArray(current) ? [...current] : { ...current }
  let cursor = next
  path.forEach((part, index) => {
    if (index === path.length - 1) {
      cursor[part] = value
      return
    }
    const existing = cursor[part]
    cursor[part] = existing && typeof existing === 'object' && !Array.isArray(existing) ? { ...existing } : {}
    cursor = cursor[part]
  })
  return next
}

function buildProviderSettingsPayload(draft, baseline) {
  const payload = {}
  if ((draft.default_provider || '') !== (baseline.default_provider || '')) {
    payload.default_provider = draft.default_provider || ''
  }
  if (!!draft.local_models_enabled !== !!baseline.local_models_enabled) {
    payload.local_models_enabled = !!draft.local_models_enabled
  }
  const router = {}
  ;['enabled', 'implementation_provider', 'high_risk_provider', 'review_provider', 'concurrent_provider'].forEach(key => {
    const current = key === 'enabled' ? !!draft.router?.[key] : (draft.router?.[key] || '')
    const before = key === 'enabled' ? !!baseline.router?.[key] : (baseline.router?.[key] || '')
    if (current !== before) router[key] = current
  })
  if (Object.keys(router).length) payload.router = router

  const providers = {}
  const draftProviders = draft.providers || {}
  const baselineProviders = baseline.providers || {}
  Object.keys(draftProviders).forEach(providerId => {
    const providerPatch = {}
    ;['model', 'reasoning_effort', 'reasoning_summary', 'permission_mode', 'enabled'].forEach(key => {
      const current = key === 'enabled' ? draftProviders[providerId]?.[key] !== false : (draftProviders[providerId]?.[key] || '')
      const before = key === 'enabled' ? baselineProviders[providerId]?.[key] !== false : (baselineProviders[providerId]?.[key] || '')
      if (current !== before) providerPatch[key] = current
    })
    if (Object.keys(providerPatch).length) providers[providerId] = providerPatch
  })
  if (Object.keys(providers).length) payload.providers = providers
  return payload
}

function summarizeLaunchSelection(value, launchOptions, includeHistorical = false) {
  const text = String(value || '').trim()
  if (!text) return null
  const tasks = includeHistorical
    ? [...(launchOptions.tasks || []), ...(launchOptions.historical_tasks || [])]
    : (launchOptions.tasks || [])
  const matches = tasks.filter(item => String(item.id || '').startsWith(text))
  if (!matches.length) {
    const historicalMatches = (launchOptions.historical_tasks || []).filter(item => String(item.id || '').startsWith(text))
    if (historicalMatches.length) {
      return { tone: 'warn', canRegister: false, text: `只匹配到 ${historicalMatches.length} 个历史任务；打开 show historical 才能预演，当前战情不会默认启动历史任务。` }
    }
    return { tone: 'warn', canRegister: false, text: '没有匹配的任务或 sprint 模块；请先确认任务卡已写入 config.toml / state/tasks.json。' }
  }
  const registered = matches.filter(item => item.registered).length
  const configuredOnly = matches.length - registered
  const exact = matches.find(item => item.id === text)
  if (exact && !exact.registered) {
    return { tone: 'warn', canRegister: true, text: `${exact.id} 已在 config.toml 中声明，但尚未注册到 state/tasks.json，长跑启动会被阻断。` }
  }
  if (registered === 0 && configuredOnly > 0) {
    return { tone: 'warn', canRegister: true, text: `匹配 ${configuredOnly} 个 config 模块，但 0 个已注册任务；需要先注册任务状态。` }
  }
  if (configuredOnly > 0) {
    return { tone: 'warn', canRegister: true, text: `匹配 ${registered} 个已注册任务，另有 ${configuredOnly} 个 config-only 模块；长跑只会启动已注册部分。` }
  }
  return { tone: 'ok', canRegister: false, text: `匹配 ${registered} 个已注册任务，可先预演再启动。` }
}

function KV({ label, value }) {
  return (
    <div className="supervisor-panel__kv">
      <span>{label}</span>
      <strong>{value}</strong>
    </div>
  )
}

function RunVisibility({ runtime, elapsed }) {
  if (!runtime?.run_id) return null
  return (
    <div className={`supervisor-panel__runtime ${runtime.stale_reason ? 'supervisor-panel__runtime--stale' : ''}`}>
      <strong>{runtime.mode || 'run'} · {runtime.run_id}</strong>
      <span>started {formatTime(runtime.started_at) || '--'} · elapsed {elapsed ? formatDuration(elapsed) : '--'} · updated {formatTime(runtime.updated_at) || '--'}</span>
      {runtime.stale_reason && <span>stale: {runtime.stale_reason}</span>}
    </div>
  )
}

function AuditAndAdvisory({ audit, advisory }) {
  const checklist = advisory?.checklist || []
  const style = advisory?.engineering_style || {}
  const stylePrinciples = style?.principles || []
  return (
    <div className="supervisor-panel__audit-row">
      <div className="supervisor-panel__audit-card">
        <strong>Landing audit</strong>
        <span>tasks={audit.task_count ?? 0} changed={audit.changed_task_count ?? 0} sync_ok={audit.sync_back_ok ?? 0}</span>
        <span>critical={audit.critical ?? 0} warning={audit.warning ?? 0} screenshots={audit.screenshot_count ?? 0}</span>
        {audit.error && <span>{audit.error}</span>}
      </div>
      <div className="supervisor-panel__audit-card">
        <strong>需求对齐提醒 · {advisory?.mode || 'static_checklist'}</strong>
        {advisory?.provider_id && <span>provider={advisory.provider_id}{advisory.active_provider_id ? ' active' : ' inactive'}</span>}
        {advisory?.message && <span>{advisory.message}</span>}
        <span>{checklist[0] || 'Compare original requirement, task goal, actual changes, and evidence before approval.'}</span>
        {style.enabled !== false && (
          <span>工程风格: {stylePrinciples.slice(0, 3).map(item => item.label || item.id || item).join(' / ')}</span>
        )}
      </div>
    </div>
  )
}

function RiskPanel({ board, busy, run, post }) {
  const riskScope = board.risk_scope || {}
  const risks = useMemo(() => [
    ...(board.alerts || []).map(item => ({ ...item, kind: 'alert' })),
    ...(board.change_requests || []).map(item => ({ ...item, kind: 'change_request', message: item.reason, title: item.task_id })),
    ...(board.interventions || []).map(item => ({ ...item, kind: 'intervention', title: item.task_id, message: item.message })),
    ...(board.agent_requests || []).map(item => ({
      ...item,
      kind: 'agent_request',
      title: item.request_type || item.task_id,
      message: item.summary || item.reason,
    })),
  ], [board])

  if (risks.length === 0) {
    return (
      <div className="risk-list">
        {riskScope.hidden_signal_count > 0 && (
          <div className="risk-scope-note">
            <strong>当前范围无风险</strong>
            <span>已折叠 {riskScope.hidden_signal_count} 个历史/已关闭信号。</span>
          </div>
        )}
        <div className="board-empty">暂无当前风险信号</div>
      </div>
    )
  }
  return (
    <div className="risk-list">
      {riskScope.hidden_signal_count > 0 && (
        <div className="risk-scope-note">
          <strong>{riskScope.mode === 'current-run' ? '当前长跑视图' : '风险视图'}</strong>
          <span>
            显示 {riskScope.visible_signal_count || risks.length} 个相关信号，折叠 {riskScope.hidden_signal_count} 个历史/已关闭信号
            {riskScope.prefixes?.length ? ` · ${riskScope.prefixes.join(', ')}` : ''}
          </span>
        </div>
      )}
      {risks.slice(0, 10).map((item, index) => (
        <article className="risk-item" key={`${item.kind}-${item.id || item.task_id || index}`}>
          <div className="risk-item__top">
            <span>{item.kind}</span>
            <strong>{item.title || item.task_id || '系统'}</strong>
          </div>
          <p>{item.message || '无消息'}</p>
          {item.kind === 'intervention' && item.id && (
            <button disabled={!!busy} onClick={() => run(`resolve-${item.id}`, () => post(`/api/interventions/${encodeURIComponent(item.id)}/resolve`, { resolution: 'resolved from board' }))}>
              设为已处理
            </button>
          )}
          {item.kind === 'agent_request' && item.id && (
            <div className="risk-item__actions">
              {item.request_type === 'scope_expansion_request' && item.status === 'open' && (
                <button disabled={!!busy} onClick={() => run(`accept-${item.id}`, () => post(`/api/requests/${encodeURIComponent(item.id)}/accept`, { reason: 'scope expansion approved from board' }))}>
                  批准扩域（下轮重试）
                </button>
              )}
              {item.status === 'open' && item.request_type !== 'scope_expansion_request' && (
                <button disabled={!!busy} onClick={() => {
                  const owner = window.prompt('路由给哪个 owner task / lane？', item.target_module || '')
                  if (owner) run(`route-${item.id}`, () => post(`/api/requests/${encodeURIComponent(item.id)}/route`, { owner }))
                }}>
                  路由
                </button>
              )}
              {item.status === 'answered' && (
                <button disabled={!!busy} onClick={() => run(`accept-${item.id}`, () => post(`/api/requests/${encodeURIComponent(item.id)}/accept`, { reason: 'accepted from board' }))}>
                  接受
                </button>
              )}
              <button disabled={!!busy} onClick={() => run(`reject-${item.id}`, () => post(`/api/requests/${encodeURIComponent(item.id)}/reject`, { reason: 'rejected from board' }))}>
                驳回
              </button>
              <button disabled={!!busy} onClick={() => run(`resolve-${item.id}`, () => post(`/api/requests/${encodeURIComponent(item.id)}/resolve`, { resolution: 'resolved from board' }))}>
                设为已处理
              </button>
            </div>
          )}
        </article>
      ))}
      {board.autopilot?.running && (
        <button className="board-stop" disabled={!!busy} onClick={() => run('stop-autopilot', () => post('/api/autopilot/stop'))}>停止自动驾驶</button>
      )}
    </div>
  )
}

function EventDock({ events, logs, onSelectWorker }) {
  return (
    <div className="event-dock">
      <div>
        {events.length === 0 ? <div className="board-empty">暂无事件</div> : events.slice(0, 12).map((event, index) => (
          <div className="event-line" key={`${event.timestamp}-${index}`}>
            <span>{formatTime(event.timestamp) || '--'}</span>
            <strong>{event.kind}</strong>
            <p>{event.message}</p>
          </div>
        ))}
      </div>
      <div>
        {logs.length === 0 ? <div className="board-empty">暂无日志</div> : logs.map(log => (
          <button
            type="button"
            className="event-line event-line--button"
            key={log.name}
            onClick={() => onSelectWorker?.({
              name: workerIdFromLogName(log.name),
              status: 'historical',
              log_name: log.name,
            })}
          >
            <span>{formatTime(log.updated_at) || '--'}</span>
            <strong>{log.name}</strong>
            <p>{log.last_line || '暂无输出'}</p>
          </button>
        ))}
      </div>
    </div>
  )
}

function workerIdFromLogName(name) {
  const text = String(name || '').trim()
  return text.endsWith('.log') ? text.slice(0, -4) : text
}
