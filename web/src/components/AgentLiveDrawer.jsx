import { useState } from 'react'
import StatusChip from './StatusChip'
import { useWorkerLive } from '../hooks/useWorkerLive'
import { formatTime } from '../utils'

const TABS = [
  { key: 'timeline', label: '时间线' },
  { key: 'trace', label: '模型流' },
  { key: 'log', label: '实时日志' },
  { key: 'writes', label: '落盘变化' },
  { key: 'evidence', label: '证据' },
]

export default function AgentLiveDrawer({ worker, projectId = '', onClose }) {
  const workerId = worker?.worker_id || worker?.name || ''
  const [showHiddenTrace, setShowHiddenTrace] = useState(false)
  const { timeline, events, connection, error } = useWorkerLive(workerId, projectId, showHiddenTrace)
  const [tab, setTab] = useState(TABS[0].key)
  const task = timeline.task?.id ? timeline.task : worker
  const tracePolicy = timeline.trace || {}
  const hiddenPreviewAllowed = tracePolicy.hidden_payload_preview_allowed !== false
  const workerStatus = timeline.worker?.status || worker?.status || 'unknown'
  const streamState = timeline.stream_state || {}
  const workerActive = streamState.worker_active ?? ['claimed', 'in_progress', 'running'].includes(workerStatus)
  const streamLabel = connection === 'live'
    ? (workerActive ? '实时运行' : '流已连接 / 历史状态')
    : connection

  return (
    <aside className="agent-live" aria-label="Agent 实时直播">
      <div className="agent-live__head">
        <div>
          <div className="board-kicker">Agent 实时直播</div>
          <h2>{workerId || 'worker'}</h2>
          <div className="agent-live__sub">
            <StatusChip status={workerStatus} />
            <span>{task?.task_id || task?.id || '无任务'}</span>
            {(worker?.provider_id || worker?.adapter || worker?.model || timeline.worker?.provider_id || timeline.worker?.adapter || timeline.worker?.model) && (
              <span>
                {worker.provider_id || timeline.worker?.provider_id || worker.adapter || timeline.worker?.adapter}
                {(worker.model || timeline.worker?.model) ? ` · ${worker.model || timeline.worker?.model}` : ''}
                {(worker.local_provider || timeline.worker?.local_provider) ? ` · ${worker.local_provider || timeline.worker?.local_provider}` : ''}
                {(worker.provider_role || timeline.worker?.provider_role) ? ` · ${worker.provider_role || timeline.worker?.provider_role}` : ''}
              </span>
            )}
            {(worker?.boundary_grade || timeline.worker?.boundary_grade) && (
              <span>{worker.boundary_grade || timeline.worker?.boundary_grade}{(worker.jail_enabled || timeline.worker?.jail_enabled) === '1' ? ' · jail' : ''}</span>
            )}
            <span className={`board-dot ${workerActive && connection === 'live' ? 'live' : connection}`} />
            <span>{streamLabel}</span>
          </div>
        </div>
        <button className="agent-live__close" onClick={onClose} aria-label="关闭实时抽屉">关闭</button>
      </div>

      <div className="agent-live__tabs">
        {TABS.map(item => (
          <button key={item.key} className={item.key === tab ? 'active' : ''} onClick={() => setTab(item.key)}>
            {item.label}
          </button>
        ))}
      </div>

      {tab === 'trace' && (
        <label className="agent-live__toggle">
          <input
            type="checkbox"
            checked={showHiddenTrace}
            disabled={!hiddenPreviewAllowed}
            onChange={(event) => setShowHiddenTrace(event.target.checked)}
          />
          <span>
            显示 raw hidden trace payload
            {!hiddenPreviewAllowed ? '（配置未开启）' : ''}
          </span>
        </label>
      )}

      {error && <div className="agent-live__error">{error}</div>}

      <div className="agent-live__body">
        {tab === 'timeline' && <TimelinePanel events={events} lifecycle={timeline.lifecycle || []} progress={timeline.progress || []} />}
        {tab === 'trace' && <TracePanel trace={timeline.trace || {}} showHiddenTrace={showHiddenTrace} />}
        {tab === 'log' && <LogPanel log={timeline.log || {}} />}
        {tab === 'writes' && <WritesPanel writes={timeline.writes || []} />}
        {tab === 'evidence' && <EvidencePanel evidence={timeline.evidence || {}} />}
      </div>
    </aside>
  )
}

function TracePanel({ trace, showHiddenTrace }) {
  const events = trace.events || []
  const files = trace.files || []
  const counts = trace.event_counts || {}
  const countText = Object.entries(counts)
    .map(([key, value]) => `${key}:${value}`)
    .join(' / ')
  return (
    <div className="agent-live__trace">
      <div className="agent-live__notice">
        展示 provider 已输出的文本、工具事件和 trace 预览；raw hidden payload 默认不展示。
        {' '}全量 trace 已落盘：{trace.trace_dir || '暂无 trace 目录'}。当前显示 {events.length} / {trace.total_events || 0} 条。
        {' '}raw events: {trace.raw_event_recording_enabled === false ? 'off' : 'on'}。
        {trace.hidden_payload_events ? ` hidden payload 事件 ${trace.hidden_payload_events} 条，当前${showHiddenTrace ? '已请求显示' : '已隐藏'}` : ''}
      </div>
      {countText && <div className="agent-live__chips">{countText}</div>}
      {files.length > 0 && (
        <div className="agent-live__files">
          {files.map(file => (
            <div key={file.path || file.name}>
              <strong>{file.name}</strong>
              <span>{file.line_count || 0} 行 · {file.path}</span>
            </div>
          ))}
        </div>
      )}
      {events.length === 0 ? (
        <div className="board-empty">暂无模型流 trace；旧 worker 可能只有普通日志。</div>
      ) : (
        <div className="agent-live__list agent-live__list--trace">
          {events.slice().reverse().map((item, index) => (
            <article className={`agent-live__row agent-live__trace-row agent-live__trace-row--${item.event_type || 'raw'}`} key={`${item.source_file}-${item.seq || index}`}>
              <div className="agent-live__row-top">
                <strong>{item.event_type || 'raw'} #{item.seq || '?'}</strong>
                <span>{formatTime(item.timestamp) || item.source_file || '--'}</span>
              </div>
              {item.hidden_payload_redacted && <div className="agent-live__redacted">hidden trace payload hidden by monitor toggle</div>}
              {item.summary && <p>{item.summary}</p>}
              {item.payload_preview && <pre>{item.payload_preview}</pre>}
            </article>
          ))}
        </div>
      )}
    </div>
  )
}

function TimelinePanel({ events, lifecycle, progress }) {
  const rows = [
    ...events,
    ...progress.map(item => ({ kind: 'progress', ...item })),
    ...lifecycle.map(item => ({ ...item, kind: 'lifecycle', summary: item.detail || item.status })),
  ]
    .sort((a, b) => String(b.timestamp || '').localeCompare(String(a.timestamp || '')))
    .slice(0, 220)

  if (rows.length === 0) return <div className="board-empty">暂无实时事件</div>
  return (
    <div className="agent-live__list">
      {rows.map((item, index) => (
        <article className="agent-live__row" key={`${item.kind}-${item.seq || item.line_no || index}`}>
          <div className="agent-live__row-top">
            <strong>{item.kind || item.event_kind || '事件'}</strong>
            <span>{formatTime(item.timestamp) || (item.line_no ? `第 ${item.line_no} 行` : '--')}</span>
          </div>
          <p>{item.summary || item.detail || item.status || item.text || '收到事件'}</p>
        </article>
      ))}
    </div>
  )
}

function LogPanel({ log }) {
  const lines = log.tail || []
  if (lines.length === 0) return <div className="board-empty">暂无日志输出</div>
  return (
    <>
      <div className="agent-live__notice">
        全量日志已落盘；当前仅展示最近 {lines.length} 行{log.view_truncated ? ` / 共 ${log.total_lines || 0} 行` : ''}。
      </div>
      <pre className="agent-live__log">
        {lines.map((line, index) => `${(log.start_line || 1) + index} ${line}`).join('\n')}
      </pre>
    </>
  )
}

function WritesPanel({ writes }) {
  if (writes.length === 0) return <div className="board-empty">暂无 write_scope 落盘变化</div>
  return (
    <div className="agent-live__list">
      {writes.map(item => (
        <article className="agent-live__row" key={item.path}>
          <div className="agent-live__row-top">
            <strong>{item.status || (item.changed_in_task ? '本轮已变更' : (item.exists ? '当前存在' : '缺失'))}</strong>
            <span>{item.size || 0} 字节</span>
          </div>
          <p className={item.changed_in_task ? 'changed' : (item.exists ? 'exists' : '')}>{item.path}</p>
          <small>{formatTime(item.mtime) || '--'}</small>
        </article>
      ))}
    </div>
  )
}

function EvidencePanel({ evidence }) {
  const rows = evidence.evidence || []
  const runReceipt = evidence.run_receipt || {}
  const syncReceipt = evidence.sync_back_receipt || {}
  const bugfixReceipt = evidence.bugfix_receipt || {}
  const patchShape = evidence.patch_shape_report || {}
  const artifactManifest = evidence.artifact_manifest || {}
  const patchFindings = patchShape.findings || []
  return (
    <div className="agent-live__evidence">
      <div className="agent-live__kv"><span>任务</span><strong>{evidence.task_id || '--'}</strong></div>
      <div className="agent-live__kv"><span>状态</span><strong>{evidence.status || '--'}</strong></div>
      <div className="agent-live__kv"><span>验证</span><strong>{evidence.verify_status || '--'}</strong></div>
      <div className="agent-live__kv"><span>证据</span><strong>{rows.length}</strong></div>
      <div className="agent-live__kv"><span>Run receipt</span><strong>{runReceipt.status || '--'}</strong></div>
      <div className="agent-live__kv">
        <span>Provider</span>
        <strong>
          {[runReceipt.provider_id, runReceipt.model, runReceipt.local_provider, runReceipt.provider_role].filter(Boolean).join(' · ') || '--'}
        </strong>
      </div>
      <div className="agent-live__kv"><span>边界</span><strong>{runReceipt.boundary_grade || '--'}</strong></div>
      <div className="agent-live__kv"><span>Sync allowed</span><strong>{String(runReceipt.can_sync_back ?? '--')}</strong></div>
      <div className="agent-live__kv"><span>Sync-back</span><strong>{syncReceipt.status || '--'}</strong></div>
      <div className="agent-live__kv"><span>Bugfix receipt</span><strong>{bugfixReceipt.status || '--'}</strong></div>
      <div className="agent-live__kv">
        <span>Patch-shape</span>
        <strong>
          {patchShape.status || '--'}
          {patchShape.status ? ` · C${patchShape.critical_count || 0}/W${patchShape.warning_count || 0}` : ''}
        </strong>
      </div>
      <div className="agent-live__kv"><span>Artifacts</span><strong>{artifactManifest.artifact_count ?? '--'}</strong></div>
      <div className="agent-live__kv"><span>Context pack</span><strong>{runReceipt.context_pack || '--'}</strong></div>
      {patchFindings.length > 0 && (
        <div className="agent-live__list">
          {patchFindings.slice(0, 5).map((item, index) => (
            <article className="agent-live__row" key={`patch-${index}`}>
              <div className="agent-live__row-top">
                <strong>{item.severity || 'finding'} · {item.category || 'patch_shape'}</strong>
                <span>{item.path || '--'}{item.line ? `:${item.line}` : ''}</span>
              </div>
              <p>{item.message || item.evidence || 'patch-shape finding'}</p>
            </article>
          ))}
        </div>
      )}
      {rows.length === 0 ? (
        <div className="board-empty">暂无证据记录</div>
      ) : (
        <div className="agent-live__list">
          {rows.map((item, index) => (
            <article className="agent-live__row" key={index}>
              <p>{typeof item === 'string' ? item : JSON.stringify(item)}</p>
            </article>
          ))}
        </div>
      )}
    </div>
  )
}
