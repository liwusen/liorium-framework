// 表演覆盖仲裁：agent 覆盖 > 交互脉冲 > 引擎，附带交互手势分级。
// 纯计算层（无 DOM / PIXI 依赖）：效果统一落到 AvatarAdapter，可在 vitest 中直接驱动。
import { emotionVADPresets, facsKeys, type MotionBinding, type NativeAnimationDirective, type VADVector } from '@soullink-emotion/engine'
import type {
  AvatarAdapter,
  AvatarCapabilities,
  AvatarCommandResult,
  AvatarInteraction,
  AvatarInteractionKind,
  AvatarKind,
  ClearScope,
  ProfileSource,
} from './types'

/** 阈值与常量（唯一判定点；调参只改这里） */
export const PERFORMANCE_LIMITS = {
  /** tap 的时长上限 */
  TAP_MAX_MS: 300,
  /** 抬起时的累计路径上限（手抖容差） */
  TAP_MAX_MOVE_PX: 6,
  MULTI_TAP_WINDOW_MS: 1500,
  MULTI_TAP_COUNT: 3,
  LONG_PRESS_MS: 800,
  /** stroke（抚摸）必须是"来回"：单向拖动是在搬模型，不是抚摸 */
  STROKE_MIN_PX: 120,
  STROKE_MIN_EXCURSION_PX: 60,
  STROKE_MIN_REVERSALS: 2,
  STROKE_DIR_DEADBAND_PX: 4,
  STROKE_MIN_MS: 250,
  /** 按住超过此值视为 up 丢失（窗口外松手 / 失焦） */
  MAX_PRESS_MS: 30000,
  HOVER_MIN_DWELL_MS: 600,
  HOVER_COOLDOWN_MS: 10000,
  TAP_PULSE_MS: 600,
  DEFAULT_TOOL_HOLD_MS: 3000,
  VAD_APPLY_AMOUNT: 0.65,
  VAD_DRIFT_AMOUNT: 0.4,
  /** 引擎的原生动画 token 是模块级自增小整数（从 1 起），agent 覆盖必须避开这一段 */
  NATIVE_TOKEN_BASE: 1e9,
} as const

const {
  TAP_MAX_MS,
  TAP_MAX_MOVE_PX,
  MULTI_TAP_WINDOW_MS,
  MULTI_TAP_COUNT,
  LONG_PRESS_MS,
  STROKE_MIN_PX,
  STROKE_MIN_EXCURSION_PX,
  STROKE_MIN_REVERSALS,
  STROKE_DIR_DEADBAND_PX,
  STROKE_MIN_MS,
  MAX_PRESS_MS,
  HOVER_MIN_DWELL_MS,
  HOVER_COOLDOWN_MS,
  TAP_PULSE_MS,
  DEFAULT_TOOL_HOLD_MS,
  VAD_APPLY_AMOUNT,
  VAD_DRIFT_AMOUNT,
  NATIVE_TOKEN_BASE,
} = PERFORMANCE_LIMITS

const CLEAR_SCOPES: ClearScope[] = ['all', 'facs', 'native']

/** 交互脉冲：本地即时反应，不经过 agent */
const INTERACTION_PULSES: Partial<Record<AvatarInteractionKind, Record<string, number>>> = {
  tap: { browInnerUp: 0.25, headY: -0.08 },
  multi_tap: { browInnerUp: 0.45, eyeOpen: 0.2, headY: -0.15 },
  long_press: { browDown: 0.3, eyeSquint: 0.3 },
}

const SUMMARIES: Partial<Record<AvatarInteractionKind, string>> = {
  tap: '用户戳了你一下',
  stroke: '用户来回抚摸了你的模型',
  long_press: '用户长按了你',
  hover: '用户盯着你看了好一会',
}

export type PointerAction = 'down' | 'move' | 'up' | 'upoutside' | 'hover' | 'hoverend'

export interface PointerMetrics {
  /** 事件时刻（毫秒）；缺省用性能层时钟 */
  t?: number
  dx?: number
  dy?: number
  /** 按键状态：move 上为 0 说明 up 已丢失 */
  buttons?: number
  /** 命中区名；可为惰性函数，避免每次 move 都做 hitTest */
  hitArea?: string | (() => string)
  position?: { x: number; y: number }
}

export interface NativeRequest {
  /** tool = agent 工具 / token（agent 槽）；interaction = 交互脉冲；token 走 agent 槽 */
  source?: 'tool' | 'token' | 'interaction'
  expression?: string | null
  motion?: { group: string; index?: number; priority?: 'idle' | 'normal' | 'force' } | null
  holdMs?: number
}

export interface InteractionResult {
  tier: AvatarInteraction['tier']
  payload: AvatarInteraction
}

/** 表演层能拿到的引擎子集（soullink runtime） */
export interface PerformanceEngine {
  applyVADTarget(target: Partial<VADVector>, amount?: number): void
}

export interface PerformanceLayerOptions {
  adapter: AvatarAdapter
  /** soullink 引擎；为空时 AVATAR_EMOTION 直接落到 adapter.setEmotion */
  getEngine?: () => PerformanceEngine | null
  getModelType?: () => AvatarKind | string
  getAvailableMotions?: () => string[]
  getAvailableExpressions?: () => string[]
  getModelPath?: () => string
  getProfileSource?: () => ProfileSource | string
  getFacsKeys?: () => string[]
  onInteraction?: (interaction: AvatarInteraction) => void
  /** 图片模型的 tap 反应（无参数层时只能换图） */
  onTapFallback?: () => boolean
  now?: () => number
}

export interface NativeSlot {
  expression: string | null
  motion: { group: string; index: number; priority: 'idle' | 'normal' | 'force' } | null
  token: number
  expiresAt: number
}

export interface PerformanceState {
  nativeToken: number
  appliedNativeToken: number
  agentFacs: { facs: Record<string, number>; expiresAt: number } | null
  interactionFacs: { facs: Record<string, number>; expiresAt: number } | null
  agentNative: NativeSlot | null
  interactionNative: NativeSlot | null
  pointerActive: boolean
  hoverActive: boolean
}

export interface PerformanceLayer {
  applyCommand(command: string, payload?: Record<string, unknown>): AvatarCommandResult
  requestNative(request: NativeRequest): boolean
  /** 覆盖存活时返回 null（屏蔽引擎原生动画），否则原样返回引擎指令 */
  resolveNativeAnimation(engineDirective: NativeAnimationDirective | null): NativeAnimationDirective | null
  isNativeOverridden(): boolean
  onPointer(action: PointerAction, metrics?: PointerMetrics): InteractionResult | null
  tick(nowSeconds?: number): InteractionResult | null
  getCapabilities(): AvatarCapabilities
  clearAll(scope?: ClearScope): void
  getState(): PerformanceState
}

/** hold 夹取到 0..MAX_PRESS_MS（30s），非法值用回退值 */
export function clampHoldMs(value: unknown, fallback: number = DEFAULT_TOOL_HOLD_MS): number {
  const number = Number(value)
  if (!Number.isFinite(number) || number < 0) return fallback
  return Math.min(MAX_PRESS_MS, Math.max(0, Math.round(number)))
}

function clamp01(value: unknown): number {
  const number = Number(value)
  if (!Number.isFinite(number)) return 0
  return Math.max(0, Math.min(1, number))
}

function defaultClock(): number {
  return typeof performance !== 'undefined' && typeof performance.now === 'function' ? performance.now() : Date.now()
}

export function createPerformanceLayer(options: PerformanceLayerOptions): PerformanceLayer {
  const adapter = options.adapter
  const clock = options.now ?? defaultClock

  // ── 覆盖状态 ──
  let agentFacs: { facs: Record<string, number>; expiresAt: number } | null = null
  let interactionFacs: { facs: Record<string, number>; expiresAt: number } | null = null
  let agentNative: NativeSlot | null = null
  let interactionNative: NativeSlot | null = null
  let nextNativeToken = NATIVE_TOKEN_BASE
  let appliedNativeToken = 0

  const pointer = {
    active: false,
    startAt: 0,
    /** 累计路径（逐事件 hypot 之和） */
    path: 0,
    /** 相对按下点的净位移 */
    netDx: 0,
    netDy: 0,
    /** 相对按下点的最大距离：区分"来回抚摸"与"原地抖动" */
    excursion: 0,
    /** 沿主运动轴的方向反转次数（带死区） */
    reversals: 0,
    dirSign: 0,
    done: false,
    /** 跨 down/up 周期保留，用于 multi_tap 窗口判定 */
    tapTimes: [] as number[],
  }

  // hover 驻留：pointerover 只记起点，由 tick() 按驻留时长结算（鼠标掠过包围盒不算交互）
  const hover = { active: false, startedAt: 0, area: 'unknown', position: null as { x: number; y: number } | null }
  let lastHoverReportAt = -Infinity

  let lastFacsSignature: string | null = null

  function modelType(): string {
    try {
      const value = options.getModelType ? options.getModelType() : adapter.kind
      return String(value || '').trim().toLowerCase()
    } catch {
      return ''
    }
  }

  function availableMotions(): string[] {
    try {
      const value = options.getAvailableMotions ? options.getAvailableMotions() : adapter.getCapabilities().motions
      return Array.isArray(value) ? value.filter((name) => String(name || '').trim()) : []
    } catch {
      return []
    }
  }

  function availableExpressions(): string[] {
    try {
      const value = options.getAvailableExpressions
        ? options.getAvailableExpressions()
        : adapter.getCapabilities().expressions
      return Array.isArray(value) ? value.filter((name) => String(name || '').trim()) : []
    } catch {
      return []
    }
  }

  function profileSource(): string {
    try {
      const value = options.getProfileSource ? options.getProfileSource() : adapter.getCapabilities().profile_source
      return String(value || 'none')
    } catch {
      return 'none'
    }
  }

  function facsKeyList(): string[] {
    try {
      return options.getFacsKeys ? options.getFacsKeys() : adapter.getCapabilities().facs_keys
    } catch {
      return []
    }
  }

  // ── FACS 覆盖：agent > 交互脉冲 ──

  function activeFacs(): { facs: Record<string, number>; expiresAt: number } | null {
    return agentFacs ?? interactionFacs
  }

  /** 幂等下发：内容没变就不重复调用适配器 */
  function syncFacs(): void {
    const entry = activeFacs()
    const signature = entry ? JSON.stringify(entry.facs) : null
    if (signature === lastFacsSignature) return
    lastFacsSignature = signature
    if (!entry) {
      adapter.clear('facs')
      return
    }
    adapter.setParameters({ ...entry.facs }, clampHoldMs(entry.expiresAt - clock(), 0))
  }

  // ── 原生覆盖：单一入口 + 单一落地 ──

  function activeNative(): NativeSlot | null {
    return agentNative ?? interactionNative
  }

  function dispatchNative(entry: NativeSlot | null): boolean {
    if (!entry) {
      if (appliedNativeToken === 0) return true
      appliedNativeToken = 0
      adapter.clear('native')
      return true
    }
    // 同一覆盖存活期间 token 稳定：重复下发会不停重启动作
    if (entry.token === appliedNativeToken) return true
    appliedNativeToken = entry.token
    const hold = clampHoldMs(entry.expiresAt - clock(), 0)
    if (entry.motion) {
      if (modelType() === 'images') return adapter.setExpression(entry.motion.group, hold)
      return adapter.playMotion(entry.motion.group, entry.motion.index, hold)
    }
    if (entry.expression) return adapter.setExpression(entry.expression, hold)
    return false
  }

  function requestNative(request: NativeRequest): boolean {
    const motion = request.motion && request.motion.group
      ? {
          group: String(request.motion.group),
          index: Number(request.motion.index) || 0,
          priority: request.motion.priority ?? ('force' as const),
        }
      : null
    const expression = request.expression ? String(request.expression) : null
    if (!expression && !motion) return false

    const entry: NativeSlot = {
      expression,
      motion,
      token: ++nextNativeToken,
      expiresAt: clock() + clampHoldMs(request.holdMs, 0),
    }

    if (request.source === 'interaction') {
      // agent 覆盖存活期间交互不改原生动画
      if (agentNative) return false
      interactionNative = entry
    } else {
      agentNative = entry
    }
    return dispatchNative(entry)
  }

  function resolveNativeAnimation(engineDirective: NativeAnimationDirective | null): NativeAnimationDirective | null {
    if (activeNative()) return null
    return engineDirective
  }

  function isNativeOverridden(): boolean {
    return activeNative() !== null
  }

  // ── TTL 释放（由宿主 rAF 循环驱动，不新增定时器） ──

  function releaseExpired(nowMs: number): void {
    const facsBefore = activeFacs()
    const nativeBefore = activeNative()
    if (agentFacs && agentFacs.expiresAt <= nowMs) agentFacs = null
    if (interactionFacs && interactionFacs.expiresAt <= nowMs) interactionFacs = null
    if (agentNative && agentNative.expiresAt <= nowMs) agentNative = null
    if (interactionNative && interactionNative.expiresAt <= nowMs) interactionNative = null
    if (activeFacs() !== facsBefore) syncFacs()
    const nativeAfter = activeNative()
    if (nativeAfter !== nativeBefore) dispatchNative(nativeAfter)
  }

  /** hover 驻留结算：停留够久才算"在看"，冷却窗内只报一次 */
  function settleHover(nowMs: number): InteractionResult | null {
    if (!hover.active || pointer.active) return null
    if (nowMs - hover.startedAt < HOVER_MIN_DWELL_MS) return null
    if (nowMs - lastHoverReportAt < HOVER_COOLDOWN_MS) {
      hover.active = false
      return null
    }
    hover.active = false
    lastHoverReportAt = nowMs
    const result = emit(
      'hover',
      nowMs,
      { path: 0, duration: 0 },
      { hitArea: hover.area, position: hover.position ?? undefined },
    )
    if (result) options.onInteraction?.(result.payload)
    return result
  }

  function tick(nowSeconds?: number): InteractionResult | null {
    const raw = Number(nowSeconds)
    const nowMs = Number.isFinite(raw) ? raw * 1000 : clock()
    releaseExpired(nowMs)
    return settleHover(nowMs)
  }

  function clearAll(scope: ClearScope = 'all'): void {
    const target = String(scope || 'all').toLowerCase() as ClearScope
    if (target === 'all' || target === 'facs') {
      agentFacs = null
      interactionFacs = null
    }
    if (target === 'all' || target === 'native') {
      agentNative = null
      interactionNative = null
    }
    resetPointer()
    // 多击历史属于"上一份模型/上一段会话"，切换模型后不得继续累计
    pointer.tapTimes = []
    hover.active = false
    syncFacs()
    if (target === 'all' || target === 'native') dispatchNative(null)
  }

  // ── 情绪：VAD 漂移（不节流、不打断 idle/眨眼） ──

  function vadTargetFor(emotion: string, intensity: number): VADVector | null {
    const preset = emotionVADPresets[emotion]
    if (!preset) return null
    return {
      valence: Number(preset.valence) || 0,
      arousal: (Number(preset.arousal) || 0) * clamp01(intensity),
      dominance: Number(preset.dominance) || 0,
    }
  }

  function applyVadTarget(target: VADVector, amount: number): boolean {
    const engine = options.getEngine ? options.getEngine() : null
    if (!engine || typeof engine.applyVADTarget !== 'function') return false
    try {
      engine.applyVADTarget(target, amount)
      return true
    } catch {
      return false
    }
  }

  // ── 命令分发（AVATAR_*） ──

  function applyEmotionCommand(body: Record<string, unknown>): AvatarCommandResult {
    const emotion = String(body.emotion ?? '').trim()
    if (!emotion) return { ok: false, detail: 'emotion 不能为空' }
    const intensity = clamp01(body.intensity === undefined ? 0.6 : body.intensity)
    const target = vadTargetFor(emotion, intensity)
    if (!target) return { ok: false, detail: `未知情绪: ${emotion}` }
    if (!applyVadTarget(target, VAD_APPLY_AMOUNT)) {
      if (adapter.setEmotion(emotion, intensity)) {
        return { ok: true, emotion, intensity, target, detail: '表演层未激活，已直接下发 adapter.setEmotion' }
      }
      return { ok: false, detail: '表演层未激活' }
    }
    return { ok: true, emotion, intensity, target }
  }

  function applyExpressionCommand(body: Record<string, unknown>): AvatarCommandResult {
    const name = String(body.name ?? '').trim()
    if (!name) return { ok: false, detail: 'name 不能为空' }
    const holdMs = clampHoldMs(body.hold_ms ?? body.holdMs)
    if (!requestNative({ expression: name, motion: null, source: 'tool', holdMs })) {
      return { ok: false, detail: '表演层未就绪或模型拒绝了该表情' }
    }
    return { ok: true, name, hold_ms: holdMs }
  }

  function applyMotionCommand(body: Record<string, unknown>): AvatarCommandResult {
    const name = String(body.name ?? '').trim()
    if (!name) return { ok: false, detail: 'name 不能为空' }
    const holdMs = clampHoldMs(body.hold_ms ?? body.holdMs)
    const accepted = requestNative({
      expression: null,
      motion: { group: name, index: 0, priority: 'force' },
      source: 'tool',
      holdMs,
    })
    if (!accepted) return { ok: false, detail: '表演层未就绪或模型拒绝了该动作' }
    return { ok: true, name, hold_ms: holdMs }
  }

  function applyFacsCommand(body: Record<string, unknown>): AvatarCommandResult {
    const raw = body.facs && typeof body.facs === 'object' ? (body.facs as Record<string, unknown>) : null
    if (!raw) return { ok: false, detail: 'facs 必须是对象' }
    const facs: Record<string, number> = {}
    for (const [key, value] of Object.entries(raw)) {
      const number = Number(value)
      if (!Number.isFinite(number)) return { ok: false, detail: `参数值非法: ${key}` }
      facs[key] = Math.max(-1, Math.min(1, number))
    }
    if (!Object.keys(facs).length) return { ok: false, detail: 'facs 不能为空' }
    const holdMs = clampHoldMs(body.hold_ms ?? body.holdMs)
    agentFacs = { facs, expiresAt: clock() + holdMs }
    syncFacs()
    return { ok: true, facs, hold_ms: holdMs }
  }

  function applyClearCommand(body: Record<string, unknown>): AvatarCommandResult {
    const scope = String(body.scope ?? 'all').trim().toLowerCase() as ClearScope
    if (!CLEAR_SCOPES.includes(scope)) return { ok: false, detail: `未知 scope: ${scope}` }
    clearAll(scope)
    return { ok: true, scope }
  }

  function applyCommand(command: string, payload?: Record<string, unknown>): AvatarCommandResult {
    const name = String(command || '').trim().toUpperCase()
    const body = payload && typeof payload === 'object' ? payload : {}
    if (name === 'AVATAR_EMOTION') return applyEmotionCommand(body)
    if (name === 'AVATAR_EXPRESSION') return applyExpressionCommand(body)
    if (name === 'AVATAR_MOTION') return applyMotionCommand(body)
    if (name === 'AVATAR_FACS') return applyFacsCommand(body)
    if (name === 'AVATAR_CLEAR') return applyClearCommand(body)
    return { ok: false, detail: `未知命令: ${name}` }
  }

  // ── 交互分级 + 本地即时反应 ──

  function resetPointer(): void {
    pointer.active = false
    pointer.startAt = 0
    pointer.path = 0
    pointer.netDx = 0
    pointer.netDy = 0
    pointer.excursion = 0
    pointer.reversals = 0
    pointer.dirSign = 0
    pointer.done = false
  }

  /** 累加一段位移：路径、净位移、最大偏离、主运动轴方向反转 */
  function accumulate(dx: number, dy: number): void {
    pointer.path += Math.hypot(dx, dy)
    pointer.netDx += dx
    pointer.netDy += dy
    const excursion = Math.hypot(pointer.netDx, pointer.netDy)
    if (excursion > pointer.excursion) pointer.excursion = excursion
    // 主运动轴取本次位移较大的轴；死区避免手抖被反复记成反转
    const axis = Math.abs(dx) >= Math.abs(dy) ? dx : dy
    if (axis >= STROKE_DIR_DEADBAND_PX) {
      if (pointer.dirSign < 0) pointer.reversals += 1
      pointer.dirSign = 1
    } else if (axis <= -STROKE_DIR_DEADBAND_PX) {
      if (pointer.dirSign > 0) pointer.reversals += 1
      pointer.dirSign = -1
    }
  }

  /** 抚摸 = 走得够远 + 真的离开过按下点 + 来回至少两次 */
  function isStroke(duration: number): boolean {
    return (
      duration >= STROKE_MIN_MS &&
      pointer.path >= STROKE_MIN_PX &&
      pointer.excursion >= STROKE_MIN_EXCURSION_PX &&
      pointer.reversals >= STROKE_MIN_REVERSALS
    )
  }

  /** 抬起时的离散判定：tap（几乎没动且很快松手）/ long_press（按住不动） */
  function classifyRelease(duration: number): 'tap' | 'long_press' | null {
    if (pointer.path <= TAP_MAX_MOVE_PX && duration <= TAP_MAX_MS) return 'tap'
    if (pointer.excursion <= TAP_MAX_MOVE_PX && duration >= LONG_PRESS_MS) return 'long_press'
    return null
  }

  /** tap 反应三级回退：① Tap@{area} 精确配对 ② 任意含 tap 的组 ③ FACS 脉冲 */
  function pickTapMotion(area: string): string | null {
    const groups = availableMotions()
    if (!groups.length) return null
    const hit = String(area || '').trim().toLowerCase()
    if (hit && hit !== 'unknown') {
      const exact = groups.find((group) => String(group).toLowerCase() === `tap@${hit}`)
      if (exact) return exact
    }
    return groups.find((group) => String(group).toLowerCase().includes('tap')) ?? null
  }

  function pulseFor(kind: AvatarInteractionKind, dx: number): Record<string, number> | null {
    if (kind === 'stroke') {
      // 方向随拖动：往哪边拖就往哪边偏头、往哪边看
      return { headZ: 0.12, gazeX: dx >= 0 ? 0.3 : -0.3 }
    }
    return INTERACTION_PULSES[kind] ?? null
  }

  function applyReaction(kind: AvatarInteractionKind, ctx: { dx: number; dy: number; area: string }): void {
    if (kind === 'hover') return
    if (modelType() === 'images') {
      // 图片模型没有参数层，只能换图
      options.onTapFallback?.()
      return
    }
    if (kind === 'tap') {
      const group = pickTapMotion(ctx.area)
      if (group) {
        requestNative({ motion: { group, index: 0, priority: 'force' }, source: 'interaction', holdMs: TAP_PULSE_MS })
        return
      }
    }
    const pulse = pulseFor(kind, ctx.dx)
    if (!pulse) return
    interactionFacs = { facs: pulse, expiresAt: clock() + TAP_PULSE_MS }
    syncFacs()
  }

  function normalizePosition(value: { x?: number; y?: number } | null | undefined): { x: number; y: number } {
    const round = (number: unknown): number => {
      const n = Number(number)
      return Number.isFinite(n) ? Math.round(n * 1000) / 1000 : 0
    }
    return { x: round(value?.x), y: round(value?.y) }
  }

  function summarize(kind: AvatarInteractionKind, count: number): string {
    if (kind === 'multi_tap') return `用户连续戳了你 ${count} 下`
    return SUMMARIES[kind] ?? `用户与模型交互（${kind}）`
  }

  /** metrics.hitArea 支持字符串或惰性函数 */
  function resolveHitArea(metrics: PointerMetrics): string {
    const raw = metrics.hitArea
    let value: unknown = raw
    if (typeof raw === 'function') {
      try {
        value = raw()
      } catch {
        value = ''
      }
    }
    return String(value || '').trim() || 'unknown'
  }

  interface Gesture {
    path?: number
    duration?: number
    dx?: number
    dy?: number
    excursion?: number
    reversals?: number
  }

  function emit(kind: AvatarInteractionKind, t: number, gesture: Gesture, metrics: PointerMetrics): InteractionResult {
    let finalKind = kind
    let count = 1
    if (kind === 'tap') {
      pointer.tapTimes = pointer.tapTimes.filter((ts) => t - ts <= MULTI_TAP_WINDOW_MS)
      pointer.tapTimes.push(t)
      count = pointer.tapTimes.length
      if (count >= MULTI_TAP_COUNT) {
        finalKind = 'multi_tap'
        pointer.tapTimes = []
      }
    }
    const ctx = { dx: Number(gesture.dx) || 0, dy: Number(gesture.dy) || 0, area: resolveHitArea(metrics) }
    if (kind !== 'hover') pointer.done = true
    applyReaction(finalKind, ctx)

    const tier = finalKind === 'tap' || finalKind === 'hover' ? 'light' : 'heavy'
    const payload: AvatarInteraction = {
      tier,
      kind: finalKind,
      count,
      duration_ms: Math.max(0, Math.round(Number(gesture.duration) || 0)),
      distance_px: Math.max(0, Math.round(Number(gesture.path) || 0)),
      // 手势形状：搬模型（excursion 大、reversals 0）与抚摸（来回）靠这两项区分
      excursion_px: Math.max(0, Math.round(Number(gesture.excursion) || 0)),
      reversals: Math.max(0, Math.round(Number(gesture.reversals) || 0)),
      area: ctx.area,
      position: normalizePosition(metrics.position),
      model_type: modelType() || 'unknown',
      at: t / 1000,
      summary: summarize(finalKind, count),
    }
    return { tier, payload }
  }

  /**
   * kind ∈ {down, move, up, upoutside, hover, hoverend}
   * 返回交互结果（交互已完成）或 null；本地反应已在内部执行。
   * tap / long_press 只在抬起时判定；move 阶段只可能产出 stroke。
   */
  function onPointer(action: PointerAction, metrics: PointerMetrics = {}): InteractionResult | null {
    const rawT = Number(metrics.t)
    const t = Number.isFinite(rawT) ? rawT : clock()
    const name = String(action || '').toLowerCase()

    if (name === 'hover') {
      // 只记驻留起点，由 tick() 结算
      hover.active = true
      hover.startedAt = clock()
      hover.area = resolveHitArea(metrics)
      hover.position = metrics.position ?? null
      return null
    }
    if (name === 'hoverend') {
      hover.active = false
      return null
    }
    if (name === 'down') {
      resetPointer()
      hover.active = false
      pointer.active = true
      pointer.startAt = t
      return null
    }
    if (!pointer.active) return null

    const dx = Number(metrics.dx) || 0
    const dy = Number(metrics.dy) || 0
    const duration = t - pointer.startAt

    // up 丢失自愈：move 时按钮已松开（窗口外松手 / 失焦）说明没收到 pointerup，
    // 这次按压状态是脏的，直接丢弃，绝不用陈旧的 startAt 判定长按/抚摸。
    // 只在 move 上判定：pointerup 自身的 buttons 恒为 0，不能当"丢失"信号。
    if (name === 'move' && metrics.buttons === 0) {
      resetPointer()
      return null
    }
    if (duration > MAX_PRESS_MS) {
      resetPointer()
      return null
    }

    if (name === 'move') {
      if (pointer.done) return null
      accumulate(dx, dy)
      // 抚摸在移动过程中即时判定（本地反应要跟手）；tap / long_press 一律等抬起
      if (!isStroke(duration)) return null
      const result = emit(
        'stroke',
        t,
        {
          path: pointer.path,
          duration,
          dx: pointer.netDx,
          dy: pointer.netDy,
          excursion: pointer.excursion,
          reversals: pointer.reversals,
        },
        metrics,
      )
      options.onInteraction?.(result.payload)
      return result
    }

    if (name === 'up' || name === 'upoutside') {
      const alreadyDone = pointer.done
      // 抬起事件自带的最后一段位移也要计入，否则快速拖动会少算
      if (!alreadyDone) accumulate(dx, dy)
      const verdict = alreadyDone ? null : isStroke(duration) ? 'stroke' : classifyRelease(duration)
      const gesture: Gesture = {
        path: pointer.path,
        duration,
        dx: pointer.netDx,
        dy: pointer.netDy,
        excursion: pointer.excursion,
        reversals: pointer.reversals,
      }
      resetPointer()
      if (!verdict) return null
      const result = emit(verdict, t, gesture, metrics)
      options.onInteraction?.(result.payload)
      return result
    }

    return null
  }

  // ── 能力上报快照 ──

  function getCapabilities(): AvatarCapabilities {
    const type = modelType() || 'unknown'
    const isImages = type === 'images'
    const source = profileSource()
    const facsKeySet = new Set(facsKeys as readonly string[])
    const facs = facsKeyList().filter((key) => facsKeySet.has(key))
    return {
      model_type: type,
      model_path: options.getModelPath ? String(options.getModelPath() || '') : '',
      emotions: isImages ? availableMotions() : Object.keys(emotionVADPresets),
      expressions: isImages ? [] : availableExpressions(),
      motions: isImages ? [] : availableMotions(),
      facs_keys: isImages || source === 'none' ? [] : facs,
      profile_source: source,
      at: Date.now() / 1000,
    }
  }

  function getState(): PerformanceState {
    return {
      nativeToken: nextNativeToken,
      appliedNativeToken,
      agentFacs: agentFacs ? { facs: { ...agentFacs.facs }, expiresAt: agentFacs.expiresAt } : null,
      interactionFacs: interactionFacs
        ? { facs: { ...interactionFacs.facs }, expiresAt: interactionFacs.expiresAt }
        : null,
      agentNative: agentNative ? { ...agentNative } : null,
      interactionNative: interactionNative ? { ...interactionNative } : null,
      pointerActive: pointer.active,
      hoverActive: hover.active,
    }
  }

  return {
    applyCommand,
    requestNative,
    resolveNativeAnimation,
    isNativeOverridden,
    onPointer,
    tick,
    getCapabilities,
    clearAll,
    getState,
  }
}

/** 供 token 触发复用：动作绑定构造 */
export function motionBinding(group: string, index = 0, priority: 'idle' | 'normal' | 'force' = 'force'): MotionBinding {
  return { group, index, priority }
}
