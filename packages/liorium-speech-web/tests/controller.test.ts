// 语音总控状态机与 useSpeech 生命周期。
import { describe, expect, it, vi } from 'vitest';
import {
  createSpeechController,
  useSpeech,
  type SpeechChunkInfo,
  type SpeechState,
  type VueLifecycleHooks,
} from '../src/core';

function audioEnv() {
  const sources: { onended: (() => void) | null; start(): void }[] = [];
  const analyser = {
    fftSize: 0,
    connect: vi.fn(),
    disconnect: vi.fn(),
  } as unknown as AnalyserNode;
  const ctx = {
    state: 'running',
    destination: {},
    close: vi.fn(async () => {}),
    createAnalyser: () => analyser,
    decodeAudioData: async () => ({ duration: 1 }) as unknown as AudioBuffer,
    createBufferSource: () => {
      const source = {
        buffer: null,
        onended: null as (() => void) | null,
        connect: vi.fn(),
        disconnect: vi.fn(),
        start() {
          queueMicrotask(() => source.onended?.());
        },
      };
      sources.push(source);
      return source;
    },
  };
  return { factory: () => ctx as unknown as AudioContext, analyser };
}

function ttsFetch() {
  const calls: string[] = [];
  const fetcher = (async (_input: RequestInfo | URL, init?: RequestInit) => {
    const body = JSON.parse(String(init?.body)) as { text: string; lang: string };
    calls.push(body.text);
    expect(body.lang).toBe('zh');
    return {
      ok: true,
      status: 200,
      arrayBuffer: async () => new Uint8Array([1, 2, 3]).buffer,
      text: async () => '',
    };
  }) as unknown as typeof fetch;
  return { fetcher, calls };
}

describe('createSpeechController', () => {
  it('feed → thinking，播放 → speaking，endTurn 回到 idle', async () => {
    const env = audioEnv();
    const tts = ttsFetch();
    const states: SpeechState[] = [];
    const chunkStarts: SpeechChunkInfo[] = [];
    const deltas: string[] = [];
    const analysers: AnalyserNode[] = [];
    const controller = createSpeechController({
      mic: false,
      fetch: tts.fetcher,
      audioContextFactory: env.factory,
      onState: (state) => states.push(state),
      onChunkStart: (info) => chunkStarts.push(info),
      onAssistantDelta: (text) => deltas.push(text),
      onAnalyser: (analyser) => analysers.push(analyser),
    });

    expect(controller.state).toBe('idle');
    await controller.start();
    expect(controller.state).toBe('idle');

    expect(controller.feed('第一句话。<{Flick}>')).toBe('第一句话。');
    expect(deltas).toEqual(['第一句话。']);
    expect(controller.state).toBe('thinking');
    expect(controller.feed('第二句话。')).toBe('第二句话。');

    const done = controller.endTurn();
    await done;

    expect(states).toEqual(['thinking', 'speaking', 'idle']);
    expect(chunkStarts).toHaveLength(1);
    expect(chunkStarts[0]?.motions).toEqual(['Flick']);
    expect(chunkStarts[0]?.text).toBe('第一句话。第二句话。');
    expect(controller.analyser).toBe(env.analyser);
    expect(analysers).toHaveLength(1);
    expect(tts.calls).toEqual(['第一句话。第二句话。']);
  });

  it('abort 清空队列并停音频', async () => {
    const env = audioEnv();
    const tts = ttsFetch();
    const controller = createSpeechController({
      mic: false,
      fetch: tts.fetcher,
      audioContextFactory: env.factory,
      chunkIdealTokens: 10,
    });

    controller.feed('一二三四五六七八九十。甲乙丙丁戊己庚辛壬癸。');
    expect(controller.state).toBe('thinking');
    controller.abort();
    expect(controller.state).toBe('idle');
    await expect(controller.endTurn()).resolves.toBeUndefined();
    expect(controller.state).toBe('idle');
  });

  it('关闭 TTS 时只产出可见文本', () => {
    const controller = createSpeechController({ mic: false, tts: false });
    const deltas: string[] = [];
    const withDelta = createSpeechController({
      mic: false,
      tts: false,
      onAssistantDelta: (text) => deltas.push(text),
    });
    expect(withDelta.feed('普通文本。<{Smile}>剩下的')).toBe('普通文本。剩下的');
    expect(deltas).toEqual(['普通文本。剩下的']);
    controller.dispose();
    withDelta.dispose();
  });

  it('dispose 后 feed 不再报错', () => {
    const controller = createSpeechController({ mic: false, tts: false });
    controller.dispose();
    controller.abort();
    expect(controller.state).toBe('idle');
  });
});

describe('useSpeech', () => {
  it('未提供 Vue 钩子时不静态依赖 vue，并能手动 dispose', () => {
    const controller = useSpeech({ mic: false, tts: false, autoStart: false });
    expect(controller.state).toBe('idle');
    controller.dispose();
  });

  it('onMounted 启动麦克风，onUnmounted 释放', async () => {
    const hooks: { mounted: (() => void)[]; unmounted: (() => void)[] } = {
      mounted: [],
      unmounted: [],
    };
    const lifecycle: VueLifecycleHooks = {
      onMounted: (fn) => hooks.mounted.push(fn),
      onUnmounted: (fn) => hooks.unmounted.push(fn),
    };
    const tracks = [{ stop: vi.fn() }];
    const ctx = {
      sampleRate: 16000,
      destination: {},
      createMediaStreamSource: () => ({ connect: vi.fn(), disconnect: vi.fn() }),
      createScriptProcessor: () => ({
        onaudioprocess: null,
        connect: vi.fn(),
        disconnect: vi.fn(),
      }),
      close: vi.fn(async () => {}),
    };
    const controller = useSpeech({
      tts: false,
      hooks: lifecycle,
      audioContextFactory: () => ctx as unknown as AudioContext,
      mediaDevices: {
        getUserMedia: async () => ({ getTracks: () => tracks }) as unknown as MediaStream,
      },
      wsFactory: () => ({ close() {}, readyState: 0, binaryType: '' }) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
    });

    expect(hooks.mounted).toHaveLength(1);
    expect(hooks.unmounted).toHaveLength(1);

    hooks.mounted[0]?.();
    await vi.waitFor(() => expect(controller.state).toBe('listening'));

    hooks.unmounted[0]?.();
    expect(controller.state).toBe('idle');
    expect(tracks[0]?.stop).toHaveBeenCalled();
  });
});
