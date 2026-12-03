import { useCallback, useEffect, useRef, useState } from 'react'
import { monitorHeaders, monitorToken } from './useBoardStream'

const EMPTY_TIMELINE = {
  worker: {},
  task: {},
  log: { tail: [] },
  lifecycle: [],
  progress: [],
  writes: [],
  trace: { events: [], files: [], event_counts: {}, total_events: 0 },
  evidence: {},
  stream_state: {},
}

function workerPath(workerId, suffix, projectId, includeHiddenThinking = false) {
  const params = new URLSearchParams()
  if (projectId) params.set('project', projectId)
  if (includeHiddenThinking) params.set('include_hidden_thinking', '1')
  params.set('diagnostic', '1')
  params.set('supervisor_view', '1')
  const query = params.toString()
  return `/api/workers/${encodeURIComponent(workerId)}/${suffix}${query ? `?${query}` : ''}`
}

export function useWorkerLive(workerId, projectId = '', includeHiddenThinking = false) {
  const [timeline, setTimeline] = useState(EMPTY_TIMELINE)
  const [events, setEvents] = useState([])
  const [connection, setConnection] = useState('idle')
  const [error, setError] = useState('')
  const streamRef = useRef(null)

  const closeStream = useCallback(() => {
    if (streamRef.current) {
      streamRef.current.close()
      streamRef.current = null
    }
  }, [])

  const appendEvent = useCallback((event) => {
    if (event.kind !== 'snapshot') {
      setEvents(prev => [event, ...prev].slice(0, 300))
    }
    setTimeline(prev => {
      if (event.kind === 'snapshot') {
        return {
          ...prev,
          worker: event.worker || prev.worker || {},
          task: event.task || prev.task || {},
          log: event.log || prev.log || { tail: [] },
          trace: event.trace || prev.trace || { events: [], files: [], event_counts: {}, total_events: 0 },
          writes: Array.isArray(event.writes) ? event.writes : (prev.writes || []),
          evidence: event.evidence || prev.evidence || {},
          stream_state: event.stream_state || prev.stream_state || {},
        }
      }
      if (event.kind === 'log') {
        return {
          ...prev,
          log: {
            ...prev.log,
            tail: [...(prev.log?.tail || []), event.text].slice(-240),
            total_lines: Math.max(Number(prev.log?.total_lines || 0), Number(event.line_no || 0)),
          },
        }
      }
      if (event.kind === 'progress') {
        return { ...prev, progress: [...(prev.progress || []), event].slice(-120) }
      }
      if (event.kind === 'trace') {
        const trace = prev.trace || { events: [], files: [], event_counts: {}, total_events: 0 }
        return {
          ...prev,
          trace: {
            ...trace,
            events: [...(trace.events || []), event].slice(-500),
            total_events: Math.max(Number(trace.total_events || 0), Number(event.seq || 0)),
            updated_at: event.timestamp || trace.updated_at || '',
          },
        }
      }
      if (event.kind === 'write') {
        const path = event.path
        const next = [...(prev.writes || [])]
        const index = next.findIndex(item => item.path === path)
        if (index >= 0) next[index] = { ...next[index], ...event }
        else next.unshift(event)
        return { ...prev, writes: next.slice(0, 160) }
      }
      if (event.kind === 'lifecycle') {
        return { ...prev, lifecycle: [...(prev.lifecycle || []), event].slice(-200) }
      }
      if (event.kind === 'evidence') {
        return { ...prev, evidence: event.payload || prev.evidence || {} }
      }
      return prev
    })
  }, [])

  useEffect(() => {
    closeStream()
    setTimeline(EMPTY_TIMELINE)
    setEvents([])
    setError('')
    if (!workerId) {
      setConnection('idle')
      return undefined
    }

    let cancelled = false
    async function start() {
      setConnection('loading')
      try {
        const res = await fetch(workerPath(workerId, 'timeline', projectId, includeHiddenThinking), {
          cache: 'no-store',
          headers: monitorHeaders(),
        })
        const data = await res.json()
        if (!res.ok || !data.ok) throw new Error(data.error || `HTTP ${res.status}`)
        if (cancelled) return
        const initial = data.timeline || EMPTY_TIMELINE
        setTimeline(initial)
        const initialEvents = [
          ...(initial.progress || []).map(item => ({ kind: 'progress', ...item })),
          ...(initial.lifecycle || []).map(item => ({
            ...item,
            kind: 'lifecycle',
            summary: item.detail || item.status,
          })),
        ].sort((a, b) => String(b.timestamp || '').localeCompare(String(a.timestamp || '')))
        setEvents(initialEvents.slice(0, 300))

        if (!window.EventSource) {
          setConnection('polling')
          return
        }
        const token = monitorToken()
        const params = new URLSearchParams()
        if (token) params.set('token', token)
        if (projectId) params.set('project', projectId)
        if (includeHiddenThinking) params.set('include_hidden_thinking', '1')
        params.set('diagnostic', '1')
        params.set('supervisor_view', '1')
        const suffix = params.toString()
        const es = new EventSource(`/api/workers/${encodeURIComponent(workerId)}/stream${suffix ? `?${suffix}` : ''}`)
        streamRef.current = es
        setConnection('connecting')
        es.onopen = () => {
          setConnection('live')
        }
        for (const name of ['snapshot', 'lifecycle', 'log', 'trace', 'progress', 'write', 'evidence']) {
          es.addEventListener(name, (packet) => {
            try {
              const parsed = JSON.parse(packet.data)
              if (parsed.event) appendEvent(parsed.event)
              setConnection('live')
            } catch {
              // Ignore malformed stream packets; the drawer keeps the last good state.
            }
          })
        }
        es.onerror = () => {
          setConnection('error')
          es.close()
          streamRef.current = null
        }
      } catch (err) {
        if (!cancelled) {
          setError(err.message || String(err))
          setConnection('error')
        }
      }
    }
    start()
    return () => {
      cancelled = true
      closeStream()
    }
  }, [appendEvent, closeStream, workerId, projectId, includeHiddenThinking])

  return { timeline, events, connection, error }
}
