import { useCallback, useEffect, useRef, useState } from 'react'

const EMPTY_BOARD = {
  generated_at: '',
  project: {},
  summary: { healthy: true, columns: {} },
  autopilot: {},
  task_columns: { ready: [], running: [], review: [], blocked: [], verified: [], other: [] },
  active_workers: [],
  alerts: [],
  interventions: [],
  change_requests: [],
  recent_events: [],
  recent_logs: [],
  revision: '',
}

const TOKEN_KEY = 'orchx_monitor_token'

function tokenFromUrl() {
  if (typeof window === 'undefined') return ''
  const params = new URLSearchParams(window.location.search)
  const token = String(params.get('token') || '').trim()
  if (!token) return ''

  sessionStorage.setItem(TOKEN_KEY, token)
  params.delete('token')
  const nextQuery = params.toString()
  const nextUrl = `${window.location.pathname}${nextQuery ? `?${nextQuery}` : ''}${window.location.hash}`
  window.history.replaceState({}, '', nextUrl)
  return token
}

export function monitorToken() {
  const queryToken = tokenFromUrl()
  if (queryToken) return queryToken
  return sessionStorage.getItem(TOKEN_KEY) || ''
}

export function monitorHeaders(extra = {}) {
  const token = monitorToken()
  return token ? { ...extra, 'X-OrchX-Token': token } : extra
}

function projectQuery(projectId) {
  const value = String(projectId || '').trim()
  return value ? `project=${encodeURIComponent(value)}` : ''
}

function apiPath(path, projectId) {
  const query = projectQuery(projectId)
  if (!query) return path
  return `${path}${path.includes('?') ? '&' : '?'}${query}`
}

export function useBoardStream(projectId = '', options = {}) {
  const [board, setBoard] = useState(EMPTY_BOARD)
  const [projects, setProjects] = useState([])
  const [projectCapabilities, setProjectCapabilities] = useState({})
  const [defaultProjectId, setDefaultProjectId] = useState('')
  const [connection, setConnection] = useState('connecting')
  const [authRequired, setAuthRequired] = useState(false)
  const [error, setError] = useState('')
  const streamRef = useRef(null)
  const retryRef = useRef(null)
  const startRef = useRef(null)
  const pausedRef = useRef(false)
  const includeHistorical = !!options.includeHistorical

  useEffect(() => {
    pausedRef.current = !!options.paused
  }, [options.paused])

  const fetchProjects = useCallback(async () => {
    const res = await fetch('/api/projects', { cache: 'no-store', headers: monitorHeaders() })
    if (res.status === 401) {
      setAuthRequired(true)
      setConnection('auth')
      return []
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const data = await res.json()
    setProjects(data.projects || [])
    setProjectCapabilities(data.capabilities || {})
    setDefaultProjectId(data.default_project_id || '')
    return data.projects || []
  }, [])

  const fetchBoard = useCallback(async () => {
    const boardPath = includeHistorical ? '/api/board?include_historical=1' : '/api/board'
    const res = await fetch(apiPath(boardPath, projectId), { cache: 'no-store', headers: monitorHeaders() })
    if (res.status === 401) {
      setAuthRequired(true)
      setConnection('auth')
      return null
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`)
    const data = await res.json()
    if (!pausedRef.current) setBoard(data.board || data)
    setAuthRequired(false)
    setConnection('polling')
    return data.board || data
  }, [includeHistorical, projectId])

  const start = useCallback(() => {
    if (retryRef.current) {
      window.clearTimeout(retryRef.current)
      retryRef.current = null
    }
    if (streamRef.current) {
      streamRef.current.close()
      streamRef.current = null
    }

    const reconnect = () => {
      if (retryRef.current) return
      setConnection('reconnecting')
      retryRef.current = window.setTimeout(() => {
        retryRef.current = null
        if (startRef.current) startRef.current()
      }, 2000)
    }

    Promise.all([fetchProjects(), fetchBoard()]).then(([, initial]) => {
      if (!initial || !window.EventSource || includeHistorical) return
      const token = monitorToken()
      const params = new URLSearchParams()
      if (token) params.set('token', token)
      if (projectId) params.set('project', projectId)
      const suffix = params.toString()
      const url = suffix ? `/api/board/stream?${suffix}` : '/api/board/stream'
      const es = new EventSource(url)
      streamRef.current = es
      setConnection('connecting')
      es.addEventListener('board', (event) => {
        try {
          const data = JSON.parse(event.data)
          if (!pausedRef.current) setBoard(data.board || data)
          setConnection('live')
          setError('')
        } catch {
          // Ignore malformed stream packets; polling still has the latest good board.
        }
      })
      es.onerror = () => {
        es.close()
        streamRef.current = null
        setError('Board stream disconnected; reconnecting...')
        reconnect()
      }
    }).catch((err) => {
      setError(err.message || String(err))
      setConnection('error')
      reconnect()
    })
  }, [fetchBoard, fetchProjects, includeHistorical, projectId])
  useEffect(() => {
    startRef.current = start
  }, [start])

  useEffect(() => {
    const id = window.setTimeout(start, 0)
    return () => {
      window.clearTimeout(id)
      if (retryRef.current) {
        window.clearTimeout(retryRef.current)
        retryRef.current = null
      }
      if (streamRef.current) streamRef.current.close()
    }
  }, [start])

  const saveToken = useCallback((token) => {
    const value = String(token || '').trim()
    if (value) {
      sessionStorage.setItem(TOKEN_KEY, value)
    } else {
      sessionStorage.removeItem(TOKEN_KEY)
    }
    setAuthRequired(false)
    setError('')
    start()
  }, [start])

  const post = useCallback(async (path, payload = {}) => {
    const res = await fetch(apiPath(path, projectId), {
      method: 'POST',
      headers: monitorHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    })
    if (res.status === 401) {
      setAuthRequired(true)
      throw new Error('Monitor token required')
    }
    const data = await res.json()
    if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
    if (data.projects) setProjects(data.projects)
    if (data.board) setBoard(data.board)
    return data
  }, [projectId])

  return {
    board,
    projects,
    projectCapabilities,
    defaultProjectId,
    connection,
    authRequired,
    error,
    saveToken,
    refresh: fetchBoard,
    refreshProjects: fetchProjects,
    post,
  }
}
