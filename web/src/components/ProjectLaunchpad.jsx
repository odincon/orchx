import { useEffect, useState } from 'react'
import { monitorHeaders } from '../hooks/useBoardStream'

const EMPTY_INSPECTION = null

export default function ProjectLaunchpad({ open, canCreate, onClose, onProjectReady }) {
  const [path, setPath] = useState('')
  const [label, setLabel] = useState('')
  const [objective, setObjective] = useState('')
  const [listing, setListing] = useState(null)
  const [inspection, setInspection] = useState(EMPTY_INSPECTION)
  const [project, setProject] = useState(null)
  const [proposal, setProposal] = useState(null)
  const [busy, setBusy] = useState('')
  const [error, setError] = useState('')

  useEffect(() => {
    if (open && canCreate && !listing) {
      browse('')
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, canCreate])

  if (!open) return null

  const run = async (labelText, fn) => {
    setBusy(labelText)
    setError('')
    try {
      await fn()
    } catch (err) {
      setError(err.message || String(err))
    } finally {
      setBusy('')
    }
  }

  async function browse(nextPath) {
    const query = nextPath ? `?path=${encodeURIComponent(nextPath)}` : ''
    const res = await fetch(`/api/local/fs/list${query}`, { headers: monitorHeaders(), cache: 'no-store' })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    setListing(data.listing)
    setPath(data.listing.path)
  }

  async function inspect() {
    const res = await fetch('/api/projects/inspect', {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ workspace_path: path }),
    })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    setInspection(data.inspection)
    if (!label) setLabel(data.inspection.workspace_name || '')
  }

  async function createProject() {
    const res = await fetch('/api/projects', {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ workspace_path: path, label }),
    })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    setProject(data.project)
    setInspection(data.inspection || inspection)
    onProjectReady?.(data.project)
  }

  async function draft() {
    const target = project
    if (!target?.id) throw new Error('请先创建项目 wrapper')
    const res = await fetch(`/api/projects/${encodeURIComponent(target.id)}/architect/draft`, {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ workspace_path: path, objective }),
    })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    setProposal(data.proposal)
  }

  return (
    <div className="launchpad-overlay" role="dialog" aria-modal="true" aria-label="新建 OrchX 项目">
      <div className="launchpad">
        <div className="launchpad__head">
          <div>
            <div className="board-kicker">Project Launchpad</div>
            <h2>新建项目 / 启动任务草案</h2>
          </div>
          <button onClick={onClose}>关闭</button>
        </div>

        {!canCreate ? (
          <div className="launchpad__blocked">
            当前是局域网访问。为了避免服务器文件系统被探测，新建项目和路径浏览只允许本机 loopback 打开。
          </div>
        ) : (
          <div className="launchpad__body">
            <section>
              <h3>1. 选择工作区</h3>
              <div className="launchpad__row">
                <input value={path} onChange={event => setPath(event.target.value)} placeholder="/home/user/project" />
                <button disabled={!!busy} onClick={() => run('browse', () => browse(path))}>浏览</button>
                <button disabled={!!busy || !path} onClick={() => run('inspect', inspect)}>分析</button>
              </div>
              {listing && (
                <div className="launchpad__browser">
                  {listing.parent && <button onClick={() => run('browse-parent', () => browse(listing.parent))}>..</button>}
                  {listing.entries.filter(item => item.is_dir).slice(0, 80).map(item => (
                    <button key={item.path} onClick={() => run(`browse-${item.name}`, () => browse(item.path))}>
                      {item.name}
                    </button>
                  ))}
                </div>
              )}
            </section>

            <section>
              <h3>2. 分析结果</h3>
              {!inspection ? (
                <div className="board-empty">还没有分析工作区</div>
              ) : (
                <InspectionSummary inspection={inspection} />
              )}
            </section>

            <section>
              <h3>3. 生成草案</h3>
              <div className="launchpad__row">
                <input value={label} onChange={event => setLabel(event.target.value)} placeholder="项目显示名称" />
                <button disabled={!!busy || !inspection} onClick={() => run('create', createProject)}>
                  {project ? '已创建' : '创建 wrapper'}
                </button>
              </div>
              <textarea
                value={objective}
                onChange={event => setObjective(event.target.value)}
                placeholder="输入宏观目标，例如：分析当前项目并提出 MVP 收敛任务"
              />
              <button disabled={!!busy || !project || !objective.trim()} onClick={() => run('draft', draft)}>
                生成 Architect 草案
              </button>
            </section>

            {proposal && <ProposalSummary proposal={proposal} />}
            {error && <div className="board-error">{error}</div>}
          </div>
        )}
      </div>
    </div>
  )
}

function InspectionSummary({ inspection }) {
  return (
    <div className="launchpad__summary">
      <div><strong>工作区</strong><span>{inspection.workspace_path}</span></div>
      <div><strong>技术栈</strong><span>{inspection.stacks?.join(', ') || 'unknown'}</span></div>
      <div><strong>Git</strong><span>{inspection.git?.is_repo ? `${inspection.git.branch} · ${inspection.git.status_count} changes` : '不是 git repo'}</span></div>
      <div><strong>隔离 worktree</strong><span>{inspection.isolated_worktree_ready ? '可用' : '需要 git repo'}</span></div>
      <div><strong>建议测试</strong><span>{inspection.suggested_tests?.join(', ') || '未发现'}</span></div>
      {inspection.risks?.length > 0 && (
        <div><strong>风险</strong><span>{inspection.risks.join(' / ')}</span></div>
      )}
    </div>
  )
}

function ProposalSummary({ proposal }) {
  const tasks = proposal.tasks || []
  return (
    <section className="launchpad__proposal">
      <h3>草案结果</h3>
      <div className="launchpad__summary">
        <div><strong>Proposal</strong><span>{proposal.proposal_id}</span></div>
        <div><strong>任务数</strong><span>{proposal.summary?.task_count || tasks.length}</span></div>
        <div><strong>自动落盘数</strong><span>{proposal.summary?.auto_apply_count || 0}（本轮不会自动 apply）</span></div>
      </div>
      <div className="launchpad__tasks">
        {tasks.map(item => (
          <article key={item.task_id}>
            <div>
              <strong>{item.task_id}</strong>
              <span>{item.template_id} · {item.risk?.level}</span>
            </div>
            <p>{item.task?.goal}</p>
          </article>
        ))}
      </div>
    </section>
  )
}
