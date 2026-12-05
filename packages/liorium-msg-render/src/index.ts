/**
 * liorium-msg-render：条目渲染内核。
 *
 * - Markdown / 代码块 / mermaid 水合（`render.ts`）；
 * - 结果气泡条目 HTML 与就地补丁（`bubble.ts`，从 Faust `bubble-utils.js` 移植）。
 *
 * 外层容器（气泡、快捷栏、输入栏）在 `liorium-chat-ui`；本包不持有 Vue 组件。
 */
import './style.css'

export type {
  CompactMeta,
  EntryMeta,
  EntryRole,
  EntryType,
  MessageEntry,
  ToolMeta,
  ToolStatus,
} from './types'
export { escapeHtml, stableStringify } from './types'

export type { MermaidRenderer } from './render'
export {
  hydrateMermaid,
  renderMarkdown,
  sanitizeHtml,
  summarizeToolArgs,
} from './render'

export type { BubbleSource } from './bubble'
export {
  entryHash,
  entryKey,
  formatBubbleText,
  formatToolValue,
  patchEntryNode,
  renderEntriesHtml,
  renderEntryHtml,
  summarizeToolCall,
} from './bubble'
