// WebAudio 播放器：ArrayBuffer/Blob → AudioBufferSourceNode，AnalyserNode 交给口型层。

import { deferred } from './deferred';

/** 单个音频块的元信息；motions 仅作为动作 cue 透传，播放器不自己播动作。 */
export interface AudioChunkMeta {
  index?: number;
  text?: string;
  motions?: string[];
}

export type PlayResult = 'ended' | 'aborted';

export interface AudioPlayerOptions {
  /** 注入 AudioContext 构造（测试用）；默认 `globalThis.AudioContext`。 */
  audioContextFactory?: () => AudioContext;
  /** 第一次创建 AnalyserNode 后回调一次，宿主据此 attachAudio 给 avatar。 */
  onAnalyser?: (analyser: AnalyserNode) => void;
  onChunkStart?: (meta: AudioChunkMeta) => void;
  onEnd?: (meta: AudioChunkMeta) => void;
  onError?: (error: Error) => void;
}

export interface AudioPlayer {
  play(source: ArrayBuffer | Blob, meta?: AudioChunkMeta): Promise<PlayResult>;
  abort(): void;
  readonly analyser: AnalyserNode | null;
  readonly playing: boolean;
  dispose(): void;
}

function defaultContextFactory(): AudioContext {
  const g = globalThis as {
    AudioContext?: typeof AudioContext;
    webkitAudioContext?: typeof AudioContext;
  };
  const Ctor = g.AudioContext ?? g.webkitAudioContext;
  if (!Ctor) throw new Error('当前环境不支持 WebAudio');
  return new Ctor();
}

function toError(err: unknown): Error {
  return err instanceof Error ? err : new Error(String(err));
}

/**
 * 创建播放器。同一时刻只播一个块：新块会先停掉当前块。
 * `play()` resolve 为 'ended'（正常播完）或 'aborted'（被打断/被新块顶掉）。
 */
export function createAudioPlayer(options: AudioPlayerOptions = {}): AudioPlayer {
  const factory = options.audioContextFactory ?? defaultContextFactory;
  let ctx: AudioContext | null = null;
  let analyser: AnalyserNode | null = null;
  let source: AudioBufferSourceNode | null = null;
  let current: { meta: AudioChunkMeta; resolve: (r: PlayResult) => void } | null = null;
  let generation = 0;
  let disposed = false;

  function ensureContext(): AudioContext {
    if (ctx) return ctx;
    ctx = factory();
    analyser = ctx.createAnalyser();
    analyser.fftSize = 2048;
    analyser.connect(ctx.destination);
    if (ctx.state === 'suspended' && typeof ctx.resume === 'function') {
      void ctx.resume().catch(() => {});
    }
    if (options.onAnalyser) {
      try {
        options.onAnalyser(analyser);
      } catch (err) {
        options.onError?.(toError(err));
      }
    }
    return ctx;
  }

  function settleSource(result: PlayResult): void {
    const pending = current;
    current = null;
    if (source) {
      try {
        source.onended = null;
        source.disconnect();
      } catch {
        /* 节点已断开 */
      }
      source = null;
    }
    if (pending) {
      options.onEnd?.(pending.meta);
      pending.resolve(result);
    }
  }

  function toArrayBuffer(input: ArrayBuffer | Blob): Promise<ArrayBuffer> {
    if (input instanceof ArrayBuffer) return Promise.resolve(input);
    if (typeof Blob !== 'undefined' && input instanceof Blob) return input.arrayBuffer();
    return Promise.reject(new Error('不支持的音频源类型'));
  }

  async function play(input: ArrayBuffer | Blob, meta: AudioChunkMeta = {}): Promise<PlayResult> {
    if (disposed) return 'aborted';
    const audioCtx = ensureContext();
    const gen = ++generation;
    settleSource('aborted');
    let buffer: AudioBuffer;
    try {
      const raw = await toArrayBuffer(input);
      // decodeAudioData 会 detach 传入的 buffer，复制一份避免影响调用方
      buffer = await audioCtx.decodeAudioData(raw.slice(0));
    } catch (err) {
      const error = toError(err);
      options.onError?.(error);
      throw error;
    }
    if (gen !== generation || disposed) return 'aborted';

    const { promise, resolve } = deferred<PlayResult>();
    const node = audioCtx.createBufferSource();
    node.buffer = buffer;
    if (analyser) node.connect(analyser);
    else node.connect(audioCtx.destination);
    source = node;
    current = { meta, resolve };
    let settled = false;
    node.onended = () => {
      if (settled) return;
      settled = true;
      settleSource('ended');
    };
    try {
      options.onChunkStart?.(meta);
      node.start();
    } catch (err) {
      settled = true;
      const error = toError(err);
      current = null;
      try {
        node.disconnect();
      } catch {
        /* 忽略 */
      }
      if (source === node) source = null;
      options.onError?.(error);
      resolve('aborted');
    }
    return promise;
  }

  function abort(): void {
    generation += 1;
    settleSource('aborted');
  }

  function dispose(): void {
    if (disposed) return;
    disposed = true;
    abort();
    if (analyser) {
      try {
        analyser.disconnect();
      } catch {
        /* 忽略 */
      }
      analyser = null;
    }
    if (ctx) {
      try {
        void ctx.close();
      } catch {
        /* 忽略 */
      }
      ctx = null;
    }
  }

  return {
    play,
    abort,
    dispose,
    get analyser() {
      return analyser;
    },
    get playing() {
      return current !== null;
    },
  };
}
