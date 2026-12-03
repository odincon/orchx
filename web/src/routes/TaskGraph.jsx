import { useMemo } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import ViewHeader from '../components/ViewHeader'
import { useTasks } from '../hooks/orchxHooks'

const NODE_W = 180
const NODE_H = 54
const H_GAP = 48
const V_GAP = 16
const PAD = 24

function statusColor(status) {
  switch (status) {
    case 'verified':
    case 'merged':
    case 'done':
      return 'var(--pass)'
    case 'review':
      return 'var(--warn)'
    case 'blocked':
    case 'failed':
    case 'rejected':
      return 'var(--block)'
    case 'in_progress':
    case 'running':
    case 'claimed':
    case 'queued':
    case 'ready':
      return 'var(--info)'
    default:
      return 'var(--border-2)'
  }
}

/**
 * Simple layered DAG layout (Sugiyama-lite).
 * - layer(v) = longest path length from any root to v (among edges we keep)
 * - nodes inside a layer keep insertion order
 * - edges only drawn when both endpoints exist; cycles detected and broken
 */
function layoutTasks(tasks) {
  if (tasks.length === 0) return null

  const idSet = new Set(tasks.map(t => t.id))
  const byId = new Map(tasks.map(t => [t.id, t]))

  // Build adjacency (parent -> children) using depends_on (dep -> task)
  const parents = new Map() // id -> [depIds]
  const children = new Map() // id -> [taskIds]
  tasks.forEach(t => {
    parents.set(t.id, [])
    children.set(t.id, [])
  })
  tasks.forEach(t => {
    ;(t.depends_on || []).forEach(dep => {
      if (idSet.has(dep) && dep !== t.id) {
        parents.get(t.id).push(dep)
        children.get(dep).push(t.id)
      }
    })
  })

  // Break cycles with DFS: any back-edge gets dropped from the layout edge set
  const color = new Map() // 0 white, 1 gray, 2 black
  tasks.forEach(t => color.set(t.id, 0))
  const liveEdges = [] // [from, to] acyclic

  const visit = (id) => {
    color.set(id, 1)
    for (const child of children.get(id)) {
      const c = color.get(child)
      if (c === 0) {
        liveEdges.push([id, child])
        visit(child)
      } else if (c === 2) {
        liveEdges.push([id, child])
      }
      // c === 1 -> back edge, drop
    }
    color.set(id, 2)
  }
  tasks.forEach(t => {
    if (color.get(t.id) === 0) visit(t.id)
  })

  // Recompute parent/child maps on live edges
  const liveParents = new Map(tasks.map(t => [t.id, []]))
  const liveChildren = new Map(tasks.map(t => [t.id, []]))
  liveEdges.forEach(([from, to]) => {
    liveChildren.get(from).push(to)
    liveParents.get(to).push(from)
  })

  // Topological sort (Kahn)
  const indeg = new Map()
  tasks.forEach(t => indeg.set(t.id, liveParents.get(t.id).length))
  const queue = tasks.filter(t => indeg.get(t.id) === 0).map(t => t.id)
  const layer = new Map()
  tasks.forEach(t => layer.set(t.id, 0))

  const order = []
  while (queue.length) {
    const id = queue.shift()
    order.push(id)
    for (const child of liveChildren.get(id)) {
      layer.set(child, Math.max(layer.get(child), layer.get(id) + 1))
      indeg.set(child, indeg.get(child) - 1)
      if (indeg.get(child) === 0) queue.push(child)
    }
  }

  // Group by layer (preserving first-seen order)
  const layers = []
  for (const t of tasks) {
    const L = layer.get(t.id)
    if (!layers[L]) layers[L] = []
    layers[L].push(t.id)
  }

  // Position each node
  const pos = new Map()
  let totalHeight = 0
  layers.forEach((ids, L) => {
    const x = PAD + L * (NODE_W + H_GAP)
    ids.forEach((id, i) => {
      const y = PAD + i * (NODE_H + V_GAP)
      pos.set(id, { x, y })
    })
    const layerH = PAD + ids.length * (NODE_H + V_GAP)
    if (layerH > totalHeight) totalHeight = layerH
  })

  const width = PAD + layers.length * (NODE_W + H_GAP)
  const height = totalHeight + PAD

  const nodes = tasks.map(t => ({
    id: t.id,
    task: t,
    x: pos.get(t.id).x,
    y: pos.get(t.id).y,
  }))

  const edges = liveEdges.map(([from, to]) => {
    const a = pos.get(from)
    const b = pos.get(to)
    const ax = a.x + NODE_W
    const ay = a.y + NODE_H / 2
    const bx = b.x
    const by = b.y + NODE_H / 2
    // cubic bezier control points
    const dx = Math.max(24, (bx - ax) / 2)
    const path = `M ${ax} ${ay} C ${ax + dx} ${ay}, ${bx - dx} ${by}, ${bx} ${by}`
    return { from, to, path }
  })

  return { nodes, edges, width, height, byId, order }
}

function truncate(s, n) {
  if (!s) return ''
  return s.length > n ? s.slice(0, n - 1) + '…' : s
}

export default function TaskGraph() {
  const tasks = useTasks()
  const navigate = useNavigate()
  const layout = useMemo(() => layoutTasks(tasks), [tasks])

  return (
    <div className="view">
      <ViewHeader
        title="tasks / graph"
        subtitle={`${tasks.length} tasks · layered DAG (depends_on)`}
        actions={<Link to="/debug/tasks" className="kbd">list ←</Link>}
      />
      <div className="view__body" style={{ padding: 0 }}>
        {!layout ? (
          <div className="empty" style={{ margin: 'var(--sp-4)' }}>
            <span className="empty__title">no tasks</span>
            <span>graph renders once tasks.json has entries.</span>
          </div>
        ) : (
          <div style={{ overflow: 'auto', height: '100%' }}>
            <svg
              width={layout.width}
              height={layout.height}
              style={{ display: 'block', background: 'var(--bg-0)' }}
            >
              <defs>
                <marker
                  id="arrow"
                  viewBox="0 0 10 10"
                  refX="9"
                  refY="5"
                  markerUnits="strokeWidth"
                  markerWidth="6"
                  markerHeight="6"
                  orient="auto"
                >
                  <path d="M 0 0 L 10 5 L 0 10 z" fill="var(--border-2)" />
                </marker>
              </defs>

              {layout.edges.map((e, i) => (
                <path
                  key={i}
                  d={e.path}
                  fill="none"
                  stroke="var(--border-2)"
                  strokeWidth="1"
                  markerEnd="url(#arrow)"
                />
              ))}

              {layout.nodes.map(n => {
                const color = statusColor(n.task.status)
                const pulsing = n.task.status === 'blocked'
                return (
                  <g
                    key={n.id}
                    transform={`translate(${n.x}, ${n.y})`}
                    style={{ cursor: 'pointer' }}
                    onClick={() => navigate(`/debug/tasks/${encodeURIComponent(n.id)}`)}
                  >
                    <rect
                      width={NODE_W}
                      height={NODE_H}
                      fill="var(--bg-1)"
                      stroke={color}
                      strokeWidth={pulsing ? 2 : 1}
                    >
                      {pulsing && (
                        <animate
                          attributeName="stroke-opacity"
                          values="1;0.3;1"
                          dur="1.5s"
                          repeatCount="indefinite"
                        />
                      )}
                    </rect>
                    <text
                      x={8}
                      y={18}
                      fill="var(--fg-0)"
                      fontFamily="var(--font-mono)"
                      fontSize="12"
                      fontWeight="600"
                    >
                      {truncate(n.id, 22)}
                    </text>
                    <text
                      x={8}
                      y={34}
                      fill="var(--fg-2)"
                      fontFamily="var(--font-mono)"
                      fontSize="10"
                    >
                      {truncate(n.task.title || '', 26)}
                    </text>
                    <text
                      x={8}
                      y={48}
                      fill={color}
                      fontFamily="var(--font-mono)"
                      fontSize="10"
                      fontWeight="600"
                    >
                      [{(n.task.status || '').toUpperCase().slice(0, 10)}]
                    </text>
                  </g>
                )
              })}
            </svg>
          </div>
        )}
      </div>
    </div>
  )
}
