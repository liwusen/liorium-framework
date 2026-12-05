import { describe, expect, it } from 'vitest'
import type { MessageEntry } from 'liorium-msg-render'
import {
  addSystemEntry,
  addUserEntry,
  applyTurnEvent,
  type TurnCursor,
} from '../src/entries'

function cursor(): TurnCursor {
  return { turnId: null }
}

function startTurn(c: TurnCursor, id = 't1'): MessageEntry[] {
  return applyTurnEvent([], { type: 'start', turn_id: id }, c)
}

describe('applyTurnEvent', () => {
  it('user 条目按 id 原位替换', () => {
    const first = addUserEntry([], '你好', 'm1')
    const second = addUserEntry(first, '你好', 'm1')
    expect(second).toHaveLength(1)
    expect(second[0]?.text).toBe('你好')
    expect(second[0]?.role).toBe('user')
  })

  it('start 不预建空正文，delta 才创建并追加可见文本', () => {
    const c = cursor()
    let entries = startTurn(c)
    expect(c.turnId).toBe('t1')
    expect(entries).toEqual([])

    entries = applyTurnEvent(entries, { type: 'delta', content: '原始' }, c, '可见')
    expect(entries[0]).toMatchObject({
      id: 'turn:t1:text:0',
      role: 'assistant',
      type: 'md',
      pending: true,
    })
    entries = applyTurnEvent(entries, { type: 'delta', content: '原始2' }, c, '续')
    expect(entries).toHaveLength(1)
    expect(entries[0]?.text).toBe('可见续')
  })

  it('没有 turn_id 的 delta 被忽略（不做无主 append）', () => {
    const entries = applyTurnEvent([], { type: 'delta', content: 'x' }, cursor())
    expect(entries).toEqual([])
  })

  it('没有 turn_id 的工具事件也忽略（不混入用户气泡）', () => {
    const c = cursor()
    const user = addUserEntry([], '你好', 'm1')
    expect(
      applyTurnEvent(user, { type: 'tool_start', tool_name: 'read', call_id: 'c1' }, c),
    ).toBe(user)
    expect(applyTurnEvent(user, { type: 'tool_result', call_id: 'c1', output: 'x' }, c)).toBe(user)
  })

  it('思考、工具、正文严格按事件顺序分段交叉', () => {
    const c = cursor()
    let entries = startTurn(c)
    entries = applyTurnEvent(entries, { type: 'reasoning_delta', content: '先看' }, c)
    entries = applyTurnEvent(
      entries,
      { type: 'tool_start', tool_name: 'read', args: { path: '/a' }, call_id: 'c1' },
      c,
    )
    entries = applyTurnEvent(entries, { type: 'tool_result', call_id: 'c1', output: 'ok' }, c)
    entries = applyTurnEvent(entries, { type: 'delta', content: '**正文**' }, c)
    entries = applyTurnEvent(entries, { type: 'reasoning_delta', content: '再想' }, c)
    entries = applyTurnEvent(entries, { type: 'delta', content: '结尾' }, c)

    expect(entries.map((entry) => entry.type)).toEqual([
      'reasoning',
      'tool',
      'md',
      'reasoning',
      'md',
    ])
    expect(entries[0]?.text).toBe('先看')
    expect(entries[2]?.text).toBe('**正文**')
    expect(entries[3]?.text).toBe('再想')
    expect(entries[4]?.text).toBe('结尾')
  })

  it('done 清 pending 并清空回合身份', () => {
    const c = cursor()
    let entries = startTurn(c)
    entries = applyTurnEvent(entries, { type: 'delta', content: 'a' }, c, 'a')
    entries = applyTurnEvent(entries, { type: 'reasoning_delta', content: '想' }, c)
    entries = applyTurnEvent(entries, { type: 'done', turn_id: 't1' }, c)
    expect(entries.every((entry) => entry.pending !== true)).toBe(true)
    expect(c.turnId).toBeNull()
  })

  it('连续推理增量合并，中间夹正文后另起一张卡', () => {
    const c = cursor()
    let entries = startTurn(c)
    entries = applyTurnEvent(entries, { type: 'reasoning_delta', content: '想' }, c)
    entries = applyTurnEvent(entries, { type: 'reasoning_delta', content: '一下' }, c)
    entries = applyTurnEvent(entries, { type: 'delta', content: '答' }, c)
    entries = applyTurnEvent(entries, { type: 'reasoning_delta', content: '再想' }, c)
    const reasoning = entries.filter((entry) => entry.type === 'reasoning')
    expect(reasoning.map((entry) => entry.text)).toEqual(['想一下', '再想'])
  })

  it('工具开始/结果更新同一条卡片', () => {
    const c = cursor()
    let entries = startTurn(c)
    entries = applyTurnEvent(
      entries,
      { type: 'tool_start', tool_name: 'read', args: { path: '/a' }, call_id: 'c1' },
      c,
    )
    expect(entries).toHaveLength(1)
    expect(entries[0]?.meta).toMatchObject({ tool_name: 'read', status: 'running' })
    entries = applyTurnEvent(entries, { type: 'tool_result', call_id: 'c1', output: 'ok' }, c)
    expect(entries).toHaveLength(1)
    expect(entries[0]?.meta).toMatchObject({ output: 'ok', status: 'ok' })
  })

  it('tool_result 缺少 call_id 时回填最后一个运行中的同名工具', () => {
    const c = cursor()
    let entries = startTurn(c)
    entries = applyTurnEvent(entries, { type: 'tool_start', tool_name: 'read', call_id: '' }, c)
    entries = applyTurnEvent(entries, { type: 'tool_result', tool_name: 'read', output: 'ok' }, c)
    expect(entries).toHaveLength(1)
    expect(entries[0]?.meta).toMatchObject({ output: 'ok', status: 'ok' })
  })

  it('interrupted 写一条系统提示并清空回合', () => {
    const c = cursor()
    let entries = startTurn(c)
    entries = applyTurnEvent(entries, { type: 'interrupted', reason: 'user' }, c)
    expect(c.turnId).toBeNull()
    expect(entries.at(-1)).toMatchObject({ role: 'system', type: 'text' })
    expect(entries.at(-1)?.text).toContain('user')
  })

  it('error 写一条错误条目', () => {
    const c = cursor()
    let entries = startTurn(c)
    entries = applyTurnEvent(entries, { type: 'error', error: 'boom' }, c)
    expect(entries.at(-1)).toMatchObject({ type: 'error', text: 'boom' })
    expect(c.turnId).toBeNull()
  })

  it('压缩开始/增量/结束更新同一张卡片并保留摘要', () => {
    const c = cursor()
    let entries = startTurn(c)
    entries = applyTurnEvent(entries, { type: 'compact_start' }, c)
    entries = applyTurnEvent(entries, { type: 'compact_delta', content: '摘要' }, c)
    entries = applyTurnEvent(entries, { type: 'compact_done', ok: false, error: '超时' }, c)
    const compact = entries.filter((entry) => entry.type === 'compact')
    expect(compact).toHaveLength(1)
    expect(compact[0]?.text).toBe('摘要\n\n[失败] 超时')
    expect(compact[0]).toMatchObject({ pending: false, meta: { ok: false } })
  })

  it('系统提示也按 id 去重', () => {
    const once = addSystemEntry([], 'hi', 'n1')
    const twice = addSystemEntry(once, 'hi', 'n1')
    expect(twice).toHaveLength(1)
  })

  it('不修改传入数组（增量渲染依赖旧数组不被改写）', () => {
    const c = cursor()
    let initial = startTurn(c)
    initial = applyTurnEvent(initial, { type: 'delta', content: 'a' }, c, 'a')
    const before = initial.slice()
    const after = applyTurnEvent(initial, { type: 'delta', content: 'x' }, c, 'x')
    expect(initial).toEqual(before)
    expect(after).not.toBe(initial)
  })
})
