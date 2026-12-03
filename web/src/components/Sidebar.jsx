import { NavLink } from 'react-router-dom'

const NAV = [
  { to: '/', label: 'board', icon: '▮', key: '1', end: true },
  { to: '/debug/tasks',     label: 'tasks',     icon: '≡', key: '2' },
  { to: '/debug/tasks/graph', label: 'graph',   icon: '◇', key: '3' },
  { to: '/debug/workers',   label: 'workers',   icon: '◉', key: '4' },
  { to: '/debug/workers/audit', label: 'audit', icon: '◎', key: 'u' },
  { to: '/debug/events',    label: 'events',    icon: '↻', key: '5' },
  { to: '/debug/brief',     label: 'brief',     icon: '✎', key: '6' },
  { to: '/debug/autopilot', label: 'autopilot', icon: '◈', key: '7' },
  { to: '/debug/profile',   label: 'profile',   icon: '⎔', key: '8' },
  { to: '/debug/settings',  label: 'settings',  icon: '⚙', key: '9' },
]

export default function Sidebar() {
  return (
    <>
      <div className="side-brand">
        <span className="side-brand__mark">OrchX</span>
        <span className="side-brand__meta">// control</span>
      </div>

      <nav className="side-nav" aria-label="primary">
        <div className="side-nav__section">supervise</div>
        {NAV.slice(0, 1).map(item => (
          <NavItem key={item.to} {...item} />
        ))}

        <div className="side-nav__section">debug</div>
        {NAV.slice(1, 6).map(item => (
          <NavItem key={item.to} {...item} />
        ))}

        <div className="side-nav__section">advanced</div>
        {NAV.slice(6).map(item => (
          <NavItem key={item.to} {...item} />
        ))}
      </nav>

      <div className="side-foot">
        <span>v0.1.0</span>
        <span>?  help</span>
      </div>
    </>
  )
}

function NavItem({ to, label, icon, key: kbd, end }) {
  return (
    <NavLink
      to={to}
      end={end}
      className={({ isActive }) => `side-nav__item${isActive ? ' is-active' : ''}`}
    >
      <span className="side-nav__icon">{icon}</span>
      <span>{label}</span>
      <span className="side-nav__key">{kbd}</span>
    </NavLink>
  )
}
