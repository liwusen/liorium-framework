// 语音总控：把 TTS 队列、播放器、麦克风/VAD/ASR 组装成一个状态机，
// 不直接连聊天 WS，也不自带 Vue 组件。

import { createAudioPlayer, type AudioPlayer } from './audio';
import { createMicCapture, type MicCapture, type MicCaptureOptions, type VadConfig } from './mic';
import { stripMotionTokens } from './motions';
import { createTtsQueue, type TtsQueue } from './tts-queue';

/** idle：未启动；listening：麦克风监听；thinking：等待/接收回复；speaking：TTS 播放中。 */
export type SpeechState = 'idle' | 'listening' | 'thinking' | 'speaking';

export interface SpeechEndpoints {
  /** TTS 合成端点，POST {text, lang} → 音频二进制 */
  tts: string;
  /** ASR 端点，POST multipart(file=WAV) → {status, text} */
  asr: string;
  /** VAD WebSocket 端点，二进制 Float32 帧 → {probability, is_speech} */
  vad: string;
}

export interface SpeechVadOptions {
  threshold?: number;
  silenceMs?: number;
  minSpeechMs?: number;
  prerollMs?: number;
  fallbackSegmentMs?: number;
}

export interface SpeechChunkInfo {
  /** 该块文本里的动作 token（`<{MotionName}>` / `<{EXPRESSION:Name}>`），只作为 cue。 */
  motions: string[];
  text: string;
  index: number;
}

export interface SpeechControllerOptions {
  endpoints?: Partial<SpeechEndpoints>;
  lang?: string;
  chunkIdealTokens?: number;
  vad?: SpeechVadOptions;
  /** 关闭麦克风（只做 TTS）。默认 true。 */
  mic?: boolean;
  /** 关闭 TTS（只做采集）。默认 true。 */
  tts?: boolean;
  /** abort() 时是否连麦克风一起停。默认 false（打断后继续监听）。 */
  abortStopsMic?: boolean;
  onUserText?: (text: string) => void;
  /** 去掉动作 token 后的可见增量文本。 */
  onAssistantDelta?: (text: string) => void;
  onChunkStart?: (info: SpeechChunkInfo) => void;
  /** 播放器 AnalyserNode，首次播放时回调一次，宿主交给 avatar 做口型。 */
  onAnalyser?: (analyser: AnalyserNode) => void;
  onState?: (state: SpeechState) => void;
  /** 麦克风子状态（speech/recognizing），用于状态栏「录音中/识别中」。 */
  onMicState?: (state: 'idle' | 'listening' | 'speech' | 'recognizing') => void;
  onVadProbability?: (probability: number, isSpeech: boolean) => void;
  /** VAD WebSocket 连接状态（区分「0%」与「不可用」）。 */
  onVadState?: (state: 'connecting' | 'ready' | 'unavailable') => void;
  onError?: (error: Error) => void;

  // ── 注入点（测试/宿主自定义） ──
  fetch?: typeof fetch;
  mediaDevices?: MicCaptureOptions['mediaDevices'];
  wsFactory?: MicCaptureOptions['wsFactory'];
  audioContextFactory?: MicCaptureOptions['audioContextFactory'];
  resolveWsUrl?: MicCaptureOptions['resolveWsUrl'];
}

export interface SpeechController {
  feed(delta: string): string;
  endTurn(): Promise<void>;
  abort(): void;
  start(): Promise<void>;
  stop(): void;
  pushToTalk(active: boolean): void;
  dispose(): void;
  readonly state: SpeechState;
  readonly analyser: AnalyserNode | null;
}

const DEFAULT_ENDPOINTS: SpeechEndpoints = { tts: '/tts', asr: '/asr', vad: '/vad' };

function toError(err: unknown): Error {
  return err instanceof Error ? err : new Error(String(err));
}

export function createSpeechController(options: SpeechControllerOptions = {}): SpeechController {
  const endpoints: SpeechEndpoints = { ...DEFAULT_ENDPOINTS, ...(options.endpoints ?? {}) };
  let state: SpeechState = 'idle';
  let disposed = false;

  function emitError(err: unknown): void {
    options.onError?.(toError(err));
  }

  function setState(next: SpeechState): void {
    if (state === next) return;
    state = next;
    options.onState?.(next);
  }

  function restingState(): SpeechState {
    return mic?.active ? 'listening' : 'idle';
  }

  const player: AudioPlayer = createAudioPlayer({
    ...(options.audioContextFactory ? { audioContextFactory: options.audioContextFactory } : {}),
    onAnalyser: (analyser) => {
      try {
        options.onAnalyser?.(analyser);
      } catch (err) {
        emitError(err);
      }
    },
    onChunkStart: (meta) => {
      setState('speaking');
      try {
        options.onChunkStart?.({
          motions: meta.motions ?? [],
          text: meta.text ?? '',
          index: meta.index ?? 0,
        });
      } catch (err) {
        emitError(err);
      }
    },
    onError: emitError,
  });

  let queue: TtsQueue | null = null;
  if (options.tts !== false) {
    queue = createTtsQueue({
      endpoint: endpoints.tts,
      lang: options.lang ?? 'zh',
      chunkIdealTokens: options.chunkIdealTokens ?? 30,
      player,
      ...(options.fetch ? { fetch: options.fetch } : {}),
      onError: (err) => emitError(err),
    });
  }

  const vadConfig: Partial<VadConfig> = {
    ...(options.vad?.threshold !== undefined ? { threshold: options.vad.threshold } : {}),
    ...(options.vad?.silenceMs !== undefined ? { silenceMs: options.vad.silenceMs } : {}),
    ...(options.vad?.minSpeechMs !== undefined ? { minSpeechMs: options.vad.minSpeechMs } : {}),
    ...(options.vad?.prerollMs !== undefined ? { prerollMs: options.vad.prerollMs } : {}),
    ...(options.vad?.fallbackSegmentMs !== undefined
      ? { fallbackSegmentMs: options.vad.fallbackSegmentMs }
      : {}),
  };

  let mic: MicCapture | null = null;
  if (options.mic !== false) {
    const micOptions: MicCaptureOptions = {
      vadEndpoint: endpoints.vad,
      asrEndpoint: endpoints.asr,
      ...(options.lang ? { lang: options.lang } : {}),
      ...(options.fetch ? { fetch: options.fetch } : {}),
      ...(options.mediaDevices ? { mediaDevices: options.mediaDevices } : {}),
      ...(options.wsFactory ? { wsFactory: options.wsFactory } : {}),
      ...(options.audioContextFactory
        ? { audioContextFactory: options.audioContextFactory }
        : {}),
      ...(options.resolveWsUrl ? { resolveWsUrl: options.resolveWsUrl } : {}),
      vad: vadConfig,
      onUserText: (text) => {
        setState('thinking');
        try {
          options.onUserText?.(text);
        } catch (err) {
          emitError(err);
        }
      },
      onProbability: (probability, isSpeech) => {
        try {
          options.onVadProbability?.(probability, isSpeech);
        } catch (err) {
          emitError(err);
        }
      },
      onVadState: (next) => {
        try {
          options.onVadState?.(next);
        } catch (err) {
          emitError(err);
        }
      },
      onStateChange: (next) => {
        try {
          options.onMicState?.(next);
        } catch (err) {
          emitError(err);
        }
      },
      onError: emitError,
    };
    mic = createMicCapture(micOptions);
  }

  async function start(): Promise<void> {
    if (disposed) return;
    if (!mic) return; // 只做 TTS：没有麦克风可启动
    try {
      await mic.start();
      setState(mic.active ? 'listening' : 'idle');
    } catch (err) {
      emitError(err);
      setState('idle');
    }
  }

  function stop(): void {
    queue?.abort();
    mic?.stop();
    setState('idle');
  }

  function feed(delta: string): string {
    if (!queue) {
      const visible = stripMotionTokens(delta);
      if (visible) options.onAssistantDelta?.(visible);
      return visible;
    }
    const visible = queue.feed(delta);
    if (visible) {
      if (state !== 'speaking') setState('thinking');
      try {
        options.onAssistantDelta?.(visible);
      } catch (err) {
        emitError(err);
      }
    }
    return visible;
  }

  async function endTurn(): Promise<void> {
    try {
      if (queue) await queue.endTurn();
    } catch (err) {
      emitError(err);
    }
    if (disposed) return;
    setState(restingState());
  }

  function abort(): void {
    queue?.abort();
    player.abort();
    if (options.abortStopsMic) mic?.stop();
    setState(restingState());
  }

  function pushToTalk(active: boolean): void {
    mic?.pushToTalk(active);
    if (active) setState('listening');
  }

  function dispose(): void {
    if (disposed) return;
    disposed = true;
    queue?.abort();
    mic?.stop();
    player.dispose();
    setState('idle');
  }

  return {
    feed,
    endTurn,
    abort,
    start,
    stop,
    pushToTalk,
    dispose,
    get state() {
      return state;
    },
    get analyser() {
      return player.analyser;
    },
  };
}

/** Vue 生命周期钩子；传入以免依赖全局 Vue。 */
export interface VueLifecycleHooks {
  onMounted?: (fn: () => void) => void;
  onUnmounted?: (fn: () => void) => void;
}

export interface UseSpeechOptions extends SpeechControllerOptions {
  /** onMounted 后自动 start()，默认 true。 */
  autoStart?: boolean;
  /** Vue 的 onMounted/onUnmounted；未传时尝试全局 Vue（CDN/全局构建）。 */
  hooks?: VueLifecycleHooks;
}

let configuredHooks: VueLifecycleHooks | null = null;

/** 宿主启动期注入 Vue 钩子（等价于 options.hooks，但只需一次）。 */
export function setVueLifecycleHooks(hooks: VueLifecycleHooks | null): void {
  configuredHooks = hooks;
}

function globalVueHooks(): VueLifecycleHooks | null {
  // 全局构建（CDN）会把 vue 挂到 window.Vue；打包场景请用 hooks 选项
  const scope: unknown = globalThis;
  if (typeof scope !== 'object' || scope === null || !('Vue' in scope)) return null;
  const vue: unknown = scope.Vue;
  if (typeof vue !== 'object' || vue === null) return null;
  if (!('onMounted' in vue) || !('onUnmounted' in vue)) return null;
  const { onMounted, onUnmounted } = vue;
  if (typeof onMounted !== 'function' || typeof onUnmounted !== 'function') return null;
  return {
    onMounted: (fn) => {
      onMounted(fn);
    },
    onUnmounted: (fn) => {
      onUnmounted(fn);
    },
  };
}

/**
 * Vue composable：只做生命周期（onMounted 启动、onUnmounted 释放）。
 * 不静态 import 'vue'，因此宿主未装 vue 时 import 本包不会失败。
 */
export function useSpeech(options: UseSpeechOptions = {}): SpeechController {
  const controller = createSpeechController(options);
  const hooks = options.hooks ?? configuredHooks ?? globalVueHooks();
  const autoStart = options.autoStart !== false;
  if (hooks?.onMounted) {
    hooks.onMounted(() => {
      if (autoStart) void controller.start();
    });
  } else if (autoStart) {
    void controller.start();
  }
  if (hooks?.onUnmounted) hooks.onUnmounted(() => controller.dispose());
  return controller;
}
