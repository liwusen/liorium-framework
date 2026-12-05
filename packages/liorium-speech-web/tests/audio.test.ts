// 播放器：AnalyserNode 只回调一次、块事件、abort/dispose。
import { describe, expect, it, vi } from 'vitest';
import { createAudioPlayer, type AudioChunkMeta, type PlayResult } from '../src/audio';

interface FakeSource {
  buffer: unknown;
  onended: (() => void) | null;
  started: boolean;
  start(): void;
  connect(): void;
  disconnect(): void;
}

function createFakeEnv(options: { autoEnd?: boolean; decodeError?: boolean } = {}) {
  let autoEnd = options.autoEnd !== false;
  const sources: FakeSource[] = [];
  const analyser = {
    fftSize: 0,
    connect: vi.fn(),
    disconnect: vi.fn(),
  } as unknown as AnalyserNode;
  const close = vi.fn(async () => {});
  let analyserCreated = 0;

  const ctx = {
    state: 'running',
    destination: {},
    close,
    createAnalyser: () => {
      analyserCreated += 1;
      return analyser;
    },
    decodeAudioData: async (buffer: ArrayBuffer): Promise<AudioBuffer> => {
      if (options.decodeError) throw new Error('decode failed');
      return { duration: buffer.byteLength } as unknown as AudioBuffer;
    },
    createBufferSource: (): FakeSource => {
      const source: FakeSource = {
        buffer: null,
        onended: null,
        started: false,
        start() {
          source.started = true;
          if (autoEnd) queueMicrotask(() => source.onended?.());
        },
        connect: vi.fn(),
        disconnect: vi.fn(),
      };
      sources.push(source);
      return source;
    },
  };

  return {
    factory: () => ctx as unknown as AudioContext,
    analyser,
    sources,
    close,
    get analyserCreated() {
      return analyserCreated;
    },
    setAutoEnd(value: boolean) {
      autoEnd = value;
    },
  };
}

const meta = (text: string, index: number, motions: string[] = []): AudioChunkMeta => ({
  text,
  index,
  motions,
});

describe('createAudioPlayer', () => {
  it('onAnalyser 只回调一次，块事件按序触发', async () => {
    const env = createFakeEnv();
    const analyserCalls: AnalyserNode[] = [];
    const starts: AudioChunkMeta[] = [];
    const ends: AudioChunkMeta[] = [];
    const player = createAudioPlayer({
      audioContextFactory: env.factory,
      onAnalyser: (analyser) => analyserCalls.push(analyser),
      onChunkStart: (info) => starts.push(info),
      onEnd: (info) => ends.push(info),
    });

    await player.play(new Uint8Array([1, 2]).buffer, meta('一', 0, ['Flick']));
    await player.play(new Uint8Array([3]).buffer, meta('二', 1));

    expect(analyserCalls).toEqual([env.analyser]);
    expect(env.analyserCreated).toBe(1);
    expect(starts.map((m) => m.text)).toEqual(['一', '二']);
    expect(starts[0]?.motions).toEqual(['Flick']);
    expect(ends.map((m) => m.text)).toEqual(['一', '二']);
    expect(player.analyser).toBe(env.analyser);
    expect(player.playing).toBe(false);
    expect(env.sources).toHaveLength(2);
    expect(env.sources.every((s) => s.started)).toBe(true);
  });

  it('abort 停止当前播放并 resolve 为 aborted', async () => {
    const env = createFakeEnv({ autoEnd: false });
    const ends: AudioChunkMeta[] = [];
    const player = createAudioPlayer({
      audioContextFactory: env.factory,
      onEnd: (info) => ends.push(info),
    });

    const result = player.play(new Uint8Array([1]).buffer, meta('一', 0));
    await Promise.resolve();
    await Promise.resolve();
    expect(player.playing).toBe(true);

    player.abort();
    await expect(result).resolves.toBe('aborted' satisfies PlayResult);
    expect(player.playing).toBe(false);
    expect(ends).toHaveLength(1);
  });

  it('解码失败走 onError 并 reject', async () => {
    const env = createFakeEnv({ decodeError: true });
    const errors: string[] = [];
    const player = createAudioPlayer({
      audioContextFactory: env.factory,
      onError: (error) => errors.push(error.message),
    });

    await expect(player.play(new Uint8Array([1]).buffer)).rejects.toThrow('decode failed');
    expect(errors).toEqual(['decode failed']);
  });

  it('dispose 关闭 AudioContext 且之后 play 返回 aborted', async () => {
    const env = createFakeEnv();
    const player = createAudioPlayer({ audioContextFactory: env.factory });
    await player.play(new Uint8Array([1]).buffer, meta('一', 0));
    player.dispose();
    expect(env.close).toHaveBeenCalledTimes(1);
    await expect(player.play(new Uint8Array([2]).buffer)).resolves.toBe(
      'aborted' satisfies PlayResult,
    );
  });
});
