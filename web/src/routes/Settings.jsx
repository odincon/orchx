import ViewHeader from '../components/ViewHeader'

const SURFACED = [
  ['Board', '当前 run/sprint 视野、风险队列、任务审批、worker 摘要、事件流。'],
  ['Longrun launch', 'task prefix/provider/parallel/budget/stop_on、git cadence、结束后策略。'],
  ['Provider settings', 'default provider、worker router、模型、reasoning、Claude permission、本地模型开关。'],
  ['Tasks', '任务列表、状态/verify/owner/priority 过滤、任务详情和 DAG 图。'],
  ['Workers', 'worker 注册/删除、worker audit、provider 可用性和证据摘要。'],
  ['Profile', 'workspace/profile/sprint 信息和 active sprint 切换。'],
  ['Checkpoint/backup', 'Supervisor 面板提供 checkpoint 预检和源码冷备份入口。'],
]

const GAPS = [
  ['Doctor / preflight', 'CLI 已有 provider、sandbox、remote preflight；UI 还没有独立探测和失败解释页。'],
  ['Planning / Architect', 'planning、architect draft/apply/run 已在 CLI；UI 还没有完整 proposal 审阅、批准、物化流程。'],
  ['Knowledge / shadow', 'shadow build/query/impact/context 和 knowledge build/search 仍主要在 CLI。'],
  ['Stage audit', 'stage-audit、audit-shape、audit-acceptance 没有独立 UI，只通过报告/事件间接出现。'],
  ['Reports / artifacts', 'stop summaries、autopilot/supervisor/planning reports、证据 artifact 没有统一浏览器。'],
  ['Agent requests', '请求/路由/回答/决策 API 存在；Board 只显示风险队列，缺少完整 inbox。'],
  ['Checkpoint apply', 'UI 只做预检；真正 git commit/apply 仍在 CLI，避免误提交。'],
  ['Config surface', 'monitor auth、workspace map、trace hidden payload、shadow limits 还没有安全编辑 UI。'],
]

export default function Settings() {
  return (
    <div className="view">
      <ViewHeader title="settings / capability coverage" subtitle="OrchX control-plane features surfaced in UI vs CLI-only gaps" />
      <div className="view__body">
        <div className="settings-grid">
          <CoverageBlock title="UI 已呈现" tone="pass" items={SURFACED} />
          <CoverageBlock title="尚未完整呈现" tone="warn" items={GAPS} />
        </div>
      </div>
    </div>
  )
}

function CoverageBlock({ title, items, tone }) {
  return (
    <section className={`settings-card settings-card--${tone}`}>
      <h2>{title}</h2>
      <div className="settings-card__list">
        {items.map(([name, description]) => (
          <article key={name}>
            <strong>{name}</strong>
            <p>{description}</p>
          </article>
        ))}
      </div>
    </section>
  )
}
