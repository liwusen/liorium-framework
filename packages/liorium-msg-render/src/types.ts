/**
 * 消息条目模型。
 *
 * 宿主负责维护条目对象（同一回合的条目顺序稳定）；气泡渲染层用
 * `bubble.entryKey` 复用 DOM 节点、用 `bubble.entryHash` 判断内容是否变化。
 */

export type EntryType = 'text' | 'md' | 'reasoning' | 'tool' | 'compact' | 'error'

export type EntryRole = 'user' | 'assistant' | 'system' | 'tool'

/** 工具调用状态，宿主可传任意字符串，常用值为 running/ok/error。 */
export type ToolStatus = 'running' | 'ok' | 'error' | (string & {})

export interface ToolMeta {
  tool_name?: string
  args?: unknown
  output?: string
  call_id?: string
  status?: ToolStatus
}

export interface CompactMeta {
  /** 压缩是否成功；false 时卡片按失败样式渲染。 */
  ok?: boolean
  summary?: string
}

/** 条目附加字段；保留索引签名让宿主扩展。 */
export interface EntryMeta extends ToolMeta, CompactMeta {
  [key: string]: unknown
}

export interface MessageEntry {
  /** 逻辑消息 id，同一消息的多次增量必须保持不变。 */
  id: string
  role: EntryRole | (string & {})
  type: EntryType
  /** text/md/reasoning/error 的正文。 */
  text?: string
  meta?: EntryMeta
  /** 时间戳，毫秒或可解析的日期字符串，可选。 */
  ts?: number | string
  /** 是否为流式中的临时条目，不影响渲染，但参与 hash。 */
  pending?: boolean
}

const HTML_ESCAPES: Record<string, string> = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
}

export function escapeHtml(text: string): string {
  return text.replace(/[&<>"']/g, (ch) => HTML_ESCAPES[ch] ?? ch)
}

/**
 * 稳定的 JSON 序列化：对象键排序，保证相同内容得到相同字符串。
 * 无法序列化（循环引用等）时退化为 String(value)。
 */
export function stableStringify(value: unknown): string {
  try {
    return stringifyValue(value, new Set())
  } catch {
    return String(value)
  }
}

function stringifyValue(value: unknown, seen: Set<object>): string {
  if (value === null || typeof value !== 'object') {
    if (typeof value === 'number' && !Number.isFinite(value)) return JSON.stringify(String(value))
    if (typeof value === 'undefined') return '"undefined"'
    if (typeof value === 'function' || typeof value === 'symbol') return JSON.stringify(String(value))
    return JSON.stringify(value) ?? 'null'
  }
  const object = value as object
  if (seen.has(object)) throw new TypeError('circular value')
  seen.add(object)
  let out: string
  if (Array.isArray(object)) {
    out = `[${object.map((item) => stringifyValue(item, seen)).join(',')}]`
  } else {
    const record = object as Record<string, unknown>
    const keys = Object.keys(record).sort()
    out = `{${keys.map((key) => `${JSON.stringify(key)}:${stringifyValue(record[key], seen)}`).join(',')}}`
  }
  seen.delete(object)
  return out
}

