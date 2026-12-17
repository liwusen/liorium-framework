import type { EventFrame } from '../types'

export interface StreamWatchSummary {
  watch_id: string
  state: string
  source: string
  profile: string
  config_fingerprint: string
  created_at: string
  updated_at: string
  segment_count: number
  last_segment_id: string | null
  queue_depth: number
  asr_status: string
  error: string | null
  degraded_reasons: string[]
  missing: string[]
  vfs: string
  delivery: Record<string, number>
  source_info: Record<string, unknown>
  events: { name: string; data: Record<string, unknown>; at: string }[]
}

export interface StreamResultSummary {
  process_id: string
  source: string
  profile: string
  created_at: string
  expires_at: string
  segment_count: number
  manifest_uri: string
  summary_uri: string
  degraded: string[]
  missing: string[]
}

export interface StreamOverview {
  available: boolean
  root: string
  watches: StreamWatchSummary[]
  results: StreamResultSummary[]
  profiles: string[]
  counts: { watches: number; results: number }
}

export interface StreamFrame {
  timestamp_ms: number
  file: string
  uri?: string
  full_resolution?: string | null
  full_resolution_uri?: string | null
  full_resolution_bytes?: number
  width?: number
  height?: number
  score?: number
  reasons?: string[]
  quality?: number | null
  wall_clock_ms?: number | null
  pts_ms?: number | null
}

export interface StreamSegmentIndex {
  segment_id: string
  vfs: string
  metadata_uri: string
  start_ms: number
  end_ms: number
  duration_ms: number
  frame_count: number
  full_resolution_count: number
  degraded: string[]
  missing: string[]
}

export interface StreamAsrSegment {
  start_ms: number
  end_ms: number
  text: string
}

export interface StreamAsrSlot {
  index: number
  start_ms: number
  end_ms: number
  status: string
  text?: string | null
  provider?: string | null
  language?: string | null
  error?: string | null
  segments?: StreamAsrSegment[]
}

export interface StreamSegment {
  segment_id: string
  vfs: string
  metadata_uri: string
  start_ms: number
  end_ms: number
  duration_ms: number
  timeline: Record<string, unknown>
  config: Record<string, unknown>
  processing: Record<string, unknown>
  acoustics: Record<string, unknown>
  asr: StreamAsrSlot[]
  asr_text: string
  contact_sheet_uri: string | null
  summary_uri: string | null
  frames: StreamFrame[]
  degraded: string[]
  missing: string[]
  drops: Record<string, unknown>
  [key: string]: unknown
}

export interface StreamDetail {
  available: boolean
  kind: 'watch' | 'result'
  id: string
  status?: StreamWatchSummary
  manifest?: Record<string, unknown>
  segments: StreamSegmentIndex[]
  segment_total: number
  config: Record<string, unknown> | null
  profiles: string[]
  summary: string
}

export interface StreamTimelineSegment {
  segment_id: string
  start_ms: number
  end_ms: number
  degraded: string[]
}

export interface StreamTimelineBlock {
  segment: StreamTimelineSegment
  index: number
  left: number
  width: number
}

export interface StreamInputEvent {
  seq: number
  ts: number
  inputId: string
  watchId: string
  state: string
}

const pad2 = (value: number): string => String(value).padStart(2, '0')
const pad3 = (value: number): string => String(value).padStart(3, '0')

export function formatTimecode(ms: number, withMillis = true): string {
  const total = Math.max(0, Math.round(Number(ms) || 0))
  const hours = Math.floor(total / 3_600_000)
  const minutes = Math.floor(total / 60_000) % 60
  const seconds = Math.floor(total / 1_000) % 60
  const millis = total % 1_000
  const clock = `${pad2(minutes)}:${pad2(seconds)}${withMillis ? `.${pad3(millis)}` : ''}`
  return hours > 0 ? `${hours}:${clock}` : clock
}

export function formatDuration(ms: number): string {
  const total = Math.max(0, Number(ms) || 0)
  if (total >= 60_000) return formatTimecode(total, false)
  return `${(total / 1_000).toFixed(total >= 10_000 ? 0 : 1)}s`
}

export function formatDateTime(value: string): string {
  if (!value) return '—'
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return value
  return parsed.toLocaleString()
}

export function formatTime(value: string): string {
  if (!value) return '—'
  const parsed = new Date(value)
  if (Number.isNaN(parsed.getTime())) return value
  return parsed.toLocaleTimeString()
}

export function timelineRange(segments: StreamTimelineSegment[]): { start: number; end: number } {
  if (segments.length === 0) return { start: 0, end: 0 }
  let start = Infinity
  let end = -Infinity
  for (const segment of segments) {
    start = Math.min(start, segment.start_ms)
    end = Math.max(end, segment.end_ms)
  }
  return { start, end: Math.max(start, end) }
}

export function timelineBlocks(segments: StreamTimelineSegment[]): StreamTimelineBlock[] {
  const range = timelineRange(segments)
  const span = Math.max(1, range.end - range.start)
  return segments.map((segment, index) => {
    const left = ((segment.start_ms - range.start) / span) * 100
    const rawWidth = ((segment.end_ms - segment.start_ms) / span) * 100
    return {
      segment,
      index,
      left: Math.max(0, Math.min(100, left)),
      width: Math.max(0.7, Math.min(100 - left, rawWidth)),
    }
  })
}

export function segmentAsrText(segment: StreamSegment): string {
  return segment.asr_text || segment.asr.map((slot) => slot.text ?? '').filter(Boolean).join(' / ')
}

export function deliveryCount(delivery: Record<string, number> | undefined): number {
  if (!delivery) return 0
  return Object.values(delivery).reduce((sum, value) => sum + (Number(value) || 0), 0)
}

export function streamWatchIdFromInput(inputId: string): string | null {
  const parts = String(inputId || '').split(':')
  if (parts.length < 3 || parts[0] !== 'stream') return null
  const watchId = parts[1]
  if (!watchId || watchId === 'asr') return null
  return watchId
}

export function streamInputEvents(frames: EventFrame[], limit = 40): StreamInputEvent[] {
  const events: StreamInputEvent[] = []
  for (let index = frames.length - 1; index >= 0 && events.length < limit; index -= 1) {
    const frame = frames[index]
    if (!frame || frame.event.type !== 'input') continue
    const inputId = String(frame.event.id ?? '')
    const watchId = streamWatchIdFromInput(inputId)
    if (!watchId) continue
    events.push({
      seq: frame.seq,
      ts: frame.ts,
      inputId,
      watchId,
      state: String(frame.event.state ?? ''),
    })
  }
  return events
}
