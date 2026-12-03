export function formatTime(value) {
  if (!value) return '--'
  const d = new Date(value)
  if (isNaN(d.getTime())) return value
  return new Intl.DateTimeFormat('zh-CN', {
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  }).format(d)
}

export function statusBadge(status) {
  const map = {
    in_progress: 'badge-blue',
    claimed: 'badge-blue',
    running: 'badge-blue',
    ready: 'badge-green',
    review: 'badge-amber',
    verified: 'badge-green',
    merged: 'badge-green',
    draft: 'badge-muted',
    blocked: 'badge-red',
    failed: 'badge-red',
    rejected: 'badge-red',
    queued: 'badge-blue',
    pending: 'badge-amber',
    frozen: 'badge-red',
    changes_requested: 'badge-amber',
    superseded: 'badge-muted',
    skipped: 'badge-muted',
    failing: 'badge-red',
    fail: 'badge-red',
    control_plane_blocked: 'badge-red',
    pass: 'badge-green',
    unknown: 'badge-muted',
  }
  return map[status] || 'badge-muted'
}
