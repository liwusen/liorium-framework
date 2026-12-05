// 测试用假适配器：所有 AvatarAdapter 方法都记录调用，getCapabilities 可配置。
import { vi, type Mock } from 'vitest'
import type { ModelProfile } from '@soullink-emotion/engine'
import type {
  AvatarAdapter,
  AvatarCapabilities,
  AvatarFrame,
  AvatarKind,
  AvatarViewTransform,
  ClearScope,
  FrameDrivenAdapter,
  ProfileAwareAdapter,
  ProfileSource,
} from '../../src/types'

export interface FakeAdapterState {
  mounted: boolean
  modelUrl: string
  speaking: boolean
  view: AvatarViewTransform
  disposed: boolean
  profile: ModelProfile | null
  profileSource: ProfileSource | null
  audio: Array<HTMLMediaElement | AudioNode | AnalyserNode | null>
  frames: AvatarFrame[]
  clears: ClearScope[]
}

export interface FakeAdapterConfig {
  kind?: AvatarKind
  motions?: string[]
  expressions?: string[]
  facsKeys?: string[]
  profileSource?: ProfileSource
  /** loadModel 抛出的错误（模拟加载失败） */
  loadError?: Error | null
  /** 各返回 boolean 的方法固定返回 false（模拟模型拒绝） */
  reject?: boolean
}

export type FakeAdapter = AvatarAdapter &
  FrameDrivenAdapter &
  ProfileAwareAdapter & {
    kind: AvatarKind
    state: FakeAdapterState
    mount: Mock<(container: HTMLElement) => Promise<void>>
    unmount: Mock<() => void>
    loadModel: Mock<(url: string, options?: { profileUrl?: string }) => Promise<void>>
    setEmotion: Mock<(name: string, intensity: number) => boolean>
    setExpression: Mock<(name: string, holdMs: number) => boolean>
    playMotion: Mock<(group: string, index: number, holdMs: number) => boolean>
    setParameters: Mock<(facs: Record<string, number>, holdMs: number) => boolean>
    clear: Mock<(scope: ClearScope) => void>
    getCapabilities: Mock<() => AvatarCapabilities>
    attachAudio: Mock<(source: HTMLMediaElement | AudioNode | AnalyserNode | null) => void>
    setSpeaking: Mock<(active: boolean) => void>
    setViewTransform: Mock<(scale: number, offsetX: number, offsetY: number) => void>
    dispose: Mock<() => void>
    applyEngineFrame: Mock<(frame: AvatarFrame) => void>
    setProfile: Mock<(profile: ModelProfile, source?: ProfileSource) => void>
  }

export function createFakeAdapter(config: FakeAdapterConfig = {}): FakeAdapter {
  const motions = [...(config.motions ?? [])]
  const expressions = [...(config.expressions ?? [])]
  const facsKeys = [...(config.facsKeys ?? [])]
  const state: FakeAdapterState = {
    mounted: false,
    modelUrl: '',
    speaking: false,
    view: { scale: 1, offsetX: 0, offsetY: 0 },
    disposed: false,
    profile: null,
    profileSource: null,
    audio: [],
    frames: [],
    clears: [],
  }

  const adapter = {
    kind: config.kind ?? ('live2d' as AvatarKind),
    state,
    mount: vi.fn(async (_container: HTMLElement) => {
      state.mounted = true
    }),
    unmount: vi.fn(() => {
      state.mounted = false
    }),
    loadModel: vi.fn(async (url: string, _options?: { profileUrl?: string }) => {
      if (config.loadError) throw config.loadError
      state.modelUrl = url
    }),
    setEmotion: vi.fn((_name: string, _intensity: number) => !config.reject),
    setExpression: vi.fn((name: string, holdMs: number) => {
      void name
      void holdMs
      return !config.reject
    }),
    playMotion: vi.fn((group: string, index: number, holdMs: number) => {
      void group
      void index
      void holdMs
      return !config.reject
    }),
    setParameters: vi.fn((facs: Record<string, number>, holdMs: number) => {
      void facs
      void holdMs
      return !config.reject
    }),
    clear: vi.fn((scope: ClearScope) => {
      state.clears.push(scope)
    }),
    getCapabilities: vi.fn(
      (): AvatarCapabilities => ({
        model_type: adapter.kind,
        model_path: state.modelUrl,
        emotions: [],
        expressions: [...expressions],
        motions: [...motions],
        facs_keys: [...facsKeys],
        profile_source: state.profileSource ?? config.profileSource ?? 'none',
        at: 0,
      }),
    ),
    attachAudio: vi.fn((source: HTMLMediaElement | AudioNode | AnalyserNode | null) => {
      state.audio.push(source)
    }),
    setSpeaking: vi.fn((active: boolean) => {
      state.speaking = active
    }),
    setViewTransform: vi.fn((scale: number, offsetX: number, offsetY: number) => {
      state.view = { scale, offsetX, offsetY }
    }),
    dispose: vi.fn(() => {
      state.disposed = true
    }),
    applyEngineFrame: vi.fn((frame: AvatarFrame) => {
      state.frames.push(frame)
    }),
    setProfile: vi.fn((profile: ModelProfile, source?: ProfileSource) => {
      state.profile = profile
      if (source) state.profileSource = source
    }),
  } satisfies FakeAdapter

  return adapter
}

/** 可手动推进的毫秒时钟（performance 层用 options.now，tick 用秒）。 */
export function createClock(startMs = 0) {
  let now = startMs
  return {
    now: (): number => now,
    advance(ms: number): number {
      now += ms
      return now
    },
    set(ms: number): number {
      now = ms
      return now
    },
    seconds: (): number => now / 1000,
  }
}

export function directive(token = 7) {
  return { token, expression: 'Idle', motion: null, suppressParamIds: [] as string[] }
}
