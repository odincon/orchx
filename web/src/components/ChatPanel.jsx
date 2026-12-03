import { useState, useEffect, useRef } from 'react'
import { IconSend } from './Icons'
import { formatTime } from '../utils'

/**
 * ChatPanel — left column of the Command Center.
 *
 * All orchestration happens via natural language:
 *   "帮我审一下 backend"     →  generates brief + tasks
 *   "/status"               →  shows current status
 *   "/run 查看状态"          →  runs a quick command
 *   "调整执行模式为快速推进"  →  updates brief field
 */

const SLASH_COMMANDS = {
  '/status': '显示当前项目状态摘要',
  '/workers': '列出所有执行者',
  '/run': '执行快速脚本命令 (例如 /run 查看状态)',
  '/brief': '显示当前 brief',
  '/submit': '提交当前 brief 给 OrchX 开始执行',
  '/save': '保存当前 brief 为草案',
  '/help': '显示可用命令列表',
}

export default function ChatPanel({ snapshot, onSubmit, onAssist, onExec }) {
  const brief = snapshot.manager?.brief || {}
  const commands = snapshot.manager?.commands || []
  const summary = snapshot.summary || {}
  const workers = snapshot.workers || []
  const profile = snapshot.project?.profile || {}

  const [input, setInput] = useState('')
  const [busy, setBusy] = useState(false)
  const [messages, setMessages] = useState([])
  const welcomeSent = useRef(false)
  // Track current brief form state (synced from server + assistant updates)
  const [formState, setFormState] = useState({
    project_name: '',
    project_path: '',
    objective: '',
    requirements: '',
    constraints: '',
    execution_mode: 'balanced',
  })

  const threadRef = useRef(null)
  const inputRef = useRef(null)

  // Send welcome message once snapshot arrives
  useEffect(() => {
    if (!welcomeSent.current && snapshot.generated_at) {
      welcomeSent.current = true
      const p = snapshot.project?.profile || {}
      const w = snapshot.workers || []
      setMessages([{
        role: 'system',
        content: `OrchX Command Center 已就绪。\n\n当前画像: ${p.name || '默认'} · Sprint ${p.active_sprint || 1}\n执行者: ${w.length} 人\n\n直接用自然语言告诉我你想做什么，或者输入 /help 查看快捷命令。`,
        ts: new Date().toISOString(),
      }])
    }
  }, [snapshot.generated_at, snapshot.project, snapshot.workers])

  // Sync server brief into formState (only on first load / when not dirty)
  useEffect(() => {
    if (brief.project_name !== undefined) {
      setFormState(prev => ({
        project_name: brief.project_name || prev.project_name || '',
        project_path: brief.project_path || prev.project_path || '',
        objective: brief.objective || prev.objective || '',
        requirements: brief.requirements || prev.requirements || '',
        constraints: brief.constraints || prev.constraints || '',
        execution_mode: brief.execution_mode || prev.execution_mode || 'balanced',
      }))
    }
  }, [brief.project_name, brief.project_path, brief.objective, brief.requirements, brief.constraints, brief.execution_mode])

  // Auto-scroll to bottom
  useEffect(() => {
    if (threadRef.current) {
      threadRef.current.scrollTop = threadRef.current.scrollHeight
    }
  }, [messages, busy])

  const addMsg = (role, content) => {
    setMessages(prev => [...prev, { role, content, ts: new Date().toISOString() }])
  }

  // Handle slash commands locally
  const handleSlash = async (text) => {
    const parts = text.trim().split(/\s+/)
    const cmd = parts[0].toLowerCase()
    const arg = parts.slice(1).join(' ')

    switch (cmd) {
      case '/help':
        addMsg('system', Object.entries(SLASH_COMMANDS).map(([k, v]) => `${k}  —  ${v}`).join('\n'))
        return true

      case '/status': {
        const s = summary
        const statusText = [
          `📊 项目: ${brief.project_name || '未命名'}`,
          `🎯 目标: ${brief.objective || '未设定'}`,
          `📋 任务: ${s.task_count || 0} 个 (${s.status_counts?.in_progress || 0} 执行中)`,
          `👥 团队: ${s.total_workers || 0} 人 (${s.active_workers || 0} 活跃)`,
          `⚠️ 风险: ${s.alert_count || 0} 个`,
          `状态: ${s.healthy ? '✅ 健康' : '⚠️ 需要关注'}`,
        ].join('\n')
        addMsg('system', statusText)
        return true
      }

      case '/workers': {
        if (workers.length === 0) {
          addMsg('system', '当前没有执行者。')
        } else {
          const lines = workers.map(w => {
            const statusEmoji = { idle: '⚪', claimed: '🔵', in_progress: '🔵', running: '🔵', review: '🟡' }
            return `${statusEmoji[w.status] || '⚪'} ${w.name} (${w.role}) — ${w.status}${w.task_id && w.task_id !== '—' ? ` · 任务: ${w.task_id}` : ''}`
          })
          addMsg('system', lines.join('\n'))
        }
        return true
      }

      case '/brief': {
        const b = formState
        addMsg('system', [
          `项目: ${b.project_name || '—'}`,
          `路径: ${b.project_path || '—'}`,
          `目标: ${b.objective || '—'}`,
          `需求: ${b.requirements || '—'}`,
          `约束: ${b.constraints || '—'}`,
          `模式: ${b.execution_mode}`,
          `状态: ${brief.status || 'draft'}`,
        ].join('\n'))
        return true
      }

      case '/submit': {
        addMsg('user', '/submit')
        setBusy(true)
        try {
          const result = await onSubmit(formState, 'queued')
          const dispatch = result?.dispatch
          if (dispatch?.state === 'started') {
            addMsg('system', `🚀 已启动 Sprint ${dispatch.sprint} 编排！OrchX 正在分配任务给执行者…`)
          } else if (dispatch?.state === 'already_running') {
            addMsg('system', '⚡ OrchX 已在运行中，brief 已更新。')
          } else {
            addMsg('system', '📋 brief 已进入执行队列。')
          }
        } catch {
          addMsg('system', '❌ 提交失败，请检查服务是否在线。')
        } finally {
          setBusy(false)
        }
        return true
      }

      case '/save': {
        addMsg('user', '/save')
        setBusy(true)
        try {
          await onSubmit(formState, 'draft')
          addMsg('system', '💾 草案已保存。')
        } catch {
          addMsg('system', '❌ 保存失败。')
        } finally {
          setBusy(false)
        }
        return true
      }

      case '/run': {
        if (!arg) {
          const cmdList = commands.map(c => `• ${c.label}: ${c.command}`).join('\n')
          addMsg('system', `可用命令:\n${cmdList}\n\n用法: /run <命令标签>`)
          return true
        }
        const matched = commands.find(c =>
          c.label.includes(arg) || c.command.includes(arg)
        )
        if (!matched) {
          addMsg('system', `找不到匹配的命令: "${arg}"`)
          return true
        }
        addMsg('user', `/run ${matched.label}`)
        setBusy(true)
        try {
          const result = await onExec(matched.command)
          addMsg('system', `✅ ${matched.label} 执行成功${result.stdout ? '\n' + result.stdout.trim().slice(0, 500) : ''}`)
        } catch (err) {
          addMsg('system', `❌ 执行失败: ${err.message}`)
        } finally {
          setBusy(false)
        }
        return true
      }

      default:
        return false
    }
  }

  // Handle natural language — send to planning assistant
  const handleNL = async (text) => {
    setBusy(true)
    try {
      const history = messages
        .filter(m => m.role === 'user' || m.role === 'assistant')
        .slice(-8)
        .map(m => ({ role: m.role, content: m.content }))

      const result = await onAssist({ message: text, history, brief: formState })

      // Add assistant reply
      addMsg('assistant', result.reply || '已整理完成。')

      // Merge brief update into form state
      if (result.brief_update) {
        setFormState(current => mergeBrief(current, result.brief_update))
      }

      // Show task outline inline
      if (result.task_outline?.length > 0) {
        const taskLines = result.task_outline.map((t, i) =>
          `${i + 1}. [${t.priority}] ${t.title} (${t.owner})\n   ${t.goal}`
        ).join('\n')
        addMsg('system', `📋 初步任务规划:\n${taskLines}`)
      }

      // Show questions
      if (result.open_questions?.length > 0) {
        addMsg('system', `❓ 需要你确认:\n${result.open_questions.map(q => `• ${q}`).join('\n')}`)
      }

      // Auto-save draft
      try {
        await onSubmit(mergeBrief(formState, result.brief_update || {}), 'draft')
      } catch { /* silent */ }

    } catch (error) {
      addMsg('system', `❌ 助手调用失败: ${error.message || '服务不可用'}`)
    } finally {
      setBusy(false)
    }
  }

  const handleSend = async () => {
    const text = input.trim()
    if (!text || busy) return
    setInput('')

    if (text.startsWith('/')) {
      const handled = await handleSlash(text)
      if (handled) return
    }

    // Natural language
    addMsg('user', text)
    await handleNL(text)
  }

  const handleKeyDown = (e) => {
    if (e.key === 'Enter' && !e.shiftKey) {
      e.preventDefault()
      handleSend()
    }
  }

  // Show slash command suggestions
  const showHints = input.startsWith('/') && !input.includes(' ')
  const filteredCmds = showHints
    ? Object.entries(SLASH_COMMANDS).filter(([k]) => k.startsWith(input.toLowerCase()))
    : []

  return (
    <div className="chat-panel">
      <div className="chat-header">
        <div className="chat-header-left">
          <span className="chat-logo">💬</span>
          <span className="chat-title">OrchX</span>
        </div>
        <div className="chat-header-right">
          <span className="chat-header-ctx">
            {profile.name || '默认'} · Sprint {profile.active_sprint || 1}
          </span>
          <span className={`chat-conn-dot ${snapshot.generated_at ? 'live' : ''}`} />
        </div>
      </div>

      <div className="chat-thread" ref={threadRef}>
        {messages.map((msg, i) => (
          <div className={`chat-msg chat-msg-${msg.role}`} key={i}>
            {msg.role === 'user' && <div className="chat-msg-avatar">你</div>}
            {msg.role === 'assistant' && <div className="chat-msg-avatar chat-avatar-ai">AI</div>}
            {msg.role === 'system' && <div className="chat-msg-avatar chat-avatar-sys">⚙</div>}
            <div className="chat-msg-bubble">
              <div className="chat-msg-body">{msg.content}</div>
              <div className="chat-msg-time">{formatTime(msg.ts)}</div>
            </div>
          </div>
        ))}
        {busy && (
          <div className="chat-msg chat-msg-assistant">
            <div className="chat-msg-avatar chat-avatar-ai">AI</div>
            <div className="chat-msg-bubble">
              <div className="chat-msg-body chat-thinking">
                <span className="thinking-dots"><span>●</span><span>●</span><span>●</span></span>
                正在思考…
              </div>
            </div>
          </div>
        )}
      </div>

      {/* Slash command hints */}
      {filteredCmds.length > 0 && (
        <div className="chat-hints">
          {filteredCmds.map(([cmd, desc]) => (
            <button
              key={cmd}
              className="chat-hint-item"
              onClick={() => { setInput(cmd + ' '); inputRef.current?.focus() }}
            >
              <span className="chat-hint-cmd">{cmd}</span>
              <span className="chat-hint-desc">{desc}</span>
            </button>
          ))}
        </div>
      )}

      <div className="chat-composer">
        <textarea
          ref={inputRef}
          value={input}
          onChange={e => setInput(e.target.value)}
          onKeyDown={handleKeyDown}
          rows={1}
          placeholder="描述你的需求，或 / 查看快捷命令…"
          disabled={busy}
        />
        <button
          className="chat-send-btn"
          disabled={busy || !input.trim()}
          onClick={handleSend}
        >
          <IconSend />
        </button>
      </div>
    </div>
  )
}

function mergeBrief(current, suggested) {
  const next = { ...current }
  const keys = ['project_name', 'project_path', 'objective', 'requirements', 'constraints']
  keys.forEach((key) => {
    const value = typeof suggested[key] === 'string' ? suggested[key].trim() : ''
    if (value) next[key] = value
  })
  if (typeof suggested.execution_mode === 'string' && suggested.execution_mode.trim()) {
    next.execution_mode = suggested.execution_mode.trim()
  }
  return next
}
