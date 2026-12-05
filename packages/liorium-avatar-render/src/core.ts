// 框架无关的舞台控制器：PIXI/模型加载交给 AvatarAdapter，soullink 引擎驱动参数与原生动画，
// 性能层负责覆盖仲裁与交互分级。Vue 组件只是这层的最小封装。
import { emotionVADPresets } from '@soullink-emotion/engine'
import type { ModelProfile, MotionStyleOptions } from '@soullink-emotion/engine'
import { Live2DAdapter } from './adapters/live2d'
import { createAudioLevelAnalyzer } from './audio'
import { DEFAULT_CUBISM_CORE_URL } from './cubism'
import { createPerformanceLayer, type NativeRequest, type PerformanceLayer } from './performance'
import { loadProfile } from './profile'
import { createSoullinkLayer, type SoullinkLayer } from './runtime'
import { MotionTokenStream, type MotionToken } from './token'
import type {
  AvatarAdapter,
  AvatarCapabilities,
  AvatarCommand,
  AvatarCommandResult,
  AvatarFrame,
  AvatarInteraction,
  AvatarInteractionKind,
  AvatarModelBounds,
  AvatarModelDragOptions,
  AvatarStageError,
  AvatarTransport,
  AvatarViewTransform,
  FrameDrivenAdapter,
  ModelBoundsAdapter,
  ProfileAwareAdapter,
  ProfileSource,
} from './types'

/** token 触发的保持时长：够长但不至于压住引擎 */
const TOKEN_HOLD_MS = 4000
/** 重度交互上报节流：事件风暴别把对话打断成碎片 */
const HEAVY_REPORT_MIN_INTERVAL_MS = 2000

/** 重度交互 → 离散情绪（引擎产出对应表情/动作） */
const INTERACTION_INTENT_EMOTIONS: Partial<Record<AvatarInteractionKind, string>> = {
  multi_tap: 'surprised',
  long_press: 'confused',
  stroke: 'shy',
}

export interface AvatarStageEventMap {
  /** 模型加载成功且能力已上报 */
  ready: { modelUrl: string; capabilities: AvatarCapabilities }
  capabilities: AvatarCapabilities
  interaction: AvatarInteraction
  error: AvatarStageError
  'model-changed': { modelUrl: string; capabilities: AvatarCapabilities }
}

export interface AvatarStageOptions {
  /** 自定义适配器（默认 Live2DAdapter，构造时不碰 DOM） */
  adapter?: AvatarAdapter
  transport?: AvatarTransport | null
  /** 挂载后自动加载的模型 URL */
  modelUrl?: string
  cubismCoreUrl?: string
  profileUrl?: string
  viewTransform?: Partial<AvatarViewTransform>
  /** 宿主预生成的 profile（profile-generator 产物） */
  profile?: ModelProfile | null
  motionStyle?: MotionStyleOptions
  personality?: Record<string, unknown>
  seed?: number
  fetch?: typeof fetch
  /** 毫秒时钟（默认 performance.now，测试可注入） */
  now?: () => number
  requestFrame?: (callback: (timestamp: number) => void) => number
  cancelFrame?: (handle: number) => void
  logger?: Pick<Console, 'warn' | 'info'>
}

export interface AvatarStage {
  mount(container: HTMLElement): Promise<void>
  unmount(): void
  loadModel(url: string, options?: { profileUrl?: string }): Promise<boolean>
  setTransport(transport: AvatarTransport | null): void
  attachAudio(source: HTMLMediaElement | AudioNode | AnalyserNode | null): void
  setSpeaking(active: boolean): void
  setViewTransform(transform: Partial<AvatarViewTransform>): void
  /** 模型包围盒（容器 px）；无模型/适配器不支持时 null。 */
  getModelBounds(): AvatarModelBounds | null
  /** 容器内坐标是否落在模型上（拖动起点判定用）。 */
  isPointOnModel(x: number, y: number): boolean
  getModelPosition(): { offsetX: number; offsetY: number }
  setModelPosition(position: { offsetX?: number; offsetY?: number }): void
  getModelScale(): number
  /** 0.1–2.0；超出会被夹到边界。 */
  setModelScale(scale: number): void
  /** 位置回正中；缩放不变。 */
  resetModelPosition(): void
  /** 绑定模型拖动（需 mount 之后）；返回解绑函数。 */
  enableModelDrag(options?: AvatarModelDragOptions): () => void
  playMotionByName(name: string): boolean
  triggerExpression(name: string): boolean
  /** 追加流式文本片段，解析 <{...}> token 并触发；返回去掉 token 的可见文本 */
  pushText(chunk: string): string
  /** 用完整累计文本刷新（不会重复触发同一 token） */
  applyText(text: string): string
  applyCommand(command: string, payload?: Record<string, unknown>): AvatarCommandResult
  getCapabilities(): AvatarCapabilities
  isReady(): boolean
  on<K extends keyof AvatarStageEventMap>(
    event: K,
    handler: (payload: AvatarStageEventMap[K]) => void,
  ): () => void
  dispose(): void
}

interface HitTestAdapter {
  resolveHitArea?: (x: number, y: number) => string
}

interface AnalyserAdapter {
  getAnalyser?: () => AnalyserNode | null
}

function isFrameDriven(adapter: AvatarAdapter): adapter is FrameDrivenAdapter {
  return typeof (adapter as Partial<FrameDrivenAdapter>).applyEngineFrame === 'function'
}

function isProfileAware(adapter: AvatarAdapter): adapter is ProfileAwareAdapter {
  return typeof (adapter as Partial<ProfileAwareAdapter>).setProfile === 'function'
}

function readAnalyser(adapter: AvatarAdapter): AnalyserNode | null {
  const candidate = adapter as AvatarAdapter & AnalyserAdapter
  return typeof candidate.getAnalyser === 'function' ? candidate.getAnalyser() : null
}

function defaultNow(): number {
  return typeof performance !== 'undefined' && typeof performance.now === 'function' ? performance.now() : Date.now()
}

export function createAvatarStage(options: AvatarStageOptions = {}): AvatarStage {
  const logger = options.logger ?? console
  const clock = options.now ?? defaultNow
  const fetcher = options.fetch ?? (typeof fetch === 'function' ? fetch : undefined)
  const view: AvatarViewTransform = {
    scale: options.viewTransform?.scale ?? 1,
    offsetX: options.viewTransform?.offsetX ?? 0,
    offsetY: options.viewTransform?.offsetY ?? 0,
  }

  const adapter: AvatarAdapter =
    options.adapter ??
    new Live2DAdapter({
      cubismCoreUrl: options.cubismCoreUrl ?? DEFAULT_CUBISM_CORE_URL,
      logger,
    })

  const handlers = new Map<string, Set<(payload: unknown) => void>>()
  const tokenStream = new MotionTokenStream()

  let container: HTMLElement | null = null
  let mounted = false
  let disposed = false
  let frameHandle: number | null = null
  let lastTickAt = 0
  let loadRequestId = 0
  let modelUrl = ''
  let profile: ModelProfile | null = null
  let profileSource: ProfileSource = 'none'
  let layer: SoullinkLayer | null = null
  let transport: AvatarTransport | null = null
  let unsubscribeMessages: (() => void) | null = null
  let lastHeavyReportAt = 0
  const pointerListeners: Array<[string, EventListener]> = []
  let draggingModel = false
  let dragConfig: AvatarModelDragOptions | null = null
  let dragDetach: (() => void) | null = null

  const performanceLayer: PerformanceLayer = createPerformanceLayer({
    adapter,
    getModelType: () => adapter.getCapabilities().model_type as string,
    getAvailableMotions: () => adapter.getCapabilities().motions,
    getAvailableExpressions: () => adapter.getCapabilities().expressions,
    getModelPath: () => modelUrl,
    getProfileSource: () => profileSource,
    getFacsKeys: () => (profile ? Object.keys(profile.parameterMap ?? {}) : []),
    getEngine: () => {
      const active = layer
      return active ? { applyVADTarget: (target, amount) => active.runtime.applyVADTarget(target, amount) } : null
    },
    onInteraction: (interaction) => reportInteraction(interaction),
    now: clock,
  })

  /**
   * 交互上报：宿主事件总是拿到；网络上报对重度交互做 2s 节流，
   * 并顺带触发一次离散情绪让角色明显有反应（faust 行为）。
   */
  function reportInteraction(interaction: AvatarInteraction): void {
    emit('interaction', interaction)
    const heavy = interaction.tier === 'heavy'
    const nowMs = clock()
    if (heavy) {
      if (nowMs - lastHeavyReportAt < HEAVY_REPORT_MIN_INTERVAL_MS) return
      lastHeavyReportAt = nowMs
      const emotion = INTERACTION_INTENT_EMOTIONS[interaction.kind]
      if (emotion && layer) {
        layer.triggerIntent({ emotion, intensity: 0.7, contextTags: ['avatar_interaction'] }, nowMs / 1000)
      }
    }
    transport?.send({ type: 'avatar.interaction', interaction })
  }

  function on<K extends keyof AvatarStageEventMap>(
    event: K,
    handler: (payload: AvatarStageEventMap[K]) => void,
  ): () => void {
    const set = handlers.get(event) ?? new Set<(payload: unknown) => void>()
    set.add(handler as (payload: unknown) => void)
    handlers.set(event, set)
    return () => set.delete(handler as (payload: unknown) => void)
  }

  function emit<K extends keyof AvatarStageEventMap>(event: K, payload: AvatarStageEventMap[K]): void {
    handlers.get(event)?.forEach((handler) => {
      try {
        handler(payload)
      } catch (error) {
        logger.warn('[avatar:stage] 事件处理器异常', event, error)
      }
    })
  }

  function emitError(message: string, cause?: unknown): void {
    emit('error', cause === undefined ? { message } : { message, cause })
  }

  function getCapabilities(): AvatarCapabilities {
    if (layer) return performanceLayer.getCapabilities()
    const base = adapter.getCapabilities()
    return { ...base, emotions: Object.keys(emotionVADPresets), at: Date.now() / 1000 }
  }

  function reportCapabilities(): void {
    const capabilities = getCapabilities()
    emit('capabilities', capabilities)
    transport?.send({ type: 'avatar.capabilities', capabilities })
  }

  function handleMessage(message: unknown): void {
    if (typeof message !== 'object' || message === null) return
    // 传输层已做 JSON.parse：这里只保证是对象，字段逐个 typeof 校验
    const record = message as Record<string, unknown>
    const type = typeof record.type === 'string' ? record.type : ''
    if (type === 'avatar.request_capabilities') {
      reportCapabilities()
      return
    }
    if (type === 'avatar.command') {
      const command = typeof record.command === 'string' ? record.command : ''
      const body = record.payload ?? record.body
      const payload =
        typeof body === 'object' && body !== null && !Array.isArray(body)
          ? (body as Record<string, unknown>)
          : {}
      const result = applyCommand(command, payload)
      transport?.send({
        type: 'avatar.command_result',
        id: record.id ?? null,
        ok: result.ok,
        ...(result.detail === undefined ? {} : { detail: result.detail }),
      })
    }
  }

  function setTransport(next: AvatarTransport | null): void {
    if (unsubscribeMessages) unsubscribeMessages()
    unsubscribeMessages = null
    transport = next ?? null
    if (!transport) return
    unsubscribeMessages = transport.onMessage(handleMessage)
  }

  // ── 每帧推进：引擎参数 + 原生动画 + 覆盖层 TTL / hover 结算 ──

  function frame(timestamp: number): void {
    if (!mounted || disposed) return
    frameHandle = (options.requestFrame ?? defaultRequestFrame)(frame)
    const nowMs = Number.isFinite(timestamp) ? timestamp : clock()
    try {
      performanceLayer.tick(nowMs / 1000)
      const active = layer
      if (!active) return
      const nowSeconds = nowMs / 1000
      const dt = lastTickAt > 0 ? Math.min(nowSeconds - lastTickAt, 0.1) : 1 / 60
      lastTickAt = nowSeconds
      const snapshot = active.update(nowSeconds, dt)
      if (isFrameDriven(adapter)) {
        const frameData: AvatarFrame = {
          params: snapshot.live2dParams ?? {},
          native: performanceLayer.resolveNativeAnimation(snapshot.nativeAnimation),
        }
        adapter.applyEngineFrame(frameData)
      }
    } catch (error) {
      logger.warn('[avatar:stage] 帧更新失败', error)
    }
  }

  function startLoop(): void {
    if (frameHandle !== null || !mounted) return
    lastTickAt = 0
    frameHandle = (options.requestFrame ?? defaultRequestFrame)(frame)
  }

  function stopLoop(): void {
    if (frameHandle === null) return
    const cancel = options.cancelFrame ?? defaultCancelFrame
    cancel(frameHandle)
    frameHandle = null
  }

  // ── 指针事件 → 交互分级 ──

  function attachPointer(target: HTMLElement): void {
    const tracker = { lastX: 0, lastY: 0, hasLast: false, x: 0, y: 0 }

    const local = (event: PointerEvent): { x: number; y: number; width: number; height: number } => {
      const rect = target.getBoundingClientRect()
      return {
        x: event.clientX - rect.left,
        y: event.clientY - rect.top,
        width: rect.width || 1,
        height: rect.height || 1,
      }
    }

    const hitArea = (): string => {
      const resolvable = adapter as AvatarAdapter & HitTestAdapter
      if (typeof resolvable.resolveHitArea !== 'function') return 'unknown'
      try {
        return resolvable.resolveHitArea(tracker.x, tracker.y) || 'unknown'
      } catch {
        return 'unknown'
      }
    }

    const metrics = (event: PointerEvent, position: { x: number; y: number; width: number; height: number }) => {
      const dx = tracker.hasLast ? position.x - tracker.lastX : 0
      const dy = tracker.hasLast ? position.y - tracker.lastY : 0
      tracker.lastX = position.x
      tracker.lastY = position.y
      tracker.hasLast = true
      tracker.x = position.x
      tracker.y = position.y
      return {
        t: clock(),
        dx,
        dy,
        buttons: event.buttons,
        hitArea,
        position: { x: position.x / position.width, y: position.y / position.height },
      }
    }

    const add = (type: string, listener: (event: PointerEvent) => void): void => {
      const wrapped = listener as unknown as EventListener
      target.addEventListener(type, wrapped)
      pointerListeners.push([type, wrapped])
    }

    add('pointerdown', (event) => {
      if (draggingModel) return
      performanceLayer.onPointer('down', metrics(event, local(event)))
    })
    add('pointermove', (event) => {
      if (draggingModel) return
      performanceLayer.onPointer('move', metrics(event, local(event)))
    })
    add('pointerup', (event) => {
      if (draggingModel) return
      performanceLayer.onPointer('up', metrics(event, local(event)))
      tracker.hasLast = false
    })
    add('pointercancel', (event) => {
      if (draggingModel) return
      performanceLayer.onPointer('upoutside', metrics(event, local(event)))
      tracker.hasLast = false
    })
    add('pointerenter', (event) => {
      if (draggingModel) return
      performanceLayer.onPointer('hover', metrics(event, local(event)))
    })
    add('pointerleave', (event) => {
      if (draggingModel) return
      performanceLayer.onPointer('hoverend', {})
      if (event.buttons !== 0) performanceLayer.onPointer('upoutside', metrics(event, local(event)))
      tracker.hasLast = false
    })
  }

  function detachPointer(): void {
    if (container) {
      for (const [type, listener] of pointerListeners) container.removeEventListener(type, listener)
    }
    pointerListeners.length = 0
  }

  // ── 模型 / profile / 引擎 ──

  async function loadModel(url: string, loadOptions?: { profileUrl?: string }): Promise<boolean> {
    const target = String(url || '').trim()
    if (!target) {
      emitError('模型 URL 不能为空')
      return false
    }
    if (!mounted) {
      emitError('舞台尚未挂载：先 await mount(container) 再加载模型')
      return false
    }
    const requestId = ++loadRequestId
    try {
      await adapter.loadModel(target, loadOptions?.profileUrl ? { profileUrl: loadOptions.profileUrl } : undefined)
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error)
      emitError(`模型加载失败：${detail}`, error)
      return false
    }
    if (requestId !== loadRequestId) return false

    const loaded = await loadProfile({
      modelUrl: target,
      ...(loadOptions?.profileUrl ?? options.profileUrl
        ? { profileUrl: loadOptions?.profileUrl ?? options.profileUrl }
        : {}),
      generated: options.profile ?? null,
      ...(fetcher ? { fetch: fetcher } : {}),
    })
    if (requestId !== loadRequestId) return false
    for (const warning of loaded.warnings) logger.warn('[avatar:stage]', warning)
    profile = loaded.profile
    profileSource = loaded.source
    modelUrl = target
    if (isProfileAware(adapter)) adapter.setProfile(loaded.profile, loaded.source)

    layer?.destroy()
    layer = null
    if (adapter.kind === 'live2d') {
      const created = createSoullinkLayer({
        profile: loaded.profile,
        ...(options.motionStyle ? { motionStyle: options.motionStyle } : {}),
        ...(options.personality ? { personality: options.personality } : {}),
        ...(options.seed === undefined ? {} : { seed: options.seed }),
        audioLevelAnalyzer: createAudioLevelAnalyzer(readAnalyser(adapter)),
      })
      created.setLipSyncEnabled(true)
      created.setIdleEnabled(true)
      layer = created
    }

    performanceLayer.clearAll('all')
    lastTickAt = 0
    const capabilities = getCapabilities()
    emit('model-changed', { modelUrl: target, capabilities })
    reportCapabilities()
    emit('ready', { modelUrl: target, capabilities })
    return true
  }

  function applyToken(token: MotionToken): void {
    if (token.kind === 'expression') triggerExpression(token.name)
    else playMotionByName(token.name)
  }

  function playMotionByName(name: string): boolean {
    const motionName = String(name || '').trim()
    if (!motionName) return false
    const request: NativeRequest =
      adapter.kind === 'images'
        ? { expression: motionName, motion: null, source: 'token', holdMs: TOKEN_HOLD_MS }
        : {
            expression: null,
            motion: { group: motionName, index: 0, priority: 'force' },
            source: 'token',
            holdMs: TOKEN_HOLD_MS,
          }
    return performanceLayer.requestNative(request)
  }

  function triggerExpression(name: string): boolean {
    const expression = String(name || '').trim()
    if (!expression) return false
    const available = adapter.getCapabilities().expressions
    if (available.length && !available.includes(expression)) return false
    return performanceLayer.requestNative({
      expression,
      motion: null,
      source: 'token',
      holdMs: TOKEN_HOLD_MS,
    })
  }

  function applyCommand(command: string, payload?: Record<string, unknown>): AvatarCommandResult {
    return performanceLayer.applyCommand(command, payload)
  }

  // ── 模型拖动 / 缩放 ──

  function getModelBounds(): AvatarModelBounds | null {
    const boundsAdapter = adapter as ModelBoundsAdapter
    if (typeof boundsAdapter.getModelBounds !== 'function') return null
    try {
      return boundsAdapter.getModelBounds()
    } catch {
      return null
    }
  }

  function localPoint(event: PointerEvent): { x: number; y: number } {
    const el = container
    if (!el) return { x: 0, y: 0 }
    const rect = el.getBoundingClientRect()
    return { x: event.clientX - rect.left, y: event.clientY - rect.top }
  }

  function isPointOnModel(x: number, y: number): boolean {
    const bounds = getModelBounds()
    if (!bounds) return false
    return (
      x >= bounds.x &&
      x <= bounds.x + bounds.width &&
      y >= bounds.y &&
      y <= bounds.y + bounds.height
    )
  }

  function clampNumber(value: number, low: number, high: number): number {
    if (!Number.isFinite(value)) return low
    if (low > high) return value
    return Math.min(Math.max(value, low), high)
  }

  function clampOffsets(offsetX: number, offsetY: number): { offsetX: number; offsetY: number } {
    const el = container
    const bounds = getModelBounds()
    if (!el || !bounds) return { offsetX, offsetY }
    const ratio = clampNumber(dragConfig?.minVisibleRatio ?? 0.6, 0.05, 1)
    const width = el.clientWidth || 1
    const height = el.clientHeight || 1
    const minX = bounds.width * ratio
    const minY = bounds.height * ratio
    const dx = offsetX - view.offsetX
    const dy = offsetY - view.offsetY
    const nextDx = clampNumber(
      dx,
      minX - (bounds.x + bounds.width),
      width - minX - bounds.x,
    )
    const nextDy = clampNumber(
      dy,
      minY - (bounds.y + bounds.height),
      height - minY - bounds.y,
    )
    return { offsetX: view.offsetX + nextDx, offsetY: view.offsetY + nextDy }
  }

  function dragStorage(): AvatarModelDragOptions['storage'] {
    if (dragConfig?.storage !== undefined) return dragConfig.storage
    try {
      return typeof localStorage === 'undefined' ? null : localStorage
    } catch {
      return null
    }
  }

  function persistDrag(offsetX: number, offsetY: number): void {
    const key = dragConfig?.persistKey
    const storage = dragStorage()
    if (!key || !storage) return
    try {
      storage.setItem(key, JSON.stringify({ offsetX, offsetY }))
    } catch {
      // 隐私模式：只在本次会话生效。
    }
  }

  function restoreDrag(): void {
    const key = dragConfig?.persistKey
    const storage = dragStorage()
    if (!key || !storage) return
    try {
      const raw = storage.getItem(key)
      if (!raw) return
      const data = JSON.parse(raw) as { offsetX?: unknown; offsetY?: unknown }
      if (typeof data.offsetX !== 'number' || typeof data.offsetY !== 'number') return
      view.offsetX = data.offsetX
      view.offsetY = data.offsetY
      adapter.setViewTransform(view.scale, view.offsetX, view.offsetY)
    } catch {
      // 坏数据就当没存过。
    }
  }

  function setModelPosition(position: { offsetX?: number; offsetY?: number }): void {
    if (typeof position.offsetX === 'number' && Number.isFinite(position.offsetX)) {
      view.offsetX = position.offsetX
    }
    if (typeof position.offsetY === 'number' && Number.isFinite(position.offsetY)) {
      view.offsetY = position.offsetY
    }
    adapter.setViewTransform(view.scale, view.offsetX, view.offsetY)
  }

  function getModelScale(): number {
    return view.scale
  }

  function setModelScale(scale: number): void {
    if (!Number.isFinite(scale)) return
    view.scale = clampNumber(scale, 0.1, 2)
    adapter.setViewTransform(view.scale, view.offsetX, view.offsetY)
  }

  function resetModelPosition(): void {
    view.offsetX = 0
    view.offsetY = 0
    adapter.setViewTransform(view.scale, view.offsetX, view.offsetY)
    persistDrag(0, 0)
  }

  function enableModelDrag(options: AvatarModelDragOptions = {}): () => void {
    const el = container
    if (!el) {
      logger.warn('[avatar:stage] enableModelDrag 需要先 mount(container)')
      return () => {}
    }
    dragDetach?.()
    dragConfig = { ...options }
    restoreDrag()

    let startX = 0
    let startY = 0
    let startOffsetX = 0
    let startOffsetY = 0

    const onDown = (event: PointerEvent): void => {
      if (event.button !== 0) return
      const point = localPoint(event)
      if (!isPointOnModel(point.x, point.y)) return
      draggingModel = true
      startX = event.clientX
      startY = event.clientY
      startOffsetX = view.offsetX
      startOffsetY = view.offsetY
      el.setPointerCapture?.(event.pointerId)
      dragConfig?.onDragStart?.()
      event.preventDefault()
    }

    const onMove = (event: PointerEvent): void => {
      if (!draggingModel) return
      const next = clampOffsets(
        startOffsetX + (event.clientX - startX),
        startOffsetY + (event.clientY - startY),
      )
      view.offsetX = next.offsetX
      view.offsetY = next.offsetY
      adapter.setViewTransform(view.scale, view.offsetX, view.offsetY)
      dragConfig?.onDragMove?.({ offsetX: view.offsetX, offsetY: view.offsetY })
      event.preventDefault()
    }

    const finish = (): void => {
      if (!draggingModel) return
      draggingModel = false
      persistDrag(view.offsetX, view.offsetY)
      dragConfig?.onDragEnd?.({ offsetX: view.offsetX, offsetY: view.offsetY })
    }

    const onUp = (): void => finish()
    const onCancel = (): void => finish()

    const onDoubleClick = (event: MouseEvent): void => {
      const el2 = container
      if (!el2) return
      const rect = el2.getBoundingClientRect()
      if (!isPointOnModel(event.clientX - rect.left, event.clientY - rect.top)) return
      resetModelPosition()
      dragConfig?.onDragEnd?.({ offsetX: 0, offsetY: 0 })
    }

    el.addEventListener('pointerdown', onDown)
    el.addEventListener('pointermove', onMove)
    el.addEventListener('pointerup', onUp)
    el.addEventListener('pointercancel', onCancel)
    el.addEventListener('dblclick', onDoubleClick)

    dragDetach = () => {
      el.removeEventListener('pointerdown', onDown)
      el.removeEventListener('pointermove', onMove)
      el.removeEventListener('pointerup', onUp)
      el.removeEventListener('pointercancel', onCancel)
      el.removeEventListener('dblclick', onDoubleClick)
      draggingModel = false
      dragConfig = null
      dragDetach = null
    }
    return dragDetach
  }

  async function mount(target: HTMLElement): Promise<void> {
    if (!target) throw new Error('mount 需要容器元素')
    if (disposed) throw new Error('舞台已 dispose，不能再次 mount')
    if (mounted) unmount()
    await adapter.mount(target)
    container = target
    mounted = true
    adapter.setViewTransform(view.scale, view.offsetX, view.offsetY)
    attachPointer(target)
    startLoop()
    if (options.modelUrl) await loadModel(options.modelUrl)
  }

  function unmount(): void {
    stopLoop()
    detachPointer()
    dragDetach?.()
    dragDetach = null
    container = null
    mounted = false
    if (adapter.kind === 'live2d') adapter.unmount()
  }

  function dispose(): void {
    if (disposed) return
    disposed = true
    stopLoop()
    detachPointer()
    dragDetach?.()
    dragDetach = null
    performanceLayer.clearAll('all')
    layer?.destroy()
    layer = null
    setTransport(null)
    tokenStream.reset()
    container = null
    mounted = false
    adapter.dispose()
  }

  setTransport(options.transport ?? null)
  if (options.profile) {
    profile = options.profile
    profileSource = 'generated'
    if (isProfileAware(adapter)) adapter.setProfile(options.profile, 'generated')
  }
  adapter.setViewTransform(view.scale, view.offsetX, view.offsetY)

  return {
    mount,
    unmount,
    loadModel,
    setTransport,
    attachAudio(source) {
      adapter.attachAudio(source)
      layer?.setAudioLevelAnalyzer(createAudioLevelAnalyzer(readAnalyser(adapter)))
    },
    setSpeaking(active) {
      adapter.setSpeaking(active)
      layer?.setVoicePlaybackActive(active)
    },
    setViewTransform(transform) {
      if (typeof transform.scale === 'number') view.scale = transform.scale
      if (typeof transform.offsetX === 'number') view.offsetX = transform.offsetX
      if (typeof transform.offsetY === 'number') view.offsetY = transform.offsetY
      adapter.setViewTransform(view.scale, view.offsetX, view.offsetY)
    },
    getModelBounds,
    isPointOnModel,
    getModelPosition() {
      return { offsetX: view.offsetX, offsetY: view.offsetY }
    },
    setModelPosition,
    getModelScale,
    setModelScale,
    resetModelPosition,
    enableModelDrag,
    playMotionByName,
    triggerExpression,
    pushText(chunk) {
      const tokens = tokenStream.push(chunk)
      for (const token of tokens) applyToken(token)
      return tokenStream.visible
    },
    applyText(text) {
      const tokens = tokenStream.apply(text)
      for (const token of tokens) applyToken(token)
      return tokenStream.visible
    },
    applyCommand,
    getCapabilities,
    isReady() {
      return modelUrl !== ''
    },
    on,
    dispose,
  }
}

function defaultRequestFrame(callback: (timestamp: number) => void): number {
  if (typeof requestAnimationFrame === 'function') return requestAnimationFrame(callback)
  return setTimeout(() => callback(defaultNow()), 16) as unknown as number
}

function defaultCancelFrame(handle: number): void {
  if (typeof cancelAnimationFrame === 'function') cancelAnimationFrame(handle)
  else clearTimeout(handle)
}
