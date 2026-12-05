/**
 * 结果气泡条目渲染：从 Faust `frontend/libs/bubble-utils.js` 移植的纯函数。
 *
 * 输出的是**气泡内部**的 HTML（`.result-bubble-main` / `.thinking-card`），
 * 外壳（`#asrBubble`）与配色由 `liorium-chat-ui` 负责。宿主维护 entries 数组；
 * `entryKey` 复用 DOM 节点，`entryHash` 判断内容是否变化，
 * `patchEntryNode` 就地打补丁（保留 `<details>` 的 open 状态）。
 */

import { escapeHtml, stableStringify, type MessageEntry } from './types'
import { renderMarkdown } from './render'

/** 气泡渲染源：用户 / AI / 错误（决定 `用户：` 前缀与配色）。 */
export type BubbleSource = 'user' | 'ai' | 'error'

const MARKDOWN_CACHE_LIMIT = 50
const markdownCache = new Map<string, string>()

function cachedMarkdown(text: string): string {
  const key = String(text ?? '')
  const hit = markdownCache.get(key)
  if (hit !== undefined) {
    markdownCache.delete(key)
    markdownCache.set(key, hit)
    return hit
  }
  const html = renderMarkdown(key)
  markdownCache.set(key, html)
  if (markdownCache.size > MARKDOWN_CACHE_LIMIT) {
    const oldest = markdownCache.keys().next().value
    if (oldest !== undefined) markdownCache.delete(oldest)
  }
  return html
}

/** 用户消息加前缀；错误原文直出（与 Faust 一致）。 */
export function formatBubbleText(source: BubbleSource, text: string): string {
  const raw = String(text ?? '').trim()
  if (!raw) return ''
  return source === 'user' ? `用户：${raw}` : raw
}

/** 工具参数：字符串原样，其它 JSON 美化；不可序列化时退化为 String。 */
export function formatToolValue(value: unknown): string {
  if (value === null || value === undefined) return ''
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

/** 工具调用的一行摘要（Faust 的中文措辞）。 */
export function summarizeToolCall(toolName: string, args: unknown): string {
  const name = String(toolName || '').trim()
  const payload = args && typeof args === 'object' ? (args as Record<string, unknown>) : {}
  const pick = (...keys: string[]): unknown =>
    keys.map((key) => payload[key]).find((value) => value !== undefined && value !== null && value !== '')

  if (name === 'read') return `读取文件: ${String(pick('uri', 'path', 'file_path') || '-')}`
  if (name === 'execute') return `执行命令: ${String(pick('code', 'command') || '-')}`
  if (name === 'write') return `写入目标: ${String(pick('path', 'uri') || '-')}`
  if (name === 'edit') return `编辑文件: ${String(pick('path', 'uri') || '-')}`
  if (name === 'search') return `搜索内容: ${String(pick('pattern', 'query') || '-')}`
  if (name === 'find') {
    const patterns = Array.isArray(payload.patterns)
      ? payload.patterns.join(', ')
      : pick('patterns') || '-'
    return `查找文件: ${String(patterns)}`
  }
  const keys = Object.keys(payload).slice(0, 2)
  if (!keys.length) return `工具调用:${name}`
  const values = keys.map((key) => `${key}=${String(payload[key])}`)
  return `工具调用:${name}:${values.join(', ')}`
}

/**
 * 条目稳定键：`tool` 用 call_id，其余用下标（与 Faust 同构）。
 * 宿主的 entries 每轮整体替换，下标在同一轮内稳定即可。
 */
export function entryKey(source: BubbleSource, entry: MessageEntry, index: number): string {
  void source
  if (entry && entry.type === 'tool') {
    const callId = entry.meta?.call_id
    return `tool:${callId !== undefined && callId !== null && callId !== '' ? String(callId) : `u${index}`}`
  }
  return `${(entry && entry.type) || 'text'}:${index}`
}

function toolState(entry: MessageEntry): { callId: string; toolName: string; args: unknown; output: string; done: boolean; error: boolean } {
  const meta = entry.meta ?? {}
  const status = typeof meta.status === 'string' ? meta.status : ''
  return {
    callId: String(meta.call_id ?? ''),
    toolName: String(meta.tool_name ?? '未知工具'),
    args: meta.args,
    output: typeof meta.output === 'string' ? meta.output : '',
    done: status === 'ok' || status === 'error',
    error: status === 'error',
  }
}

/** 内容指纹：只覆盖影响渲染的字段（不含 `<details>` 的 open 状态）。 */
export function entryHash(entry: MessageEntry, source: BubbleSource): string {
  if (!entry || typeof entry !== 'object') return 'null'
  const parts: string[] = [entry.type, String(entry.pending ?? false)]
  if (entry.type === 'text') parts.push(`${source}:${entry.text ?? ''}`)
  else if (entry.type === 'md') parts.push(`md:${entry.text ?? ''}`)
  else if (entry.type === 'reasoning') parts.push(`r:${entry.text ?? ''}`)
  else if (entry.type === 'compact') {
    parts.push(`compact:${entry.text ?? ''}:${String(entry.meta?.ok ?? true)}`)
  } else if (entry.type === 'tool') {
    const state = toolState(entry)
    parts.push(state.callId, state.toolName, stableStringify(state.args ?? null), state.output, String(state.done))
  } else if (entry.type === 'error') parts.push(`error:${entry.text ?? ''}`)
  return parts.join('\u0001')
}

/** 单条目 HTML；空文本的 text 条目返回空串（占位节点由调用方决定）。 */
export function renderEntryHtml(
  source: BubbleSource,
  entry: MessageEntry,
  index: number,
  reasoningIndex?: number,
  compactIndex?: number,
): string {
  if (!entry || typeof entry !== 'object') return ''

  if (entry.type === 'reasoning') {
    const raw = String(entry.text ?? '')
    return (
      '<section class="thinking-card">' +
      `<details class="thinking-details" data-r="${reasoningIndex ?? index}">` +
      '<summary class="thinking-summary">' +
      '<span class="thinking-arrow">&#9654;</span>' +
      '<span class="thinking-divider"></span>' +
      `<span class="thinking-word-count">思考:${escapeHtml(raw).length}字</span>` +
      '</summary>' +
      '<div class="thinking-body">' +
      `<div class="thinking-content">${escapeHtml(raw)}</div>` +
      '</div>' +
      '</details>' +
      '</section>'
    )
  }

  if (entry.type === 'compact') {
    const ok = entry.meta?.ok !== false
    const done = entry.pending !== true
    const statusText = !done ? '进行中' : ok ? '已完成' : '失败'
    const statusClass = !done ? '' : ok ? ' compact-status-done' : ' compact-status-error'
    const body = done
      ? `<div class="thinking-content compact-content md-block">${cachedMarkdown(String(entry.text ?? ''))}</div>`
      : `<div class="thinking-content compact-content">${escapeHtml(String(entry.text ?? ''))}</div>`
    return (
      '<section class="thinking-card compact-card">' +
      `<details class="thinking-details compact-details" data-c="${compactIndex ?? index}">` +
      '<summary class="thinking-summary">' +
      '<span class="thinking-arrow">&#9654;</span>' +
      '<span class="thinking-divider"></span>' +
      '<span class="thinking-label compact-label">会话压缩</span>' +
      `<span class="thinking-status compact-status${statusClass}">${statusText}</span>` +
      '</summary>' +
      `<div class="thinking-body">${body}</div>` +
      '</details>' +
      '</section>'
    )
  }

  if (entry.type === 'text' || entry.type === 'error') {
    const formatted = formatBubbleText(source, String(entry.text ?? ''))
    if (!formatted) return ''
    return `<div class="result-bubble-main">${escapeHtml(formatted)}</div>`
  }

  if (entry.type === 'md') {
    return `<div class="result-bubble-main md-block">${cachedMarkdown(String(entry.text ?? ''))}</div>`
  }

  if (entry.type !== 'tool') return ''

  const state = toolState(entry)
  const label = escapeHtml(summarizeToolCall(state.toolName, state.args ?? {}))
  const argsText = escapeHtml(formatToolValue(state.args ?? {}))
  const outputText = escapeHtml(formatToolValue(state.output))
  const callId = escapeHtml(state.callId || `tool-${index}`)
  const stateText = state.error ? '失败' : state.done ? '完成' : '运行中'
  return (
    '<section class="thinking-card">' +
    `<details class="thinking-details" data-call-id="${callId}">` +
    '<summary class="thinking-summary">' +
    '<span class="thinking-arrow">&#9654;</span>' +
    '<span class="thinking-divider"></span>' +
    `<span class="thinking-label">${label}</span>` +
    `<span class="thinking-status">${stateText}</span>` +
    '</summary>' +
    '<div class="thinking-body">' +
    '<div class="thinking-section-label">参数</div>' +
    `<pre class="thinking-pre">${argsText || '(空)'}</pre>` +
    '<div class="thinking-section-label">返回值</div>' +
    `<pre class="thinking-pre">${outputText || (state.done ? '(空)' : '等待...')}</pre>` +
    '</div>' +
    '</details>' +
    '</section>'
  )
}

/** 全部条目拼成 HTML（跳过空文本条目）。 */
export function renderEntriesHtml(source: BubbleSource, entries: MessageEntry[]): string {
  const blocks: string[] = []
  let reasoningIndex = 0
  let compactIndex = 0
  const items = Array.isArray(entries) ? entries : []
  for (let index = 0; index < items.length; index += 1) {
    const entry = items[index] as MessageEntry
    const isReasoning = entry?.type === 'reasoning'
    const isCompact = entry?.type === 'compact'
    const html = renderEntryHtml(
      source,
      entry,
      index,
      isReasoning ? reasoningIndex++ : reasoningIndex,
      isCompact ? compactIndex++ : compactIndex,
    )
    if (html) blocks.push(html)
  }
  return blocks.join('')
}

/** 就地更新一个条目节点；返回 `false` 表示节点形态不兼容，需要重建。 */
export function patchEntryNode(
  node: HTMLElement | null,
  source: BubbleSource,
  entry: MessageEntry,
  index: number,
  reasoningIndex?: number,
  compactIndex?: number,
): boolean {
  if (!node || !entry || typeof entry !== 'object') return false

  if (entry.type === 'reasoning') {
    const content = node.querySelector<HTMLElement>('.thinking-content')
    const counter = node.querySelector<HTMLElement>('.thinking-word-count')
    if (!content || !counter) return false
    const raw = String(entry.text ?? '')
    content.textContent = raw
    counter.textContent = `思考:${escapeHtml(raw).length}字`
    return true
  }

  if (entry.type === 'compact') {
    const details = node.querySelector<HTMLDetailsElement>('details.thinking-details')
    const content = node.querySelector<HTMLElement>('.compact-content')
    const status = node.querySelector<HTMLElement>('.compact-status')
    if (!details || !content || !status) return false
    if (details.dataset.c !== String(compactIndex ?? index)) return false
    const ok = entry.meta?.ok !== false
    const done = entry.pending !== true
    if (done) {
      content.classList.add('md-block')
      content.innerHTML = cachedMarkdown(String(entry.text ?? ''))
    } else {
      content.classList.remove('md-block')
      content.textContent = String(entry.text ?? '')
    }
    status.textContent = !done ? '进行中' : ok ? '已完成' : '失败'
    status.classList.toggle('compact-status-done', done && ok)
    status.classList.toggle('compact-status-error', done && !ok)
    return true
  }

  if (entry.type === 'text' || entry.type === 'error') {
    const formatted = formatBubbleText(source, String(entry.text ?? ''))
    const main = node.firstElementChild
    if (!main) return formatted === ''
    if (!main.classList.contains('result-bubble-main') || main.classList.contains('md-block')) {
      return false
    }
    if (main.textContent !== formatted) main.textContent = formatted
    return true
  }

  if (entry.type === 'md') {
    const main = node.firstElementChild
    if (!main || !main.classList.contains('md-block')) return false
    main.innerHTML = cachedMarkdown(String(entry.text ?? ''))
    return true
  }

  if (entry.type === 'tool') {
    const details = node.querySelector<HTMLDetailsElement>('details.thinking-details')
    const state = toolState(entry)
    const expected = state.callId || `tool-${index}`
    if (!details || details.dataset.callId !== expected) return false
    const label = details.querySelector<HTMLElement>('.thinking-label')
    const status = details.querySelector<HTMLElement>('.thinking-status')
    const pres = details.querySelectorAll<HTMLElement>('.thinking-pre')
    if (!label || !status || pres.length < 2) return false
    const argsPre = pres[0]
    const outputPre = pres[1]
    if (!argsPre || !outputPre) return false
    label.textContent = summarizeToolCall(state.toolName, state.args ?? {})
    status.textContent = state.error ? '失败' : state.done ? '完成' : '运行中'
    argsPre.textContent = formatToolValue(state.args ?? {}) || '(空)'
    outputPre.textContent =
      formatToolValue(state.output) || (state.done ? '(空)' : '等待...')
    return true
  }

  return false
}
