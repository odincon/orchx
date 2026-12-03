/**
 * Map task / verify status to a fixed-width chip class + label.
 */
const STATUS_MAP = {
  // task status
  draft:       { cls: 'muted', label: '草稿' },
  queued:      { cls: 'info',  label: '队列' },
  pending:     { cls: 'warn',  label: '待定' },
  ready:       { cls: 'info',  label: '就绪' },
  claimed:     { cls: 'info',  label: '已领' },
  in_progress: { cls: 'info',  label: '运行' },
  running:     { cls: 'info',  label: '运行' },
  review:      { cls: 'warn',  label: '待审' },
  verified:    { cls: 'pass',  label: '通过' },
  merged:      { cls: 'pass',  label: '合并' },
  done:        { cls: 'pass',  label: '完成' },
  blocked:     { cls: 'block', label: '阻塞' },
  failed:      { cls: 'block', label: '失败' },
  frozen:      { cls: 'block', label: '冻结' },
  rejected:    { cls: 'block', label: '拒绝' },
  superseded:  { cls: 'muted', label: '替代' },
  skipped:     { cls: 'muted', label: '跳过' },
  changes_requested: { cls: 'warn', label: '待改' },
  // verify status
  unverified:  { cls: 'muted', label: '未验' },
  failing:     { cls: 'block', label: '失败' },
  fail:        { cls: 'block', label: '失败' },
  control_plane_blocked: { cls: 'block', label: '控阻' },
  pass:        { cls: 'pass',  label: '通过' },
  ok:          { cls: 'pass',  label: '正常' },
  unknown:     { cls: 'muted', label: '未知' },
}

export default function StatusChip({ status, children, title }) {
  const key = (status || '').toLowerCase()
  const entry = STATUS_MAP[key] || { cls: 'muted', label: (children || status || '—').toString().slice(0, 6).toUpperCase() }
  return (
    <span className={`chip chip--${entry.cls}`} title={title || status}>
      [{entry.label.trim()}]
    </span>
  )
}
