// `<{Motion}>` / `<{EXPRESSION:Name}>` 文本 token 解析（移植 faust libs/model-motion.js 的解析语义）
// 流式文本用 MotionTokenStream：跨 delta 分片的 token 不会漏，同一 token 不会重复触发。

export type MotionTokenKind = 'motion' | 'expression'

export interface MotionToken {
  kind: MotionTokenKind
  /** 动作组名 / 表情名（已去掉 EXPRESSION: 前缀） */
  name: string
  /** 原文，含 <{ }> */
  raw: string
  /** token 在完整文本中的起始偏移 */
  index: number
}

export interface ParsedMotionText {
  tokens: MotionToken[]
  /** 去掉 token 后的可见文本；未闭合的 <{ 片段会被挂起（不进入可见文本） */
  text: string
}

const EXPRESSION_PREFIX = /^expression:/i

/** 扫描完整文本中的 token；未闭合片段从可见文本中隐藏，等待后续 chunk */
export function parseMotionTokens(input: string): ParsedMotionText {
  const source = String(input ?? '')
  const tokens: MotionToken[] = []
  let visible = ''
  let cursor = 0
  while (cursor < source.length) {
    const start = source.indexOf('<{', cursor)
    if (start === -1) {
      const tail = source.slice(cursor)
      // 尾部孤立 '<' 可能是下一个 chunk 中 '<{' 的开头，先挂起
      const lastLt = tail.lastIndexOf('<')
      visible += lastLt === tail.length - 1 ? tail.slice(0, lastLt) : tail
      break
    }
    visible += source.slice(cursor, start)
    const end = source.indexOf('}>', start + 2)
    if (end === -1) break
    const inner = source.slice(start + 2, end).trim()
    // 含空白的 token 视为普通文本（与 faust 一致）
    if (inner && !/\s/.test(inner)) {
      const isExpression = EXPRESSION_PREFIX.test(inner)
      tokens.push({
        kind: isExpression ? 'expression' : 'motion',
        name: isExpression ? inner.slice('EXPRESSION:'.length).trim() : inner,
        raw: source.slice(start, end + 2),
        index: start,
      })
    }
    cursor = end + 2
  }
  return { tokens, text: visible }
}

export interface MotionTokenStreamOptions {
  /** 同名 token 的最小触发间隔（毫秒），默认 100 */
  cooldownMs?: number
  now?: () => number
}

/**
 * 流式 token 解析器。
 * - push(chunk)：追加增量文本，返回本次新识别的 token
 * - apply(text)：用完整累计文本刷新（宿主若已持有全文），同样不会重复触发
 */
export class MotionTokenStream {
  private buffer = ''
  private readonly delivered = new Set<string>()
  private readonly lastDeliveredAt = new Map<string, number>()
  private readonly cooldownMs: number
  private readonly now: () => number

  constructor(options: MotionTokenStreamOptions = {}) {
    this.cooldownMs = Number.isFinite(options.cooldownMs) ? Number(options.cooldownMs) : 100
    this.now = options.now ?? (() => Date.now())
  }

  push(chunk: string): MotionToken[] {
    this.buffer += String(chunk ?? '')
    return this.collect()
  }

  apply(text: string): MotionToken[] {
    this.buffer = String(text ?? '')
    return this.collect()
  }

  get text(): string {
    return this.buffer
  }

  /** 可见文本（token 与未闭合片段都不出现） */
  get visible(): string {
    return parseMotionTokens(this.buffer).text
  }

  reset(): void {
    this.buffer = ''
    this.delivered.clear()
    this.lastDeliveredAt.clear()
  }

  private collect(): MotionToken[] {
    const { tokens } = parseMotionTokens(this.buffer)
    const fresh: MotionToken[] = []
    const now = this.now()
    for (const token of tokens) {
      const key = `${token.kind}:${token.name}@${token.index}`
      if (this.delivered.has(key)) continue
      this.delivered.add(key)
      const nameKey = `${token.kind}:${token.name}`
      const last = this.lastDeliveredAt.get(nameKey)
      if (last !== undefined && now - last < this.cooldownMs) continue
      this.lastDeliveredAt.set(nameKey, now)
      fresh.push(token)
    }
    return fresh
  }
}
