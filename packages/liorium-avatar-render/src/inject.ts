// beforeModelUpdate 参数注入 + 原生动画分发（移植 faust libs/soullink/inject.js）
// 参照 @soullink-emotion/live2d-pixi 的 Live2DRenderer.applyParametersNow / applyNativeAnimation 模式
import type { NativeAnimationDirective } from '@soullink-emotion/engine'

type NativePriority = 'idle' | 'normal' | 'force'

const PRIORITY: Record<NativePriority, number> = { idle: 1, normal: 2, force: 3 }

/** pixi-live2d-display 模型的可注入子集（只声明用到的成员，避免依赖其内部类型路径） */
export interface InjectModelLike {
  internalModel?: {
    coreModel?: {
      setParameterValueById?: (id: string, value: number, weight?: number) => void
      getParameterIndex?: (id: string) => number
    }
    on?: (event: string, handler: () => void) => void
    off?: (event: string, handler: () => void) => void
    eyeBlink?: unknown
  }
  expression?: (name?: string | number) => unknown
  motion?: (group: string, index?: number, priority?: number) => unknown
}

export interface ModelInjection {
  detach(): void
  applyNativeAnimation(directive: NativeAnimationDirective | null): void
}

function swallow(result: unknown): void {
  if (result && typeof (result as Promise<unknown>).catch === 'function') {
    void (result as Promise<unknown>).catch(() => {})
  }
}

/**
 * 在模型 internalModel 上挂 beforeModelUpdate 注入。
 * 返回 null 表示模型未就绪（缺 internalModel / 不是 EventEmitter），调用方应直连模型。
 */
export function attachModelInjection(
  model: InjectModelLike | null | undefined,
  getParams: () => Record<string, number> | null | undefined,
  log = false,
): ModelInjection | null {
  if (!model || !model.internalModel) {
    if (log) console.warn('[avatar:inject] 挂载失败: model 或 internalModel 缺失')
    return null
  }
  const internal = model.internalModel
  if (typeof internal.on !== 'function') {
    if (log) console.warn('[avatar:inject] 挂载失败: internalModel.on 不是函数')
    return null
  }

  let suppressedParamIds = new Set<string>()
  let lastNativeAnimToken = -1
  let injectFrameCount = 0
  let detached = false

  const beforeModelUpdate = (): void => {
    injectFrameCount += 1
    const coreModel = internal.coreModel
    if (!coreModel || typeof coreModel.setParameterValueById !== 'function') {
      if (log && injectFrameCount % 60 === 1) console.warn('[avatar:inject] coreModel 不可用，无法注入')
      return
    }
    const params = getParams() || {}
    let written = 0
    for (const [id, value] of Object.entries(params)) {
      if (suppressedParamIds.has(id)) continue
      if (typeof coreModel.getParameterIndex === 'function' && coreModel.getParameterIndex(id) < 0) continue
      try {
        coreModel.setParameterValueById(id, value, 1)
        written += 1
      } catch {
        // 参数不存在等：忽略
      }
    }
    if (log && injectFrameCount % 240 === 0) {
      console.info('[avatar:inject] 帧#' + injectFrameCount, { written, total: Object.keys(params).length })
    }
  }

  const applyExpression = (name?: string): void => {
    if (typeof model.expression !== 'function') return
    try {
      swallow(name === undefined ? model.expression() : model.expression(name))
    } catch {
      // 表达式不存在：忽略
    }
  }

  const applyMotion = (group: string, index: number, priority: NativePriority): void => {
    if (typeof model.motion !== 'function') return
    try {
      swallow(model.motion(group, index, PRIORITY[priority] ?? 2))
    } catch {
      // 动作组不存在：忽略
    }
  }

  const applyNativeAnimation = (directive: NativeAnimationDirective | null): void => {
    if (detached) return
    suppressedParamIds = new Set(directive?.suppressParamIds ?? [])
    if (!directive) {
      if (lastNativeAnimToken !== 0) {
        applyExpression(undefined)
        lastNativeAnimToken = 0
      }
      return
    }
    if (directive.token === lastNativeAnimToken) return
    if (directive.expression !== null) applyExpression(directive.expression)
    if (directive.motion !== null) {
      applyMotion(directive.motion.group, directive.motion.index ?? 0, directive.motion.priority ?? 'normal')
    }
    lastNativeAnimToken = directive.token
  }

  internal.on('beforeModelUpdate', beforeModelUpdate)
  // 禁用内部眨眼 → 由 engine 的 IdleEngine 接管随机眨眼
  if (internal.eyeBlink !== undefined) internal.eyeBlink = undefined
  if (log) console.info('[avatar:inject] 挂载成功，内部眨眼已交由引擎接管')

  return {
    detach() {
      detached = true
      try {
        internal.off?.('beforeModelUpdate', beforeModelUpdate)
      } catch {
        // 忽略
      }
    },
    applyNativeAnimation,
  }
}
