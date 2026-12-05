// soullink 表演层封装：持有 SoullinkRuntime，驱动 update 并缓存快照/参数。
// 纯计算层：无 DOM 依赖，可在 node 冒烟测试中运行。
import { SoullinkRuntime } from '@soullink-emotion/engine'
import type {
  AudioLevelAnalyzer,
  EmotionIntent,
  ModelProfile,
  MotionStyleOptions,
  RuntimeSnapshot,
} from '@soullink-emotion/engine'
import type {
  CharacterPersonality,
  VoiceWaitingMotionOptions,
  VoiceWaitingMotionStartInfo,
} from '@soullink-emotion/engine/internal'

export interface SoullinkLayerOptions {
  profile: ModelProfile
  personality?: Partial<CharacterPersonality>
  motionStyle?: MotionStyleOptions
  audioLevelAnalyzer?: AudioLevelAnalyzer | null
  seed?: number
}

export interface SoullinkLayer {
  runtime: SoullinkRuntime
  update(nowSeconds: number, deltaSeconds: number): RuntimeSnapshot
  getSnapshot(): RuntimeSnapshot
  getParams(): Record<string, number>
  triggerIntent(intent: EmotionIntent, nowSeconds: number): void
  setAudioLevelAnalyzer(analyzer: AudioLevelAnalyzer | null): void
  setVoicePlaybackActive(active: boolean): void
  startVoiceWaitingMotion(
    nowSeconds: number,
    seedValue?: number,
    options?: VoiceWaitingMotionOptions,
  ): VoiceWaitingMotionStartInfo
  clearVoiceWaitingMotion(): void
  setProfile(profile: ModelProfile): void
  setLipSyncEnabled(enabled: boolean): void
  setIdleEnabled(enabled: boolean): void
  destroy(): void
}

export function createSoullinkLayer(options: SoullinkLayerOptions): SoullinkLayer {
  const runtime = new SoullinkRuntime({
    profile: options.profile,
    ...(options.personality ? { personality: options.personality } : {}),
    motionStyle: { seed: options.seed || 20240601, ...(options.motionStyle || {}) },
    audioLevelAnalyzer: options.audioLevelAnalyzer || null,
  })
  let lastSnapshot: RuntimeSnapshot | null = null
  let lastParams: Record<string, number> = {}

  return {
    runtime,

    update(nowSeconds, deltaSeconds) {
      lastSnapshot = runtime.update(nowSeconds, deltaSeconds)
      lastParams = lastSnapshot.live2dParams || {}
      return lastSnapshot
    },

    getSnapshot() {
      return lastSnapshot ?? runtime.getSnapshot()
    },

    getParams() {
      return lastParams
    },

    triggerIntent(intent, nowSeconds) {
      runtime.triggerIntent(intent, nowSeconds)
    },

    setAudioLevelAnalyzer(analyzer) {
      runtime.setAudioLevelAnalyzer(analyzer)
    },

    setVoicePlaybackActive(active) {
      runtime.setVoicePlaybackActive(active)
    },

    startVoiceWaitingMotion(nowSeconds, seedValue, motionOptions) {
      return runtime.startVoiceWaitingMotion(nowSeconds, seedValue, motionOptions)
    },

    clearVoiceWaitingMotion() {
      runtime.clearVoiceWaitingMotion()
    },

    setProfile(profile) {
      runtime.setProfile(profile)
    },

    setLipSyncEnabled(enabled) {
      runtime.setLipSyncEnabled(enabled)
    },

    setIdleEnabled(enabled) {
      runtime.setIdleEnabled(enabled)
    },

    destroy() {
      // 纯计算引擎：无定时器/监听器需要释放
    },
  }
}
