/**
 * 条目内容渲染：marked + DOMPurify，代码块复制按钮，可选 mermaid 水合。
 *
 * 这里只产出「内容 HTML」，卡片外壳（标题、折叠开关）由组件负责，
 * 便于在非 Vue 场景直接拼装。
 */

import DOMPurify from 'dompurify'
import type { Config, DOMPurify as DOMPurifyInstance } from 'dompurify'
import { Marked, Renderer } from 'marked'
import type { Tokens } from 'marked'
import { escapeHtml, stableStringify } from './types'

type Sanitizer = Pick<DOMPurifyInstance, 'sanitize'>

let sanitizer: Sanitizer | null = null

/** 浏览器与 jsdom 下 dompurify 默认导出是实例；纯 Node 下是工厂函数。 */
function resolveSanitizer(): Sanitizer {
  if (sanitizer) return sanitizer
  const candidate = DOMPurify as unknown as Sanitizer & ((root?: unknown) => Sanitizer)
  sanitizer =
    typeof candidate.sanitize === 'function'
      ? candidate
      : candidate(typeof window === 'undefined' ? undefined : window)
  return sanitizer
}

const SANITIZE_CONFIG: Config = {
  ADD_ATTR: ['target', 'rel'],
  FORBID_TAGS: ['style', 'form', 'input', 'textarea', 'select'],
}

/** 清理任意 HTML 片段，用于所有进 DOM 的富文本。 */
export function sanitizeHtml(html: string): string {
  return String(resolveSanitizer().sanitize(html, SANITIZE_CONFIG))
}

function safeLanguage(lang: string | undefined): string {
  const first = (lang ?? '').trim().split(/\s+/)[0] ?? ''
  return first.replace(/[^\w+#.-]/g, '')
}

const renderer = new Renderer()
renderer.code = ({ text, lang }: Tokens.Code): string => {
  const language = safeLanguage(lang)
  const body = escapeHtml(text)
  if (language === 'mermaid') {
    return `<div class="lr-mermaid" data-lr-mermaid><pre><code class="language-mermaid">${body}</code></pre></div>`
  }
  const codeClass = language ? ` class="language-${language}"` : ''
  return (
    '<div class="lr-code" data-lr-code>' +
    '<button type="button" class="lr-code__copy" data-lr-copy aria-label="复制代码">复制</button>' +
    `<pre><code${codeClass}>${body}</code></pre>` +
    '</div>'
  )
}

const markdown = new Marked({ gfm: true, breaks: true, renderer })

/** Markdown 渲染并清理。 */
export function renderMarkdown(text: string): string {
  const raw = markdown.parse(text ?? '', { async: false })
  return sanitizeHtml(typeof raw === 'string' ? raw : String(raw))
}

/** 工具参数摘要：单行、截断。 */
export function summarizeToolArgs(args: unknown, maxLength = 120): string {
  if (args === undefined || args === null) return ''
  let text: string
  if (typeof args === 'string') text = args
  else if (typeof args === 'number' || typeof args === 'boolean') text = String(args)
  else text = stableStringify(args)
  const flat = text.replace(/\s+/g, ' ').trim()
  if (maxLength > 0 && flat.length > maxLength) return `${flat.slice(0, maxLength - 1)}…`
  return flat
}

export type MermaidRenderer = (source: string, container: HTMLElement) => void | Promise<void>

/**
 * 对 root 内未水合的 mermaid 代码块调用宿主钩子。
 * 未提供钩子时保留原始代码块，不做任何替换。
 */
export async function hydrateMermaid(
  root: ParentNode,
  renderer: MermaidRenderer,
): Promise<void> {
  const nodes = Array.from(root.querySelectorAll<HTMLElement>('[data-lr-mermaid]'))
  for (const node of nodes) {
    if (node.dataset.lrMermaidState !== undefined) continue
    node.dataset.lrMermaidState = 'pending'
    const source = node.querySelector('code')?.textContent ?? ''
    if (source.trim() === '') {
      node.dataset.lrMermaidState = 'empty'
      continue
    }
    try {
      await renderer(source, node)
      node.dataset.lrMermaidState = 'done'
    } catch (error) {
      node.dataset.lrMermaidState = 'error'
      console.warn('[liorium-msg-render] mermaid 渲染失败', error)
    }
  }
}
