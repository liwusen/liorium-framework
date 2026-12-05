/**
 * 把协议 v1 的回合事件折叠成 `liorium-msg-render` 的条目列表。
 *
 * 纯函数：输入旧数组与一条事件，输出新数组（气泡靠 `entryKey` 复用节点，
 * 所以这里只改"内容变了的那条"，不重建整个列表）。
 *
 * 排序语义与 Faust `app.js` 一致：**按事件到达顺序追加分段**。
 * - `delta` 只并入紧邻的最后一条 md；前面若已有思考/工具，就新起一段正文；
 * - `reasoning_delta` 只并入紧邻的最后一条 reasoning；中间隔着正文/工具就新起一张卡；
 * - `tool_start` 永远追加一张新卡，`tool_result` 回填同 `call_id` 的那张。
 * 这样思考、工具、正文会严格按模型实际产生的顺序交叉显示。
 *
 * 关键点：Liorium 的 `delta` / `reasoning_delta` 帧**不带 turn_id**，回合身份由
 * `start` 帧确定 —— 因此调用方传一个可变的 `TurnCursor`，本模块在 `start` 时写入、
 * 在终态帧清空。没有活动回合的增量会被忽略，避免上一轮迟到的事件混进新的用户气泡。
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
    if (predicate(entries[index] as MessageEntry)) return index
  }
  return -1
}

/** 本回合内文本/思考的 pending 只在 `done` 时统一落定。 */
function demotePending(entries: MessageEntry[], turnId: string | null): MessageEntry[] {
  if (!turnId) return entries
  const prefix = TURN_PREFIX(turnId)
  let changed = false
  const next = entries.map((entry) => {
    if (
      entry.pending === true &&
      typeof entry.id === 'string' &&
      entry.id.startsWith(prefix)
    ) {
      changed = true
      return { ...entry, pending: false }
    }
    return entry
  })
  return changed ? next : entries
}

export function addUserEntry(entries: MessageEntry[], text: string, id: string): MessageEntry[] {
  return upsert(entries, { id, role: 'user', type: 'text', text })
}

export function addSystemEntry(entries: MessageEntry[], text: string, id: string): MessageEntry[] {
  return upsert(entries, { id, role: 'system', type: 'text', text })
}

/**
 * 应用一条 `turn` 事件。
 *
 * `visibleDelta`：TTS 管线剥掉动作 token 后的可见文本（调用方传入；缺省用原始
 * `content`）。返回新数组，并就地更新 `cursor.turnId`（回合身份是串行事实）。
 */
export function applyTurnEvent(
  entries: MessageEntry[],
  event: Record<string, unknown>,
  cursor: TurnCursor,
  visibleDelta?: string,
): MessageEntry[] {
  const type = asText(event.type)

  if (type === 'start') {
    cursor.turnId = asText(event.turn_id)
    // 不预建空正文：Faust 也是等第一条 delta 才 push，避免最终正文被固定在思考卡之前。
    return entries
  }

  if (type === 'delta') {
    const turnId = cursor.turnId
    if (!turnId) return entries
    const chunk = visibleDelta ?? asText(event.content)
    if (!chunk) return entries
    const last = entries[entries.length - 1]
    if (last && last.role === 'assistant' && last.type === 'md' && last.pending === true) {
      return patch(entries, String(last.id), (entry) => ({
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
      return patch(entries, String(last.id), (entry) => ({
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
    if (!cursor.turnId) return entries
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
    if (!cursor.turnId) return entries
    const callId = asText(event.call_id)
    const toolName = asText(event.tool_name)
    const output = asText(event.output)
    let index = callId
      ? lastIndexWhere(
          entries,
          (entry) =>
            entry.type === 'tool' && String(entry.meta?.call_id ?? '') === callId,
        )
      : -1
    // call_id 缺失/不匹配时退回「最后一个同名且仍在运行的工具」，与 Faust 一致。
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
    return patchAt(entries, index, (entry) => ({
      ...entry,
      meta: { ...entry.meta, output, status: 'ok' },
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

  if (type === 'interrupted' || type === 'round_aborted') {
    if (!cursor.turnId) return entries
    const reason = asText(event.reason) || 'user'
    const turnId = cursor.turnId
    const next = demotePending(entries, turnId)
    cursor.turnId = null
    return upsert(next, {
      id: `notice:${turnId}`,
      role: 'system',
      type: 'text',
      text: `本轮被打断（${reason}）`,
    })
  }

  if (type === 'error') {
    if (!cursor.turnId) return entries
    const turnId = cursor.turnId
    const next = demotePending(entries, turnId)
    cursor.turnId = null
    return upsert(next, {
      id: `error:${turnId}`,
      role: 'system',
      type: 'error',
      text: asText(event.error) || '未知错误',
    })
  }

  // input / 未知类型：不改变条目。
  return entries
}
