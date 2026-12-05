// Live2D 渲染适配器：PIXI Application + pixi-live2d-display(cubism4) + beforeModelUpdate 参数注入。
// pixi / cubism4 全部动态 import：构造不碰 DOM（Node/SSR 安全），mount() 才要求浏览器环境。
import { emotionVADPresets, facsKeys } from '@soullink-emotion/engine'
import type { ModelProfile, NativeAnimationDirective, ParameterMapRule } from '@soullink-emotion/engine'
import type * as PixiTypes from 'pixi.js'
import type { Live2DModel } from 'pixi-live2d-display/cubism4'
import { loadCubismCore, DEFAULT_CUBISM_CORE_URL } from '../cubism'
import { attachModelInjection, type InjectModelLike, type ModelInjection } from '../inject'
import { clampHoldMs, PERFORMANCE_LIMITS } from '../performance'
import type {
  AvatarAdapter,
  AvatarCapabilities,
  AvatarFrame,
  AvatarViewTransform,
  ClearScope,
  FrameDrivenAdapter,
  ProfileAwareAdapter,
  ProfileSource,
} from '../types'

export interface Live2DAdapterOptions {
  cubismCoreUrl?: string
  profile?: ModelProfile | null
  profileSource?: ProfileSource
  logger?: Pick<Console, 'warn' | 'info'>
}

interface NativeOverride {
  token: number
  until: number
  expression: string | null
  motion: { group: string; index: number; priority: 'idle' | 'normal' | 'force' } | null
}

interface Model3FileReferences {
  Motions?: Record<string, unknown>
  Expressions?: Array<{ Name?: string }>
}

interface CanvasContainer {
  appendChild(child: HTMLCanvasElement): void
  removeChild?(child: HTMLCanvasElement): void
  contains?(child: Node | null): boolean
}

const DEFAULT_RESOLUTION = 2

function canvasOf(app: PixiTypes.Application): HTMLCanvasElement | null {
  const view = app.view as unknown
  return typeof HTMLCanvasElement !== 'undefined' && view instanceof HTMLCanvasElement
    ? view
    : (view as HTMLCanvasElement | null)
}

function extractMotionNames(modelDef: unknown): string[] {
  const references = (modelDef as { FileReferences?: Model3FileReferences } | null)?.FileReferences
  const motions = references?.Motions
  return motions && typeof motions === 'object' ? Object.keys(motions) : []
}

function extractExpressionNames(modelDef: unknown): string[] {
  const references = (modelDef as { FileReferences?: Model3FileReferences } | null)?.FileReferences
  const expressions = references?.Expressions
  if (!Array.isArray(expressions)) return []
  return expressions.map((item) => String(item?.Name ?? '').trim()).filter(Boolean)
}

export class Live2DAdapter implements AvatarAdapter, FrameDrivenAdapter, ProfileAwareAdapter {
  readonly kind = 'live2d' as const

  private readonly cubismCoreUrl: string
  private readonly logger: Pick<Console, 'warn' | 'info'>
  private app: PixiTypes.Application | null = null
  private model: Live2DModel | null = null
  private injection: ModelInjection | null = null
  private container: HTMLElement | null = null
  private resizeObserver: ResizeObserver | null = null
  private params: Record<string, number> = {}
  private facsOverride: { facs: Record<string, number>; until: number } | null = null
  private nativeOverride: NativeOverride | null = null
  private nativeToken = PERFORMANCE_LIMITS.NATIVE_TOKEN_BASE
  private view: AvatarViewTransform = { scale: 1, offsetX: 0, offsetY: 0 }
  private speaking = false
  private speakingSince = 0
  private analyser: AnalyserNode | null = null
  private audioContext: AudioContext | null = null
  private elementSource: MediaElementAudioSourceNode | null = null
  private profile: ModelProfile | null
  private profileSource: ProfileSource
  private modelUrl = ''
  private motions: string[] = []
  private expressions: string[] = []
  private disposed = false

  constructor(options: Live2DAdapterOptions = {}) {
    this.cubismCoreUrl = options.cubismCoreUrl || DEFAULT_CUBISM_CORE_URL
    this.profile = options.profile ?? null
    this.profileSource = options.profileSource ?? (options.profile ? 'generated' : 'none')
    this.logger = options.logger ?? console
  }

  private nowMs(): number {
    return typeof performance !== 'undefined' && typeof performance.now === 'function'
      ? performance.now()
      : Date.now()
  }

  async mount(container: HTMLElement): Promise<void> {
    if (!container) throw new Error('Live2DAdapter.mount 需要容器元素')
    if (this.disposed) throw new Error('Live2DAdapter 已 dispose，不能再次 mount')
    if (typeof window === 'undefined' || typeof document === 'undefined') {
      throw new Error('Live2DAdapter.mount 需要浏览器环境（缺少 window/document）')
    }
    this.container = container
    if (this.app) {
      this.appendCanvas(container)
      this.fit()
      return
    }
    // 动态 import：pixi 只在浏览器挂载时加载，构造与 SSR 才能不碰 DOM；
    // 静态 import 会让 Node 侧（peer 入口冒烟测试）在模块加载期就失败。
    const pixi = await import('pixi.js')
    const app = new pixi.Application({
      resizeTo: container,
      autoDensity: true,
      resolution: Math.min(window.devicePixelRatio || 1, DEFAULT_RESOLUTION),
      antialias: true,
      backgroundAlpha: 0,
    })
    this.app = app
    this.appendCanvas(container)
    if (typeof ResizeObserver === 'function') {
      this.resizeObserver = new ResizeObserver(() => this.fit())
      this.resizeObserver.observe(container)
    }
  }

  unmount(): void {
    this.resizeObserver?.disconnect()
    this.resizeObserver = null
    const canvas = this.app ? canvasOf(this.app) : null
    if (canvas && canvas.parentNode) canvas.parentNode.removeChild(canvas)
    this.container = null
  }

  async loadModel(url: string, options?: { profileUrl?: string }): Promise<void> {
    if (this.disposed) throw new Error('Live2DAdapter 已 dispose')
    if (!this.app) throw new Error('Live2DAdapter 尚未 mount：先 mount(container) 再 loadModel')
    const target = String(url || '').trim()
    if (!target) throw new Error('模型 URL 不能为空')

    try {
      await loadCubismCore(this.cubismCoreUrl)
      const modelDef = await this.readModelDefinition(target, options?.profileUrl)
      this.motions = extractMotionNames(modelDef)
      this.expressions = extractExpressionNames(modelDef)

      // 动态 import：cubism4 在模块顶层访问 window（Node 下直接抛错），
      // 只能在浏览器环境、Cubism Core 就绪之后再加载。
      const cubism4 = await import('pixi-live2d-display/cubism4')
      const pixi = await import('pixi.js')
      this.removeModel()
      const model = await cubism4.Live2DModel.from(target, {
        autoHitTest: false,
        autoFocus: false,
        autoUpdate: true,
        ticker: pixi.Ticker.shared,
      })
      if (this.disposed || !this.app) {
        model.destroy()
        return
      }
      this.model = model
      model.anchor.set(0.5, 0.56)
      this.injection = attachModelInjection(model as unknown as InjectModelLike, () => this.effectiveParams())
      this.app.stage.addChild(model)
      this.modelUrl = target
      this.fit()
    } catch (error) {
      const detail = error instanceof Error ? error.message : String(error)
      throw new Error(`Live2D 模型加载失败：${target} — ${detail}`)
    }
  }

  setEmotion(name: string, intensity: number): boolean {
    // Live2D 的情绪走引擎 VAD；引擎缺席时退化成同名表情
    const expression = String(name || '').trim()
    if (!expression) return false
    if (!this.expressions.includes(expression)) return false
    const hold = Math.round(PERFORMANCE_LIMITS.DEFAULT_TOOL_HOLD_MS * Math.max(0, Math.min(1, intensity)) || 0)
    return this.setExpression(expression, hold)
  }

  setExpression(name: string, holdMs: number): boolean {
    if (!this.model) return false
    const expression = String(name || '').trim()
    if (!expression) return false
    const token = ++this.nativeToken
    this.nativeOverride = { token, until: this.nowMs() + clampHoldMs(holdMs), expression, motion: null }
    this.applyNativeDirective({ token, expression, motion: null, suppressParamIds: [] })
    return true
  }

  playMotion(group: string, index: number, holdMs: number): boolean {
    if (!this.model) return false
    const name = String(group || '').trim()
    if (!name) return false
    const motionIndex = Number.isFinite(index) ? Math.max(0, Math.round(index)) : 0
    const token = ++this.nativeToken
    this.nativeOverride = {
      token,
      until: this.nowMs() + clampHoldMs(holdMs),
      expression: null,
      motion: { group: name, index: motionIndex, priority: 'force' },
    }
    this.applyNativeDirective({
      token,
      expression: null,
      motion: { group: name, index: motionIndex, priority: 'force' },
      suppressParamIds: [],
    })
    return true
  }

  setParameters(facs: Record<string, number>, holdMs: number): boolean {
    const entries = Object.entries(facs ?? {}).filter(([, value]) => Number.isFinite(Number(value)))
    if (!entries.length) return false
    this.facsOverride = { facs: Object.fromEntries(entries.map(([key, value]) => [key, Number(value)])), until: this.nowMs() + clampHoldMs(holdMs) }
    return true
  }

  clear(scope: ClearScope): void {
    if (scope === 'all' || scope === 'facs') this.facsOverride = null
    if (scope === 'all' || scope === 'native') {
      const had = this.nativeOverride !== null
      this.nativeOverride = null
      if (had) this.applyNativeDirective(null)
    }
  }

  getCapabilities(): AvatarCapabilities {
    const facsKeySet = new Set(facsKeys as readonly string[])
    const mapped = this.profile ? Object.keys(this.profile.parameterMap ?? {}) : []
    return {
      model_type: this.model ? 'live2d' : 'unknown',
      model_path: this.modelUrl,
      emotions: Object.keys(emotionVADPresets),
      expressions: [...this.expressions],
      motions: [...this.motions],
      facs_keys: mapped.filter((key) => facsKeySet.has(key)),
      profile_source: this.profileSource,
      at: Date.now() / 1000,
    }
  }

  attachAudio(source: HTMLMediaElement | AudioNode | AnalyserNode | null): void {
    if (source === null || source === undefined) {
      this.detachAudio()
      return
    }
    if (this.isAnalyserNode(source)) {
      this.analyser = source
      return
    }
    const context =
      typeof AudioNode !== 'undefined' && source instanceof AudioNode ? source.context : null
    if (context && typeof context.createAnalyser === 'function') {
      const analyser = context.createAnalyser()
      analyser.fftSize = 2048
      if (typeof (source as AudioNode).connect === 'function') (source as AudioNode).connect(analyser)
      this.analyser = analyser
      return
    }
    if (typeof HTMLMediaElement !== 'undefined' && source instanceof HTMLMediaElement) {
      this.attachMediaElement(source)
    }
  }

  /** 当前给引擎用的 analyser（无则 null：引擎会合成口型） */
  getAnalyser(): AnalyserNode | null {
    return this.analyser
  }

  /** 模型在画布坐标系里的包围盒（拖动夹取用）；没模型返回 null。 */
  getModelBounds(): { x: number; y: number; width: number; height: number } | null {
    const model = this.model
    if (!model) return null
    try {
      const bounds = model.getBounds()
      if (
        bounds &&
        Number.isFinite(bounds.x) &&
        Number.isFinite(bounds.y) &&
        bounds.width > 0 &&
        bounds.height > 0
      ) {
        return {
          x: Number(bounds.x),
          y: Number(bounds.y),
          width: Number(bounds.width),
          height: Number(bounds.height),
        }
      }
    } catch {
      // 退回到按原始尺寸估的包围盒
    }
    const internal = model.internalModel as
      | { originalWidth?: number; originalHeight?: number }
      | undefined
    const width = (internal?.originalWidth || model.width || 0) * (model.scale?.x ?? 1)
    const height = (internal?.originalHeight || model.height || 0) * (model.scale?.y ?? 1)
    if (!width || !height) return null
    return {
      x: Number(model.x) - width / 2,
      y: Number(model.y) - height / 2,
      width,
      height,
    }
  }

  setSpeaking(active: boolean): void {
    const next = Boolean(active)
    if (next && !this.speaking) this.speakingSince = this.nowMs()
    this.speaking = next
  }

  setViewTransform(scale: number, offsetX: number, offsetY: number): void {
    this.view = {
      scale: Number.isFinite(scale) ? scale : 1,
      offsetX: Number.isFinite(offsetX) ? offsetX : 0,
      offsetY: Number.isFinite(offsetY) ? offsetY : 0,
    }
    this.fit()
  }

  /** 指针所在命中区（给交互分级用）；无 HitAreas 时按上下半身粗分 */
  resolveHitArea(x: number, y: number): string {
    const model = this.model
    if (!model) return 'unknown'
    try {
      const hits = model.hitTest(x, y)
      if (Array.isArray(hits) && hits.length) return String(hits[0] ?? 'unknown')
    } catch {
      // 忽略：退回位置粗分
    }
    const height = this.container?.clientHeight || this.app?.renderer.height || 0
    if (!height) return 'unknown'
    return y < height * 0.45 ? 'head' : 'body'
  }

  setProfile(profile: ModelProfile, source?: ProfileSource): void {
    this.profile = profile
    if (source) this.profileSource = source
  }

  applyEngineFrame(frame: AvatarFrame): void {
    this.params = frame.params ?? {}
    // native === undefined：覆盖槽存活，本帧不下发引擎原生动画
    if (frame.native !== undefined) this.applyNativeDirective(frame.native)
  }

  dispose(): void {
    if (this.disposed) return
    this.disposed = true
    this.detachAudio()
    this.nativeOverride = null
    this.facsOverride = null
    this.resizeObserver?.disconnect()
    this.resizeObserver = null
    this.removeModel()
    if (this.app) {
      try {
        this.app.destroy(true, { children: true, texture: true, baseTexture: true })
      } catch {
        // 上下文可能已被浏览器回收
      }
      this.app = null
    }
    this.container = null
    this.modelUrl = ''
  }

  // ── 内部 ──

  private appendCanvas(container: HTMLElement): void {
    const app = this.app
    if (!app) return
    const canvas = canvasOf(app)
    if (!canvas) return
    const host = container as unknown as CanvasContainer
    if (host.contains?.(canvas)) return
    host.appendChild(canvas)
  }

  private async readModelDefinition(url: string, profileUrl?: string): Promise<unknown> {
    void profileUrl
    if (typeof fetch !== 'function') return null
    try {
      const response = await fetch(url)
      if (!response.ok) return null
      return (await response.json()) as unknown
    } catch {
      this.logger.warn('[avatar:live2d] 读取 model3.json 失败，动作/表情列表为空：', url)
      return null
    }
  }

  private removeModel(): void {
    if (!this.model) return
    this.injection?.detach()
    this.injection = null
    try {
      this.app?.stage.removeChild(this.model)
    } catch {
      // 忽略
    }
    try {
      this.model.destroy({ children: true })
    } catch {
      // 忽略
    }
    this.model = null
  }

  private activeFacs(): Record<string, number> | null {
    const override = this.facsOverride
    if (!override) return null
    if (override.until <= this.nowMs()) {
      this.facsOverride = null
      return null
    }
    return override.facs
  }

  /** 注入回调：引擎参数 + FACS 覆盖 + 合成口型 */
  private effectiveParams(): Record<string, number> {
    const base: Record<string, number> = { ...this.params }
    const override = this.activeFacs()
    if (override) this.applyFacs(base, override)
    if (this.speaking && !this.analyser) {
      base.ParamMouthOpenY = this.syntheticMouth()
    }
    return base
  }

  private syntheticMouth(): number {
    // 无 analyser 时的合成口型：两个不同频率的正弦叠加，够像说话又不机械
    const seconds = (this.nowMs() - this.speakingSince) / 1000
    const envelope = 0.45 + 0.35 * Math.sin(seconds * 11.5) + 0.2 * Math.sin(seconds * 23)
    return Math.max(0, Math.min(1, envelope))
  }

  private applyFacs(base: Record<string, number>, facs: Record<string, number>): void {
    const map = (this.profile?.parameterMap ?? {}) as Record<string, ParameterMapRule | undefined>
    for (const [key, value] of Object.entries(facs)) {
      const rule = map[key]
      if (!rule) continue
      const targets = rule.targets ?? (rule.target ? [rule.target] : [])
      const scale = Number.isFinite(rule.scale) ? Number(rule.scale) : 1
      const offset = Number.isFinite(rule.offset) ? Number(rule.offset) : 0
      const amount = Number(value) * scale + offset
      if (!Number.isFinite(amount)) continue
      for (const id of targets) {
        const current = Number(base[id]) || 0
        let next = current
        if (rule.mode === 'add') next = current + amount
        else if (rule.mode === 'subtract') next = current - amount
        else if (rule.mode === 'inverse') next = -amount
        else next = amount
        if (typeof rule.min === 'number') next = Math.max(rule.min, next)
        if (typeof rule.max === 'number') next = Math.min(rule.max, next)
        base[id] = next
      }
    }
  }

  private applyNativeDirective(directive: NativeAnimationDirective | null): void {
    const injection = this.injection
    if (!injection) return
    try {
      injection.applyNativeAnimation(directive)
    } catch (error) {
      this.logger.warn('[avatar:live2d] 原生动画下发失败', error)
    }
  }

  private fit(): void {
    const app = this.app
    const model = this.model
    const container = this.container
    if (!app || !model) return
    const width = container?.clientWidth || app.renderer.width || 1
    const height = container?.clientHeight || app.renderer.height || 1
    const internal = model.internalModel as { originalWidth?: number; originalHeight?: number } | undefined
    const originalWidth = internal?.originalWidth || model.width || 1
    const originalHeight = internal?.originalHeight || model.height || 1
    const scale = Math.min(width / originalWidth, height / originalHeight) * 1.02 * this.view.scale
    model.scale.set(scale)
    model.x = width * 0.5 + this.view.offsetX
    model.y = height * 0.56 + this.view.offsetY
  }

  private isAnalyserNode(source: HTMLMediaElement | AudioNode | AnalyserNode): source is AnalyserNode {
    return typeof AnalyserNode !== 'undefined' && source instanceof AnalyserNode
  }

  private attachMediaElement(element: HTMLMediaElement): void {
    if (typeof window === 'undefined' || typeof window.AudioContext !== 'function') {
      this.logger.warn('[avatar:live2d] 当前环境没有 AudioContext，无法从媒体元素取口型')
      return
    }
    const context = new window.AudioContext()
    try {
      const analyser = context.createAnalyser()
      analyser.fftSize = 2048
      const source = context.createMediaElementSource(element)
      source.connect(analyser)
      analyser.connect(context.destination)
      this.audioContext = context
      this.elementSource = source
      this.analyser = analyser
      void context.resume().catch(() => {})
    } catch (error) {
      this.logger.warn('[avatar:live2d] 创建媒体元素 analyser 失败', error)
      void context.close().catch(() => {})
    }
  }

  private detachAudio(): void {
    try {
      this.elementSource?.disconnect()
    } catch {
      // 忽略
    }
    this.elementSource = null
    this.analyser = null
    if (this.audioContext) {
      void this.audioContext.close().catch(() => {})
      this.audioContext = null
    }
  }
}
