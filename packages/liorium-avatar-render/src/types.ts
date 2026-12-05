// 公共类型：适配器接口、能力快照、交互事件、传输层。
import type { ModelProfile, NativeAnimationDirective } from '@soullink-emotion/engine'

export type AvatarKind = 'live2d' | 'vrm' | 'images' | 'unknown'

/** profile 来源：generated（宿主预生成）| cached（模型同目录的 profile 文件）| fallback（标准映射回退）| none */
export type ProfileSource = 'generated' | 'cached' | 'fallback' | 'none'

/** 能力快照：后端 AvatarRealm 据此缓存"这个模型真实能做什么" */
export interface AvatarCapabilities {
  model_type: AvatarKind | string
  model_path: string
  emotions: string[]
  expressions: string[]
  motions: string[]
  facs_keys: string[]
  profile_source: ProfileSource | string
  /** 生成时刻（秒，墙钟） */
  at: number
}

/** 交互分级：与后端 AvatarRealm 的分级键一致 */
export type AvatarInteractionTier = 'light' | 'heavy'
export type AvatarInteractionKind = 'tap' | 'stroke' | 'multi_tap' | 'long_press' | 'hover'

export interface AvatarInteraction {
  tier: AvatarInteractionTier
  kind: AvatarInteractionKind
  count: number
  duration_ms: number
  distance_px: number
  excursion_px: number
  reversals: number
  area: string
  position: { x: number; y: number }
  model_type: string
  /** 事件时刻（秒，来自指针事件时钟） */
  at: number
  summary: string
}

export type ClearScope = 'all' | 'facs' | 'native'

/**
 * 渲染适配器：Live2D 是当前唯一实现，接口保留 VRM / 图片模型的扩展位。
 * 所有方法必须容忍"尚未加载模型"（返回 false / 空操作），不得抛异常。
 */
export interface AvatarAdapter {
  readonly kind: AvatarKind
  mount(container: HTMLElement): Promise<void>
  unmount(): void
  loadModel(url: string, options?: { profileUrl?: string }): Promise<void>
  setEmotion(name: string, intensity: number): boolean
  setExpression(name: string, holdMs: number): boolean
  playMotion(group: string, index: number, holdMs: number): boolean
  setParameters(facs: Record<string, number>, holdMs: number): boolean
  clear(scope: ClearScope): void
  getCapabilities(): AvatarCapabilities
  attachAudio(source: HTMLMediaElement | AudioNode | AnalyserNode | null): void
  setSpeaking(active: boolean): void
  setViewTransform(scale: number, offsetX: number, offsetY: number): void
  dispose(): void
}

/** 引擎每帧产出的参数与原生动画指令 */
export interface AvatarFrame {
  params: Record<string, number>
  /** undefined = 本帧不下发原生动画（覆盖槽存活）；null = 清除原生动画 */
  native: NativeAnimationDirective | null | undefined
}

/** 需要每帧接收引擎帧的适配器（注入式渲染，如 Live2D）；不实现则退化为只响应命令 */
export interface FrameDrivenAdapter extends AvatarAdapter {
  applyEngineFrame(frame: AvatarFrame): void
}

/** 能接收 soullink profile 的适配器（FACS → 参数映射需要 parameterMap） */
export interface ProfileAwareAdapter extends AvatarAdapter {
  setProfile(profile: ModelProfile, source?: ProfileSource): void
}

export type AvatarViewTransform = { scale: number; offsetX: number; offsetY: number }

/** 模型在容器坐标系里的包围盒（拖动/夹取用，单位 px）。 */
export interface AvatarModelBounds {
  x: number
  y: number
  width: number
  height: number
}

/** 能报告模型包围盒的适配器（Live2D 实现；其它适配器可省）。 */
export interface ModelBoundsAdapter extends AvatarAdapter {
  getModelBounds(): AvatarModelBounds | null
}

/** 拖动持久化用的最小存储面（默认 localStorage）。 */
export interface AvatarDragStorage {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem?(key: string): void
}

export interface AvatarModelDragOptions {
  /** 提供了就写 localStorage（`{offsetX, offsetY}`）。 */
  persistKey?: string
  storage?: AvatarDragStorage | null
  /** 模型至少有多少比例留在容器内（默认 0.6）。 */
  minVisibleRatio?: number
  onDragStart?(): void
  /** 每次指针移动后（已更新 view transform），用于重排跟随模型的面板。 */
  onDragMove?(position: { offsetX: number; offsetY: number }): void
  onDragEnd?(position: { offsetX: number; offsetY: number }): void
}

export interface AvatarCommand {
  command: string
  payload?: Record<string, unknown>
  id?: string
}

export interface AvatarCommandResult {
  ok: boolean
  detail?: string
  [key: string]: unknown
}

export interface AvatarTransport {
  send(message: unknown): void
  /** 注册入站消息处理；返回取消注册函数 */
  onMessage(handler: (message: unknown) => void): () => void
  close(): void
  /** 连接断开（含非主动关闭）时通知上层 */
  onClose?(handler: () => void): () => void
  /** 连接就绪时通知上层（可选） */
  onOpen?(handler: () => void): () => void
}

export interface AvatarStageError {
  message: string
  cause?: unknown
}
