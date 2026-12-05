/** liorium-chat-ui：Faust 同款 Chat-Composer / 快捷栏 / 结果气泡 / 状态栏。 */
import './tokens.css'
import './style.css'

export { default as Composer } from './Composer.vue'
export { default as QuickBar } from './QuickBar.vue'
export { default as ResultBubble } from './ResultBubble.vue'
export { default as StatusDock } from './StatusDock.vue'
export { default as SlashAutocomplete } from './SlashAutocomplete.vue'

export type {
  AttachmentChip,
  AttachmentStatus,
  AutocompleteItem,
  ChatSource,
  Point,
  QuickItem,
  UsageInfo,
} from './types'

export { formatTokenCount, formatUsage } from './format'
export {
  clampToViewport,
  createSessionStore,
  type SessionStore,
  type Size,
  type Viewport,
} from './position'
export { attachDrag, type DragOptions } from './drag'
export { ICONS, iconSvg } from './icons'
