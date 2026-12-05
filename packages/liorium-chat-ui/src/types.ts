/** 组件对外类型（与 live 页面的 props 一一对应）。 */

export type ChatSource = 'user' | 'ai' | 'error'

export type AttachmentStatus = 'uploading' | 'ready' | 'failed'

export interface AttachmentChip {
  id: string
  name: string
  kind: 'image' | 'file' | 'audio' | 'video' | (string & {})
  mime?: string
  size?: number
  status?: AttachmentStatus
}

export interface QuickItem {
  /** 动作名（`asr.toggle` / `stop` / `motion.random` / `model.set` / `ptt.down`）。 */
  name: string
  label: string
  title?: string
  icon?: string
  active?: boolean
  disabled?: boolean
  /** 按住生效（PTT）；pointerdown/up 分别触发 hold-start/hold-end。 */
  holdable?: boolean
}

export interface AutocompleteItem {
  name: string
  usage: string
  detail?: string
  insert_text?: string
  kind?: 'command' | 'skill' | 'model' | (string & {})
}

export interface UsageInfo {
  used?: number | null
  window?: number | null
  stale?: boolean
}

export interface Point {
  x: number
  y: number
}
