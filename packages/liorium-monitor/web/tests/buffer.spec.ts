import { describe, expect, it } from 'vitest'
import { EventBuffer, frameMatches } from '../src/events/buffer'
import { editorLanguage, formatSize, joinPath, parentPath } from '../src/stores/vfs'
import type { EventFrame } from '../src/types'

function frame(seq: number, type = 'delta', extra: Record<string, unknown> = {}): EventFrame {
  return { seq, ts: seq, event: { type, ...extra } }
}

describe('event buffer', () => {
  it('drops oldest frames by count and keeps seq order', () => {
    const buffer = new EventBuffer(2, 1024)
    buffer.append(frame(1))
    buffer.append(frame(2))
    buffer.append(frame(3))
    expect(buffer.length).toBe(2)
    expect(buffer.snapshot().map((item) => item.seq)).toEqual([2, 3])
    expect(buffer.lastSeq).toBe(3)
  })

  it('filters by type, realm and payload text', () => {
    const filter = { types: new Set(['tool_start']), realm: 'todo', text: 'x' }
    const hit = frame(1, 'tool_start', { realm: 'todo', tool_name: 'x' })
    const miss = frame(2, 'tool_start', { realm: 'memory', tool_name: 'x' })
    expect(frameMatches(hit, filter)).toBe(true)
    expect(frameMatches(miss, filter)).toBe(false)
  })
})

describe('vfs helpers', () => {
  it('joins and parents paths', () => {
    expect(joinPath('/', 'a.txt')).toBe('/a.txt')
    expect(joinPath('/todo', 'a.txt')).toBe('/todo/a.txt')
    expect(parentPath('/todo/a.txt')).toBe('/todo')
    expect(parentPath('/a.txt')).toBe('/')
  })

  it('formats sizes and picks editor language', () => {
    expect(formatSize(10)).toBe('10 B')
    expect(formatSize(2048)).toBe('2.0 KiB')
    expect(formatSize(null)).toBe('—')
    expect(editorLanguage({ name: 'x.json' } as never)).toBe('json')
    expect(editorLanguage({ name: 'x.md' } as never)).toBe('markdown')
    expect(editorLanguage(null)).toBe('text')
  })
})
