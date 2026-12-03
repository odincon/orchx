import { useEffect, useState } from 'react'
import { Routes, Route, Navigate, useNavigate } from 'react-router-dom'
import Sidebar from './components/Sidebar'
import StatusBar from './components/StatusBar'
import OrchXProvider from './hooks/OrchXProvider'
import { useConnection } from './hooks/orchxHooks'

import Board from './routes/Board'
import Dashboard from './routes/Dashboard'
import Tasks from './routes/Tasks'
import TaskDetail from './routes/TaskDetail'
import TaskGraph from './routes/TaskGraph'
import Workers from './routes/Workers'
import WorkerAudit from './routes/WorkerAudit'
import Events from './routes/Events'
import Brief from './routes/Brief'
import Autopilot from './routes/Autopilot'
import ProfileView from './routes/Profile'
import Settings from './routes/Settings'

const HOTKEYS = {
  d: '/',
  t: '/debug/tasks',
  g: '/debug/tasks/graph',
  w: '/debug/workers',
  u: '/debug/workers/audit',
  e: '/debug/events',
  b: '/debug/brief',
  a: '/debug/autopilot',
  p: '/debug/profile',
  s: '/debug/settings',
}

function Hotkeys({ onHelp }) {
  const navigate = useNavigate()
  useEffect(() => {
    let leader = false
    let leaderTimer = null

    const handler = (e) => {
      const tag = (e.target?.tagName || '').toLowerCase()
      if (tag === 'input' || tag === 'textarea' || e.target?.isContentEditable) return
      if (e.metaKey || e.ctrlKey || e.altKey) return

      if (e.key === '?') {
        onHelp()
        e.preventDefault()
        return
      }

      if (leader) {
        const dest = HOTKEYS[e.key.toLowerCase()]
        leader = false
        clearTimeout(leaderTimer)
        if (dest) {
          navigate(dest)
          e.preventDefault()
        }
        return
      }

      if (e.key.toLowerCase() === 'g') {
        leader = true
        leaderTimer = setTimeout(() => { leader = false }, 800)
        e.preventDefault()
      }
    }

    window.addEventListener('keydown', handler)
    return () => window.removeEventListener('keydown', handler)
  }, [navigate, onHelp])
  return null
}

function ConnectionBanner() {
  const { connState, refresh } = useConnection()
  if (connState !== 'error') return null
  return (
    <div className="banner banner--error">
      <span>⚠ backend disconnected — showing last snapshot</span>
      <button onClick={refresh}>retry</button>
    </div>
  )
}

function Cheatsheet({ onClose }) {
  return (
    <div className="cheat-overlay" onClick={onClose}>
      <div className="cheat-panel" onClick={e => e.stopPropagation()}>
        <h3># keyboard</h3>
        <div className="cheat-list">
          <span className="kbd">g d</span><span>board</span>
          <span className="kbd">g t</span><span>tasks</span>
          <span className="kbd">g g</span><span>task graph</span>
          <span className="kbd">g w</span><span>workers</span>
          <span className="kbd">g u</span><span>worker audit</span>
          <span className="kbd">g e</span><span>events</span>
          <span className="kbd">g b</span><span>brief</span>
          <span className="kbd">g a</span><span>autopilot</span>
          <span className="kbd">g p</span><span>profile</span>
          <span className="kbd">g s</span><span>settings</span>
          <span className="kbd">?</span><span>this panel</span>
          <span className="kbd">esc</span><span>close</span>
        </div>
      </div>
    </div>
  )
}

function Shell() {
  const [cheat, setCheat] = useState(false)

  useEffect(() => {
    const esc = (e) => { if (e.key === 'Escape') setCheat(false) }
    window.addEventListener('keydown', esc)
    return () => window.removeEventListener('keydown', esc)
  }, [])

  return (
    <div className="shell">
      <aside className="shell__side"><Sidebar /></aside>
      <main className="shell__main">
        <ConnectionBanner />
        <Routes>
          <Route path="/debug" element={<Dashboard />} />
          <Route path="/debug/tasks" element={<Tasks />} />
          <Route path="/debug/tasks/graph" element={<TaskGraph />} />
          <Route path="/debug/tasks/:id" element={<TaskDetail />} />
          <Route path="/debug/workers" element={<Workers />} />
          <Route path="/debug/workers/audit" element={<WorkerAudit />} />
          <Route path="/debug/events" element={<Events />} />
          <Route path="/debug/brief" element={<Brief />} />
          <Route path="/debug/autopilot" element={<Autopilot />} />
          <Route path="/debug/profile" element={<ProfileView />} />
          <Route path="/debug/settings" element={<Settings />} />
          <Route path="/tasks/*" element={<Navigate to="/debug/tasks" replace />} />
          <Route path="/workers" element={<Navigate to="/debug/workers" replace />} />
          <Route path="/events" element={<Navigate to="/debug/events" replace />} />
          <Route path="/brief" element={<Navigate to="/debug/brief" replace />} />
          <Route path="/autopilot" element={<Navigate to="/debug/autopilot" replace />} />
          <Route path="/profile" element={<Navigate to="/debug/profile" replace />} />
          <Route path="/settings" element={<Navigate to="/debug/settings" replace />} />
          <Route path="*" element={<Navigate to="/debug" replace />} />
        </Routes>
      </main>
      <div className="shell__bar"><StatusBar /></div>
      <Hotkeys onHelp={() => setCheat(true)} />
      {cheat && <Cheatsheet onClose={() => setCheat(false)} />}
    </div>
  )
}

export default function App() {
  return (
    <Routes>
      <Route path="/" element={<Board />} />
      <Route path="/debug/*" element={<OrchXProvider><Shell /></OrchXProvider>} />
      <Route path="/tasks/*" element={<Navigate to="/debug/tasks" replace />} />
      <Route path="/workers" element={<Navigate to="/debug/workers" replace />} />
      <Route path="/events" element={<Navigate to="/debug/events" replace />} />
      <Route path="/brief" element={<Navigate to="/debug/brief" replace />} />
      <Route path="/autopilot" element={<Navigate to="/debug/autopilot" replace />} />
      <Route path="/profile" element={<Navigate to="/debug/profile" replace />} />
      <Route path="/settings" element={<Navigate to="/debug/settings" replace />} />
      <Route path="*" element={<Navigate to="/" replace />} />
    </Routes>
  )
}
