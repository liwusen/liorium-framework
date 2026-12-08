import { describe, expect, it } from 'vitest'
import { applyTurnEvent, outputText, type TurnCursor } from '../src/events/reducer'

function ev(type: string, extra: Record<string, unknown> = {}): Record<string, unknown> {
  return { type, ...extra }
}

describe('event reducer', () => {
  it('folds text, reasoning, tool and compact in arrival order', () => {
    const cursor: TurnCursor = { turnId: null }
    let entries = applyTurnEvent([], ev('start', { turn_id: 't1' }), cursor)
    entries = applyTurnEvent(entries, ev('reasoning_delta', { content: 'think' }), cursor)
    entries = applyTurnEvent(entries, ev('delta', { content: 'hello' }), cursor)
    entries = applyTurnEvent(entries, ev('delta', { content: ' world' }), cursor)
    entries = applyTurnEvent(
      entries,
      ev('tool_start', { tool_name: 'read', args: { path: 'a.md' }, call_id: 'c1' }),
      cursor,
    )
    entries = applyTurnEvent(
      entries,
      ev('tool_result', { tool_name: 'read', output: { ok: true }, call_id: 'c1' }),
      cursor,
    )
    entries = applyTurnEvent(entries, ev('compact_start'), cursor)
    entries = applyTurnEvent(entries, ev('compact_delta', { content: 'summary' }), cursor)
    entries = applyTurnEvent(entries, ev('compact_done', { ok: true }), cursor)
    entries = applyTurnEvent(entries, ev('done', { turn_id: 't1' }), cursor)
    expect(cursor.turnId).toBeNull()
    expect(entries.map((entry) => entry.type)).toEqual(['reasoning', 'md', 'tool', 'compact'])
    expect(entries[1]?.text).toBe('hello world')
    expect(entries[2]?.meta?.output).toBe('{\n  "ok": true\n}')
    expect(entries[2]?.meta?.status).toBe('ok')
    expect(entries[3]?.text).toBe('summary')
    expect(entries[3]?.pending).toBe(false)
    expect(entries.every((entry) => entry.pending !== true)).toBe(true)
  })

  it('keeps the turn cursor after round_aborted', () => {
    const cursor: TurnCursor = { turnId: null }
    let entries = applyTurnEvent([], ev('start', { turn_id: 't1' }), cursor)
    entries = applyTurnEvent(entries, ev('delta', { content: 'a' }), cursor)
    entries = applyTurnEvent(entries, ev('round_aborted', { turn_id: 't1', reason: 'preempted' }), cursor)
    expect(cursor.turnId).toBe('t1')
    entries = applyTurnEvent(entries, ev('delta', { content: 'b' }), cursor)
    expect(entries.some((entry) => entry.type === 'md' && entry.text === 'b')).toBe(true)
    expect(entries.some((entry) => entry.text?.includes('模型轮被打断'))).toBe(true)
  })

  it('clears on interrupted and error, and adds system/input/realm entries', () => {
    const cursor: TurnCursor = { turnId: null }
    let entries = applyTurnEvent([], ev('start', { turn_id: 't1' }), cursor)
    entries = applyTurnEvent(entries, ev('delta', { content: 'x' }), cursor)
    entries = applyTurnEvent(entries, ev('input', { id: 'm1', state: 'delivered' }), cursor)
    entries = applyTurnEvent(entries, ev('realm', { realm: 'todo', name: 'changed', data: { n: 1 } }), cursor)
    entries = applyTurnEvent(entries, ev('interrupted', { turn_id: 't1', reason: 'user' }), cursor)
    expect(cursor.turnId).toBeNull()
    expect(entries.some((entry) => entry.text === 'input m1 → delivered')).toBe(true)
    expect(entries.some((entry) => entry.text === 'realm todo · changed')).toBe(true)
    expect(entries.some((entry) => entry.text === '本轮被打断（user）')).toBe(true)

    const cursor2: TurnCursor = { turnId: 't2' }
    const errored = applyTurnEvent([], ev('error', { turn_id: 't2', error: 'ValueError: bad' }), cursor2)
    expect(cursor2.turnId).toBeNull()
    expect(errored[0]?.type).toBe('error')
    expect(errored[0]?.text).toBe('ValueError: bad')
  })

  it('serializes object tool output instead of String(object)', () => {
    expect(outputText({ a: 1 })).toBe('{\n  "a": 1\n}')
    expect(outputText('plain')).toBe('plain')
    expect(outputText(null)).toBe('')
  })
})
