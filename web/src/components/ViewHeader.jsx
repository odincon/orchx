export default function ViewHeader({ title, subtitle, actions }) {
  return (
    <div className="view__header">
      <div style={{ display: 'flex', alignItems: 'baseline' }}>
        <span className="view__title">{title}</span>
        {subtitle && <span className="view__subtitle">{subtitle}</span>}
      </div>
      {actions && <div className="view__actions">{actions}</div>}
    </div>
  )
}
