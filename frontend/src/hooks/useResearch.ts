import { useState, useEffect, useRef } from 'react'
import type { ResearchRequest, ResearchResponse } from '../types'

export type HistoryItem = ResearchResponse & {
  id: string
  topic: string
  timestamp: number
  depth: number
  provider: string
  model?: string
}

const API_BASE = () => (import.meta.env.VITE_API_BASE_URL as string | undefined) ?? 'http://localhost:8000'

export function useResearch() {
  const [isLoading, setIsLoading] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [currentResult, setCurrentResult] = useState<ResearchResponse | null>(null)
  const [history, setHistory] = useState<HistoryItem[]>([])
  const [queueLength, setQueueLength] = useState(0)
  const [queuedTopics, setQueuedTopics] = useState<string[]>([])
  const queueRef = useRef<ResearchRequest[]>([])
  const processingRef = useRef(false)
  const abortControllerRef = useRef<AbortController | null>(null)
  // Monotonic run id: a run's finally block / callbacks are ignored once a
  // newer run started or stopResearch() invalidated the current run.
  const runIdRef = useRef(0)

  useEffect(() => {
    const saved = localStorage.getItem('research_history')
    if (saved) {
      try {
        const parsed = JSON.parse(saved)
        if (Array.isArray(parsed)) setHistory(parsed)
      } catch (e) {
        console.error('Failed to parse history', e)
      }
    }
  }, [])

  const saveToHistory = (item: HistoryItem) => {
    setHistory(prev => {
      const newHistory = [item, ...prev].slice(0, 50) // Keep last 50
      try {
        localStorage.setItem('research_history', JSON.stringify(newHistory))
      } catch (e) {
        console.error('Failed to save history', e)
      }
      return newHistory
    })
  }

  const clearHistory = () => {
    setHistory([])
    localStorage.removeItem('research_history')
  }

  const stopResearch = () => {
    // Invalidate the active run before aborting so its finally block no
    // longer resets loading/processing state for a subsequent run.
    runIdRef.current += 1
    processingRef.current = false
    queueRef.current = []
    setQueueLength(0)
    setQueuedTopics([])
    const controller = abortControllerRef.current
    abortControllerRef.current = null
    if (controller) controller.abort()
    setIsLoading(false)
    setError('Research stopped by user')
  }

  const executeResearch = async (request: ResearchRequest) => {
    // Enqueue if a research is already running (ref for synchronous check)
    if (processingRef.current) {
      queueRef.current = [...queueRef.current, request]
      const topics = queueRef.current.map(r => r.topic)
      setQueueLength(queueRef.current.length)
      setQueuedTopics(topics)
      return
    }

    processingRef.current = true
    const runId = ++runIdRef.current
    setIsLoading(true)
    setError(null)
    setCurrentResult(null)

    // Replace any previous controller
    if (abortControllerRef.current) {
      abortControllerRef.current.abort()
    }
    const controller = new AbortController()
    abortControllerRef.current = controller

    try {
      // Use the streaming endpoint
      const response = await fetch(`${API_BASE()}/research/stream`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(request),
        signal: controller.signal,
      })

      if (!response.ok) {
        let detail = ''
        try {
          const payload = await response.json()
          if (payload && typeof payload.detail === 'string') detail = payload.detail
        } catch {
          // ignore non-JSON error bodies
        }
        throw new Error(detail || 'Failed to start research stream')
      }
      if (!response.body) throw new Error('ReadableStream not supported')

      const reader = response.body.getReader()
      const decoder = new TextDecoder()

      // Handle one complete SSE frame. Returns false if the server reported an
      // error event (caller stops reading).
      const handleFrame = (frame: string): boolean => {
        const dataLines = frame
          .split(/\r?\n/)
          .filter(line => line.startsWith('data:'))
          .map(line => line.slice(5).replace(/^ /, ''))
        if (dataLines.length === 0) return true

        let data: {
          type?: string
          step?: string
          status?: string
          content?: string
          message?: string
          data?: ResearchResponse
        }
        try {
          data = JSON.parse(dataLines.join('\n'))
        } catch (e) {
          console.warn('Failed to parse stream message', e)
          return true
        }

        if (data.type === 'progress') {
          window.dispatchEvent(new CustomEvent('research-progress', { detail: data }))
        } else if (data.type === 'token') {
          window.dispatchEvent(new CustomEvent('research-token', { detail: data }))
        } else if (data.type === 'result' && data.data) {
          const result = data.data
          if (runId !== runIdRef.current) return false
          setCurrentResult(result)
          saveToHistory({
            ...result,
            id: typeof crypto !== 'undefined' && 'randomUUID' in crypto
              ? crypto.randomUUID()
              : `${Date.now()}-${Math.random().toString(36).slice(2)}`,
            topic: request.topic,
            depth: request.max_depth,
            provider: request.provider,
            model: request.model,
            timestamp: Date.now(),
          })
        } else if (data.type === 'error') {
          if (runId === runIdRef.current) {
            setError(typeof data.message === 'string' && data.message.trim() ? data.message : 'Research failed')
          }
          return false
        }
        return true
      }

      // Buffer partial frames across network chunks; SSE frames are delimited
      // by a blank line and may be split at arbitrary byte boundaries.
      let buffer = ''
      let keepReading = true
      while (keepReading) {
        const { done, value } = await reader.read()
        if (done) {
          buffer += decoder.decode()
          break
        }
        buffer += decoder.decode(value, { stream: true })
        const frames = buffer.split(/\r?\n\r?\n/)
        buffer = frames.pop() ?? ''
        for (const frame of frames) {
          if (!handleFrame(frame)) {
            keepReading = false
            break
          }
        }
      }

      if (keepReading && buffer.trim()) {
        handleFrame(buffer)
      }
      if (!keepReading) {
        try {
          await reader.cancel()
        } catch {
          // already closed
        }
      }
    } catch (err) {
      if (err instanceof Error && err.name === 'AbortError') {
        console.log('Research aborted')
        return
      }
      if (runId !== runIdRef.current) return
      const msg = err instanceof Error ? err.message : 'Unknown error occurred'
      setError(msg)
    } finally {
      // Ignore stale runs: stopResearch() or a newer run already took over.
      if (runId === runIdRef.current) {
        setIsLoading(false)
        processingRef.current = false
        if (abortControllerRef.current === controller) {
          abortControllerRef.current = null
        }

        // Start next queued research if any
        if (queueRef.current.length > 0) {
          const next = queueRef.current.shift()!
          const topics = queueRef.current.map(r => r.topic)
          setQueueLength(queueRef.current.length)
          setQueuedTopics(topics)
          executeResearch(next)
        }
      }
    }
  }

  return {
    isLoading,
    error,
    currentResult,
    history,
    queueLength,
    queuedTopics,
    executeResearch,
    stopResearch,
    clearHistory,
    setCurrentResult, // Allow setting result from history
  }
}
