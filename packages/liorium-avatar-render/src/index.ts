// liorium-avatar-render 公开入口。
//
// 两种构建形态共用这一份导出面（见 package.json scripts.build）：
// - dist/index.js：自包含 ESM 单文件，pixi / pixi-live2d-display / soullink 全部打进包；
// - dist/peer.js：同名导出，但上述依赖 external，供已有实例的宿主复用（不会重复打包）。
//
// 主构建把动态 import 内联进单文件（rollup inlineDynamicImports）。适配器的动态 import
// 仍保留：cubism4 的模块求值期检查已被构建期补丁改为延迟到 loadCubismCore()，
// 因此浏览器在注入 Cubism Core 之前 import 本包、以及 Node 下做 ESM smoke 测试都不会抛错。
export { AvatarStage } from './vue'
export type { AvatarStageProps } from './vue'

export { createAvatarStage } from './core'
export type {
  AvatarStage as AvatarStageController,
  AvatarStageEventMap,
  AvatarStageOptions,
} from './core'

export type {
  AvatarAdapter,
  AvatarCapabilities,
  AvatarCommand,
  AvatarCommandResult,
  AvatarDragStorage,
  AvatarFrame,
  AvatarInteraction,
  AvatarInteractionKind,
  AvatarInteractionTier,
  AvatarKind,
  AvatarModelBounds,
  AvatarModelDragOptions,
  AvatarStageError,
  AvatarTransport,
  AvatarViewTransform,
  ClearScope,
  FrameDrivenAdapter,
  ModelBoundsAdapter,
  ProfileAwareAdapter,
  ProfileSource,
} from './types'

export { Live2DAdapter } from './adapters/live2d'
export type { Live2DAdapterOptions } from './adapters/live2d'

export { WebSocketTransport, createCustomTransport } from './transport'
export type { CustomTransport, CustomTransportOptions, WebSocketTransportOptions } from './transport'

export { PERFORMANCE_LIMITS, clampHoldMs, createPerformanceLayer } from './performance'
export type {
  InteractionResult,
  NativeRequest,
  NativeSlot,
  PerformanceLayer,
  PerformanceLayerOptions,
  PerformanceState,
  PointerAction,
  PointerMetrics,
} from './performance'

export { MotionTokenStream, parseMotionTokens } from './token'
export type { MotionToken, MotionTokenKind, ParsedMotionText } from './token'

export { DEFAULT_CUBISM_CORE_URL, loadCubismCore } from './cubism'
export { STANDARD_FALLBACK_MAP, deriveFallbackProfile, loadProfile } from './profile'
export type { LoadedProfile, LoadProfileOptions } from './profile'
