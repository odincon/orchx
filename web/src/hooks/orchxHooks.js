import { useContext } from 'react'
import { OrchXContext } from './orchxContext'

function useCtx() {
  const ctx = useContext(OrchXContext)
  if (!ctx) throw new Error('OrchXProvider missing')
  return ctx
}

export function useSnapshot()  { return useCtx().snapshot }
export function useTasks()     { return useCtx().snapshot.tasks || [] }
export function useWorkers()   { return useCtx().snapshot.workers || [] }
export function useEvents()    { return useCtx().snapshot.events || [] }
export function useAlerts()    { return useCtx().snapshot.alerts || [] }
export function useSummary()   { return useCtx().snapshot.summary || {} }
export function useProject()   { return useCtx().snapshot.project || {} }
export function useManager()   { return useCtx().snapshot.manager || {} }

export function useConnection() {
  const { connState, refresh } = useCtx()
  return { connState, refresh }
}

export function useActions() {
  const { submitBrief, askAssistant, addWorker, removeWorker, execCommand, mutateTask, activateSprint, fetchMailbox, fetchLogTail, fetchAutopilot, updateAutopilotPolicy, startAutopilot, stopAutopilot, refresh } = useCtx()
  return { submitBrief, askAssistant, addWorker, removeWorker, execCommand, mutateTask, activateSprint, fetchMailbox, fetchLogTail, fetchAutopilot, updateAutopilotPolicy, startAutopilot, stopAutopilot, refresh }
}
