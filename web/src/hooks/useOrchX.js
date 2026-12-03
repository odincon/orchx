import { useState, useEffect, useRef, useCallback } from 'react'
import { monitorHeaders, monitorToken } from './useBoardStream'

const EMPTY_SNAPSHOT = {
  generated_at: null,
  project: {
    workspace_name: 'OrchX',
    workspace_target: '',
    workspace_root: '',
    workspace_runtime_root: 'runtime',
    root_dir: '',
    profile: {
      name: '',
      description: '',
      task_source: 'missions',
      default_sprint: 1,
      active_sprint: 1,
      missions_dir: '',
      mission_count: 0,
      available_sprints: [],
      current_mission: null,
    },
  },
  manager: {
    brief: {},
    narrative: '',
    focus: [],
    next_actions: [],
    plan: [],
    commands: [],
    settings: [],
    project_label: 'OrchX',
    objective: '',
  },
  summary: {
    task_count: 0,
    total_workers: 0,
    active_workers: 0,
    idle_workers: 0,
    pending_fixes: 0,
    status_counts: {},
    verify_counts: {},
    alert_count: 0,
    healthy: true,
  },
  tasks: [],
  workers: [],
  alerts: [],
  events: [],
  logs: [],
}

export function useOrchX() {
  const [snapshot, setSnapshot] = useState(EMPTY_SNAPSHOT)
  const [prevSummary, setPrevSummary] = useState(null)
  const [connState, setConnState] = useState('connecting') // 'connecting' | 'live' | 'polling' | 'error'
  const streamRef = useRef(null)
  const pollRef = useRef(null)
  const retryRef = useRef(null)

  const updateSnapshot = useCallback((data) => {
    setSnapshot(prev => {
      // Track previous summary for trend arrows
      if (prev.generated_at) {
        setPrevSummary(prev.summary)
      }
      return data
    })
  }, [])

  const fetchOnce = useCallback(async () => {
    try {
      const res = await fetch('/api/overview', { cache: 'no-store', headers: monitorHeaders() })
      if (!res.ok) throw new Error(`HTTP ${res.status}`)
      const data = await res.json()
      updateSnapshot(data)
      setConnState('polling')
      return data
    } catch {
      setConnState('error')
      return null
    }
  }, [updateSnapshot])

  const clearPolling = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current)
      pollRef.current = null
    }
  }, [])

  const ensurePolling = useCallback(() => {
    if (!pollRef.current) {
      pollRef.current = setInterval(fetchOnce, 5000)
    }
  }, [fetchOnce])

  const startSSE = useCallback(() => {
    if (!window.EventSource) {
      return false
    }
    if (streamRef.current) {
      streamRef.current.close()
    }
    const token = monitorToken()
    const es = new EventSource(token ? `/api/stream?token=${encodeURIComponent(token)}` : '/api/stream')
    streamRef.current = es
    setConnState('connecting')

    es.addEventListener('snapshot', (e) => {
      try {
        updateSnapshot(JSON.parse(e.data))
        clearPolling()
        setConnState('live')
      } catch { /* ignore parse errors */ }
    })

    es.onerror = () => {
      setConnState('error')
      es.close()
      streamRef.current = null
      // fallback to polling, retry SSE later
      ensurePolling()
      if (!retryRef.current) {
        retryRef.current = setTimeout(() => {
          retryRef.current = null
          startSSE()
        }, 8000)
      }
    }
    return true
  }, [clearPolling, ensurePolling, updateSnapshot])

  useEffect(() => {
    fetchOnce()
    const sseOk = startSSE()
    if (!sseOk) {
      ensurePolling()
    }
    return () => {
      if (streamRef.current) streamRef.current.close()
      clearPolling()
      if (retryRef.current) clearTimeout(retryRef.current)
    }
  }, [clearPolling, ensurePolling, fetchOnce, startSSE])

  const submitBrief = useCallback(async (payload, status) => {
    const body = { ...payload, status }
    const res = await fetch('/api/brief', {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body),
    })
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const data = await res.json()
    updateSnapshot(data.snapshot || data)
    return data
  }, [updateSnapshot])

  const askAssistant = useCallback(async ({ message, history, brief }) => {
    const res = await fetch('/api/assistant/plan', {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ message, history, brief }),
    })
    const data = await res.json()
    if (!res.ok || !data.ok) {
      throw new Error(data.error || `HTTP ${res.status}`)
    }
    await fetchOnce()
    return data.result
  }, [fetchOnce])

  const addWorker = useCallback(async (name, role = 'executor') => {
    const res = await fetch('/api/workers', {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ name, role }),
    })
    const data = await res.json()
    if (!data.ok) throw new Error(data.error || 'Failed to add worker')
    await fetchOnce()
    return data.worker
  }, [fetchOnce])

  const removeWorker = useCallback(async (name) => {
    const res = await fetch('/api/workers', {
      method: 'DELETE',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ name }),
    })
    const data = await res.json()
    if (!data.ok) throw new Error(data.error || 'Failed to remove worker')
    await fetchOnce()
    return true
  }, [fetchOnce])

  const execCommand = useCallback(async (command) => {
    const res = await fetch('/api/exec', {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ command }),
    })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || data.stderr || `Exit ${data.exit_code}`)
    await fetchOnce()
    return data
  }, [fetchOnce])

  const mutateTask = useCallback(async (taskId, action, payload = {}) => {
    const typedDecision = ['approve', 'request_changes', 'reject'].includes(action)
    const path = typedDecision
      ? `/api/tasks/${encodeURIComponent(taskId)}/decisions`
      : `/api/tasks/${encodeURIComponent(taskId)}/${encodeURIComponent(action)}`
    const body = typedDecision ? { ...payload, decision: action } : payload
    const res = await fetch(path, {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(body),
    })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    await fetchOnce()
    return data.task
  }, [fetchOnce])

  const activateSprint = useCallback(async (sprint) => {
    const res = await fetch('/api/sprint/activate', {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({ sprint: Number(sprint) }),
    })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    if (data.snapshot) updateSnapshot(data.snapshot)
    return data.active_sprint
  }, [updateSnapshot])

  const fetchMailbox = useCallback(async (name) => {
    const res = await fetch(`/api/mailbox/${encodeURIComponent(name)}`, { cache: 'no-store', headers: monitorHeaders() })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    return data.entries || []
  }, [])

  const fetchLogTail = useCallback(async (name, lines = 200) => {
    const res = await fetch(`/api/logs/${encodeURIComponent(name)}?lines=${encodeURIComponent(lines)}&diagnostic=1&supervisor_view=1`, { cache: 'no-store', headers: monitorHeaders() })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    return data
  }, [])

  const fetchAutopilot = useCallback(async () => {
    const res = await fetch('/api/autopilot', { cache: 'no-store', headers: monitorHeaders() })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    return data
  }, [])

  const updateAutopilotPolicy = useCallback(async (patch) => {
    const res = await fetch('/api/autopilot', {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(patch || {}),
    })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    return data
  }, [])

  const startAutopilot = useCallback(async () => {
    const res = await fetch('/api/autopilot/start', { method: 'POST', headers: monitorHeaders() })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    return data
  }, [])

  const stopAutopilot = useCallback(async () => {
    const res = await fetch('/api/autopilot/stop', { method: 'POST', headers: monitorHeaders() })
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    return data
  }, [])

  return { snapshot, prevSummary, connState, submitBrief, askAssistant, addWorker, removeWorker, execCommand, mutateTask, activateSprint, fetchMailbox, fetchLogTail, fetchAutopilot, updateAutopilotPolicy, startAutopilot, stopAutopilot, refresh: fetchOnce }
}
