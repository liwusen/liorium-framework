/**
 * 把 Liorium 的 14 类回合事件折叠成 `liorium-msg-render` 的 MessageEntry。
 * 纯函数；回合身份由 `start` 写入 cursor，终态帧清空。
 *
 * 与 avatar 的 entries.ts 的差异（本计划 §7.3）：
 * - `round_aborted` 是**非终态**，只加 notice，不清 turn cursor；
 * - `tool_result.output` 可能是对象，必须 JSON.stringify，不能 String(dict)；
 * - `input` / `realm` 生成 system 条目。
 */
import type { MessageEntry } from 'liorium-msg-render'

export interface TurnCursor {
  turnId: string | null
}

const TURN_PREFIX = (turnId: string): string => `turn:${turnId}:`
const TEXT_ID = (turnId: string, index: number): string => `${TURN_PREFIX(turnId)}text:${index}`
const REASONING_ID = (turnId: string, index: number): string =>
  `${TURN_PREFIX(turnId)}reasoning:${index}`
const TOOL_ID = (callId: string): string => `tool:${callId}`

function asText(value: unknown): string {
  return typeof value === 'string' ? value : value == null ? '' : String(value)
}

/** 工具返回值可能是 dict；String(dict) 会得到 [object Object]。 */
export function outputText(value: unknown): string {
  if (typeof value === 'string') return value
  if (value === null || value === undefined) return ''
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

function upsert(entries: MessageEntry[], entry: MessageEntry): MessageEntry[] {
  const index = entries.findIndex((item) => item.id === entry.id)
  if (index < 0) return [...entries, entry]
  const next = entries.slice()
  next[index] = entry
  return next
}

function patch(
  entries: MessageEntry[],
  id: string,
  change: (entry: MessageEntry) => MessageEntry,
): MessageEntry[] {
  const index = entries.findIndex((item) => item.id === id)
  if (index < 0) return entries
  const next = entries.slice()
  next[index] = change(next[index] as MessageEntry)
  return next
}

function patchAt(
  entries: MessageEntry[],
  index: number,
  change: (entry: MessageEntry) => MessageEntry,
): MessageEntry[] {
  if (index < 0 || index >= entries.length) return entries
  const next = entries.slice()
  next[index] = change(next[index] as MessageEntry)
  return next
}

function lastIndexWhere(
  entries: MessageEntry[],
  predicate: (entry: MessageEntry) => boolean,
): number {
  for (let index = entries.length - 1; index >= 0; index -= 1) {
    const entry = entries[index]
    if (entry && predicate(entry)) return index
  }
  return -1
}

function demotePending(entries: MessageEntry[], turnId: string | null): MessageEntry[] {
  if (!turnId) return entries
  const prefix = TURN_PREFIX(turnId)
  let changed = false
  const next = entries.map((entry) => {
    if (entry.pending === true && entry.id.startsWith(prefix)) {
      changed = true
      return { ...entry, pending: false }
    }
    return entry
  })
  return changed ? next : entries
}

function systemEntry(id: string, text: string, type: MessageEntry['type'] = 'text'): MessageEntry {
  return { id, role: 'system', type, text }
}

export function applyTurnEvent(
  entries: MessageEntry[],
  event: Record<string, unknown>,
  cursor: TurnCursor,
): MessageEntry[] {
  const type = asText(event.type)

  if (type === 'start') {
    cursor.turnId = asText(event.turn_id) || null
    return entries
  }

  if (type === 'delta') {
    const turnId = cursor.turnId
    if (!turnId) return entries
    const chunk = asText(event.content)
    if (!chunk) return entries
    const last = entries[entries.length - 1]
    if (last && last.role === 'assistant' && last.type === 'md' && last.pending === true) {
      return patch(entries, last.id, (entry) => ({
        ...entry,
        text: `${entry.text ?? ''}${chunk}`,
        pending: true,
      }))
    }
    return [
      ...entries,
      {
        id: TEXT_ID(turnId, entries.length),
        role: 'assistant',
        type: 'md',
        text: chunk,
        pending: true,
      },
    ]
  }

  if (type === 'reasoning_delta') {
    const turnId = cursor.turnId
    const chunk = asText(event.content)
    if (!turnId || !chunk) return entries
    const last = entries[entries.length - 1]
    if (last && last.type === 'reasoning' && last.pending === true) {
      return patch(entries, last.id, (entry) => ({
        ...entry,
        text: `${entry.text ?? ''}${chunk}`,
        pending: true,
      }))
    }
    return [
      ...entries,
      {
        id: REASONING_ID(turnId, entries.length),
        role: 'assistant',
        type: 'reasoning',
        text: chunk,
        pending: true,
      },
    ]
  }

  if (type === 'tool_start') {
    const callId = asText(event.call_id)
    return upsert(entries, {
      id: TOOL_ID(callId || `u${entries.length}`),
      role: 'tool',
      type: 'tool',
      meta: {
        tool_name: asText(event.tool_name),
        args: event.args ?? {},
        call_id: callId,
        status: 'running',
      },
    })
  }

  if (type === 'tool_result') {
    const callId = asText(event.call_id)
    const toolName = asText(event.tool_name)
    const output = outputText(event.output)
    let index = callId
      ? lastIndexWhere(
          entries,
          (entry) =>
            entry.type === 'tool' && String(entry.meta?.call_id ?? '') === callId,
        )
      : -1
    if (index < 0 && toolName) {
      index = lastIndexWhere(
        entries,
        (entry) =>
          entry.type === 'tool' &&
          String(entry.meta?.tool_name ?? '') === toolName &&
          entry.meta?.status === 'running',
      )
    }
    if (index < 0) {
      return [
        ...entries,
        {
          id: TOOL_ID(callId || `u${entries.length}`),
          role: 'tool',
          type: 'tool',
          meta: { call_id: callId, tool_name: toolName, output, status: 'ok' },
        },
      ]
    }
    const failed = asText(event.error) !== '' || event.ok === false
    return patchAt(entries, index, (entry) => ({
      ...entry,
      meta: {
        ...entry.meta,
        output: failed && !output ? asText(event.error) : output,
        status: failed ? 'error' : 'ok',
      },
    }))
  }

  if (type === 'compact_start') {
    const last = entries[entries.length - 1]
    if (last && last.type === 'compact' && last.pending === true) return entries
    return [
      ...entries,
      {
        id: `compact:${cursor.turnId ?? 'turn'}:${entries.length}`,
        role: 'system',
        type: 'compact',
        text: '',
        pending: true,
        meta: { ok: true },
      },
    ]
  }

  if (type === 'compact_delta') {
    const chunk = asText(event.content)
    if (!chunk) return entries
    const index = lastIndexWhere(entries, (entry) => entry.type === 'compact')
    if (index < 0) {
      return [
        ...entries,
        {
          id: `compact:${cursor.turnId ?? 'turn'}:${entries.length}`,
          role: 'system',
          type: 'compact',
          text: chunk,
          pending: true,
          meta: { ok: true },
        },
      ]
    }
    return patchAt(entries, index, (entry) => ({
      ...entry,
      text: `${entry.text ?? ''}${chunk}`,
      pending: true,
    }))
  }

  if (type === 'compact_done') {
    const ok = event.ok !== false
    const reason = asText(event.error)
    let next = entries
    let index = lastIndexWhere(entries, (entry) => entry.type === 'compact')
    if (index < 0) {
      next = [
        ...entries,
        {
          id: `compact:${cursor.turnId ?? 'turn'}:${entries.length}`,
          role: 'system',
          type: 'compact',
          text: '',
          pending: true,
          meta: { ok: true },
        },
      ]
      index = next.length - 1
    }
    return patchAt(next, index, (entry) => {
      const text = String(entry.text ?? '')
      return {
        ...entry,
        text: !ok && reason ? `${text}${text ? '\n\n' : ''}[失败] ${reason}` : text,
        pending: false,
        meta: { ...entry.meta, ok },
      }
    })
  }

  if (type === 'done') {
    if (!cursor.turnId) return entries
    const next = demotePending(entries, cursor.turnId)
    cursor.turnId = null
    return next
  }

  if (type === 'round_aborted') {
    // 非终态：只切模型轮，后续 delta/tool 仍属于本回合。
    const turnId = cursor.turnId || asText(event.turn_id) || 'round'
    const reason = asText(event.reason) || 'preempted'
    return [
      ...entries,
      systemEntry(`notice:round:${turnId}:${entries.length}`, `模型轮被打断（${reason}）`),
    ]
  }

  if (type === 'interrupted') {
    if (!cursor.turnId) return entries
    const reason = asText(event.reason) || 'user'
    const turnId = cursor.turnId
    const next = demotePending(entries, turnId)
    cursor.turnId = null
    return upsert(next, systemEntry(`notice:${turnId}`, `本轮被打断（${reason}）`))
  }

  if (type === 'error') {
    if (!cursor.turnId) return entries
    const turnId = cursor.turnId
    const next = demotePending(entries, turnId)
    cursor.turnId = null
    return upsert(next, systemEntry(`error:${turnId}`, asText(event.error) || '未知错误', 'error'))
  }

  if (type === 'input') {
    const id = asText(event.id)
    const state = asText(event.state)
    if (!id) return entries
    return upsert(entries, systemEntry(`input:${id}`, `input ${id} → ${state || '?'}`))
  }

  if (type === 'realm') {
    const realm = asText(event.realm)
    const name = asText(event.name)
    return [
      ...entries,
      systemEntry(
        `realm:${realm}:${name}:${cursor.turnId ?? 'none'}:${entries.length}`,
        `realm ${realm || '?'} · ${name || '?'}`,
      ),
    ]
  }

  return entries
}
