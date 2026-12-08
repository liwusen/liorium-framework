import type { EventFrame } from '../types'

export interface EventFilter {
  types: Set<string>
  realm: string
  text: string
}

export function isFilterActive(filter: EventFilter): boolean {
  return filter.types.size > 0 || filter.realm.trim() !== '' || filter.text.trim() !== ''
}

export function frameMatches(frame: EventFrame, filter: EventFilter): boolean {
  const event = frame.event
  if (filter.types.size > 0 && !filter.types.has(String(event.type ?? ''))) return false
  const realm = filter.realm.trim().toLowerCase()
  if (realm && String(event.realm ?? '').toLowerCase() !== realm) return false
  const text = filter.text.trim().toLowerCase()
  if (text && !JSON.stringify(event).toLowerCase().includes(text)) return false
  return true
}

export class EventBuffer {
  private frames: EventFrame[] = []
  private bytes = 0

  constructor(
    private readonly maxFrames = 2000,
    private readonly maxBytes = 64 * 1024 * 1024,
  ) {}

  append(frame: EventFrame): void {
    const size = new TextEncoder().encode(JSON.stringify(frame)).length
    this.frames.push(frame)
    this.bytes += size
    while (this.frames.length > this.maxFrames) {
      const removed = this.frames.shift()
      if (removed) this.bytes -= new TextEncoder().encode(JSON.stringify(removed)).length
    }
    while (this.frames.length > 1 && this.bytes > this.maxBytes) {
      const removed = this.frames.shift()
      if (removed) this.bytes -= new TextEncoder().encode(JSON.stringify(removed)).length
    }
  }

  replace(frames: EventFrame[]): void {
    this.frames = []
    this.bytes = 0
    for (const frame of frames) this.append(frame)
  }

  clear(): void {
    this.frames = []
    this.bytes = 0
  }

  snapshot(): EventFrame[] {
    return this.frames.slice()
  }

  get length(): number {
    return this.frames.length
  }

  get lastSeq(): number {
    return this.frames[this.frames.length - 1]?.seq ?? 0
  }
}

export function frameTitle(frame: EventFrame): string {
  const event = frame.event
  const type = String(event.type ?? '?')
  const bits: string[] = []
  if (event.turn_id) bits.push(`turn ${String(event.turn_id)}`)
  if (event.tool_name) bits.push(String(event.tool_name))
  if (event.realm) bits.push(`realm ${String(event.realm)}`)
  if (event.name) bits.push(String(event.name))
  if (event.state) bits.push(String(event.state))
  if (event.call_id) bits.push(String(event.call_id))
  return bits.join(' · ') || type
}
