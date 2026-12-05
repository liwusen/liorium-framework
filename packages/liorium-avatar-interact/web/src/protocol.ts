/**
 * 协议 v1 的帧类型（docs/plans/2026-11-24-avatar-live-speech.md §6.4）。
 *
 * 服务端帧的 `turn.event` 原样携带 Liorium 事件帧（14 类），前端按 `type` 处理；
 * 这里只建模页面真正消费的部分，未知事件按"忽略"处理（前向兼容）。
 */

export interface HelloFrame {
  type: 'hello'
  version: 1
  client: string
}

export interface UserMessageFrame {
  type: 'user_message'
  id: string
  text: string
  /** 已上传到 `/api/attachments` 的暂存 id（服务端转成 ``Attachment``）。 */
  attachment_ids?: string[]
}

export interface CommandFrame {
  type: 'command'
  id: string
  /** 不带 `/` 或带 `/` 都接受（服务端归一化）。 */
  name: string
  args?: string
}

export interface InterruptFrame {
  type: 'interrupt'
}

export interface ResetDialogFrame {
  type: 'reset_dialog'
}

export type ClientFrame =
  | HelloFrame
  | UserMessageFrame
  | CommandFrame
  | InterruptFrame
  | ResetDialogFrame
  | { type: 'avatar.capabilities'; capabilities: Record<string, unknown> }
  | { type: 'avatar.interaction'; interaction: Record<string, unknown> }
  | { type: 'avatar.command_result'; id: string; ok: boolean; detail?: string }

export interface TurnEvent {
  type: string
  [key: string]: unknown
}

export interface StateFrame {
  type: 'state'
  agent?: Record<string, unknown>
  models?: string[]
  avatar?: {
    conversation?: string
    tts?: boolean
    asr?: boolean
    vad?: boolean
    /** 本地 Cubism Core 的路径（空串 = 用默认官方 CDN）。 */
    cubism_core_url?: string
    /** 按住说话模式（Faust `PTT_MODE`）。 */
    ptt_mode?: boolean
    /** 页面背景（CSS 颜色/渐变）；空串用默认亮色渐变。 */
    background?: string
    attachments_max_files?: number
    attachments_max_bytes?: number
  }
}

export interface TurnFrame {
  type: 'turn'
  event: TurnEvent
}

export interface AvatarCommandFrame {
  type: 'avatar.command'
  /** 回执关联 id（REST quick 与 WS command 都会带；realm 命令可能省略）。 */
  id?: string
  command: string
  payload?: Record<string, unknown>
}

export interface AvatarRequestCapabilitiesFrame {
  type: 'avatar.request_capabilities'
}

export interface AvatarStateFrame {
  type: 'avatar.state'
  capabilities?: Record<string, unknown>
  interactions?: Array<Record<string, unknown>>
}

export interface NoticeFrame {
  type: 'notice'
  text: string
}

export interface CommandResultFrame {
  type: 'command_result'
  id: string
  ok: boolean
  detail?: string
}

export type ServerFrame =
  | StateFrame
  | TurnFrame
  | AvatarCommandFrame
  | AvatarRequestCapabilitiesFrame
  | AvatarStateFrame
  | CommandResultFrame
  | NoticeFrame

export function asServerFrame(value: unknown): ServerFrame | null {
  if (!value || typeof value !== 'object') return null
  if (!('type' in value)) return null
  const type = value.type
  if (typeof type !== 'string') return null
  if (
    type === 'state' ||
    type === 'turn' ||
    type === 'avatar.command' ||
    type === 'avatar.request_capabilities' ||
    type === 'avatar.state' ||
    type === 'command_result' ||
    type === 'notice'
  ) {
    // 只按判别式收窄：其余字段一律可选访问，未知/缺失都不炸（前向兼容）。
    const frame = value
    return frame as ServerFrame
  }
  return null
}

/** 生成一条消息 id（同一条逻辑消息在多次增量间必须稳定）。 */
export function newMessageId(prefix = 'msg'): string {
  const random =
    typeof globalThis.crypto?.randomUUID === 'function'
      ? globalThis.crypto.randomUUID()
      : Math.random().toString(16).slice(2)
  return `${prefix}-${random}`
}
