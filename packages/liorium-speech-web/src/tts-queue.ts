// 流式 TTS 队列：delta → 分块 → 并发合成 → 按序播放。
// 乱序完成不越位；单块失败跳过并回调 onError，不阻塞后续块。

import { deferred } from './deferred';
import { createMotionTokenExtractor, type MotionToken } from './motions';
import { createChunker } from './splitter';
import type { AudioChunkMeta, PlayResult } from './audio';

/** 播放器最小接口；`createAudioPlayer()` 的返回值直接可用。 */
export interface TtsPlayerPort {
  play(source: ArrayBuffer, meta?: AudioChunkMeta): Promise<PlayResult>;
  abort(): void;
}

export interface TtsQueueErrorInfo {
  index: number;
  text: string;
}

export interface TtsQueueOptions {
  /** TTS 端点（相对路径，如 '/tts'）。 */
  endpoint: string;
  lang?: string;
  chunkIdealTokens?: number;
  player: TtsPlayerPort;
  /** 注入 fetch（测试用）。 */
  fetch?: typeof fetch;
  onEnd?: () => void;
  onError?: (error: Error, info: TtsQueueErrorInfo) => void;
}

export interface TtsQueue {
  /** 喂入 assistant delta，返回去掉动作 token 后的可见文本。 */
  feed(delta: string): string;
  /** 回合结束：flush 分块器尾部，等待全部播放完。 */
  endTurn(): Promise<void>;
  /** 清空队列并停音频。 */
  abort(): void;
  readonly pending: number;
  readonly idle: boolean;
}

type ItemStatus = 'pending' | 'ready' | 'failed';

interface QueueItem {
  index: number;
  text: string;
  motions: string[];
  status: ItemStatus;
  played: boolean;
  buffer: ArrayBuffer | null;
  /** pending 状态被 settle（合成完成/失败/中断）时 resolve。 */
  settled: Promise<void>;
  settle: () => void;
}

export function createTtsQueue(options: TtsQueueOptions): TtsQueue {
  const doFetch = options.fetch ?? globalThis.fetch;
  if (!doFetch) throw new Error('当前环境没有 fetch，无法合成 TTS');
  const lang = options.lang ?? 'zh';

  let chunker = createChunker(options.chunkIdealTokens);
  const extractor = createMotionTokenExtractor();
  let pendingTokens: MotionToken[] = [];

  let items: QueueItem[] = [];
  let playIndex = 0;
  let ended = false;
  let pumping = false;
  let generation = 0;
  let drainResolve: (() => void) | null = null;

  function makeItem(index: number, text: string): QueueItem {
    const { promise, resolve } = deferred<void>();
    return {
      index,
      text,
      motions: [],
      status: 'pending',
      played: false,
      buffer: null,
      settled: promise,
      settle: resolve,
    };
  }

  function emitError(error: unknown, index: number, text: string): void {
    options.onError?.(error instanceof Error ? error : new Error(String(error)), {
      index,
      text,
    });
  }

  async function synthesize(item: QueueItem, gen: number): Promise<void> {
    try {
      const res = await doFetch(options.endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ text: item.text, lang }),
      });
      if (!res.ok) {
        const detail = await res.text().catch(() => '');
        throw new Error(`TTS ${res.status}${detail ? ` ${detail.slice(0, 200)}` : ''}`);
      }
      const buffer = await res.arrayBuffer();
      if (gen !== generation) return;
      if (!buffer || buffer.byteLength === 0) throw new Error('TTS 返回空音频');
      item.buffer = buffer;
      item.status = 'ready';
    } catch (err) {
      if (gen !== generation) return;
      item.status = 'failed';
      item.buffer = null;
      emitError(err, item.index, item.text);
    } finally {
      item.settle();
    }
  }

  function resolveDrain(): void {
    const resolve = drainResolve;
    drainResolve = null;
    ended = false;
    resolve?.();
  }

  function resetTurn(): void {
    items = [];
    playIndex = 0;
    chunker = createChunker(options.chunkIdealTokens);
    pendingTokens = [];
  }

  // 单一播放泵：始终按 items 顺序推进；乱序完成的块先等前面的块播完。
  async function pump(): Promise<void> {
    if (pumping) return;
    pumping = true;
    try {
      for (;;) {
        const item = items[playIndex];
        if (!item) {
          if (ended) {
            options.onEnd?.();
            resolveDrain();
            resetTurn();
            generation += 1;
          }
          break;
        }
        if (item.status === 'pending') {
          await item.settled;
          continue;
        }
        if (item.status === 'failed' || !item.buffer) {
          playIndex += 1;
          continue;
        }
        const gen = generation;
        const buffer = item.buffer;
        item.buffer = null;
        item.played = true;
        const meta: AudioChunkMeta = {
          index: item.index,
          text: item.text,
          motions: item.motions,
        };
        try {
          await options.player.play(buffer, meta);
        } catch (err) {
          if (gen !== generation) continue;
          emitError(err, item.index, item.text);
        }
        if (gen !== generation) continue; // 被打断：items 已重置，按新状态继续
        playIndex += 1;
      }
    } finally {
      pumping = false;
    }
  }

  function enqueueChunk(text: string, start: number, end: number): void {
    const clean = text.trim();
    if (!clean) return;
    const item = makeItem(items.length, clean);
    item.motions = pendingTokens.filter((t) => t.pos >= start && t.pos < end).map((t) => t.motion);
    pendingTokens = pendingTokens.filter((t) => t.pos < start || t.pos >= end);
    items.push(item);
    const gen = generation;
    void synthesize(item, gen);
    void pump();
  }

  /** 尾部剩余 token 挂到最后一个块；没有块时丢弃（无音频可 cue）。 */
  function flushPendingMotions(): void {
    if (pendingTokens.length === 0) return;
    const last = items[items.length - 1];
    if (last) last.motions.push(...pendingTokens.map((t) => t.motion));
    pendingTokens = [];
  }

  function feed(delta: string): string {
    const { visible, tokens } = extractor.feed(delta);
    pendingTokens.push(...tokens);
    if (!visible) return '';
    for (const chunk of chunker.feed(visible)) enqueueChunk(chunk.text, chunk.start, chunk.end);
    return visible;
  }

  function endTurn(): Promise<void> {
    extractor.flush();
    for (const chunk of chunker.flush()) enqueueChunk(chunk.text, chunk.start, chunk.end);
    flushPendingMotions();
    const { promise, resolve } = deferred<void>();
    drainResolve = resolve;
    ended = true;
    void pump();
    return promise;
  }

  function abort(): void {
    generation += 1;
    try {
      options.player.abort();
    } catch {
      /* 播放器已销毁 */
    }
    for (const item of items) item.settle();
    resolveDrain();
    resetTurn();
  }

  return {
    feed,
    endTurn,
    abort,
    get pending() {
      return Math.max(0, items.length - playIndex);
    },
    get idle() {
      return items.length === 0 && drainResolve === null;
    },
  };
}
