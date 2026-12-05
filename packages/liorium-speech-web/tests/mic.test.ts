// 麦克风/VAD：帧长 512、16k 重采样、pre-roll/silence/min-speech、VAD 断开降级、PTT。
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createMicCapture, resampleFloat32 } from '../src/mic';

const FRAME = 512;

class FakeWebSocket {
  static instances: FakeWebSocket[] = [];
  readyState = 0;
  binaryType = 'blob';
  sent: ArrayBuffer[] = [];
  onopen: ((ev: Event) => void) | null = null;
  onmessage: ((ev: MessageEvent) => void) | null = null;
  onclose: ((ev: Event) => void) | null = null;
  onerror: ((ev: Event) => void) | null = null;

  constructor(readonly url: string) {
    FakeWebSocket.instances.push(this);
  }

  send(data: ArrayBuffer): void {
    this.sent.push(data);
  }

  close(): void {
    if (this.readyState === 3) return;
    this.readyState = 3;
    this.onclose?.(new Event('close'));
  }

  open(): void {
    this.readyState = 1;
    this.onopen?.(new Event('open'));
  }

  emit(payload: unknown): void {
    this.onmessage?.({ data: JSON.stringify(payload) } as MessageEvent);
  }
}

interface FakeProcessor {
  onaudioprocess: ((ev: AudioProcessingEvent) => void) | null;
  connect: ReturnType<typeof vi.fn>;
  disconnect: ReturnType<typeof vi.fn>;
}

function createMicEnv(sampleRate = 16000) {
  const processors: FakeProcessor[] = [];
  const tracks = [{ stop: vi.fn() }];
  const ctx = {
    sampleRate,
    destination: {},
    createMediaStreamSource: () => ({ connect: vi.fn(), disconnect: vi.fn() }),
    createScriptProcessor: () => {
      const processor: FakeProcessor = {
        onaudioprocess: null,
        connect: vi.fn(),
        disconnect: vi.fn(),
      };
      processors.push(processor);
      return processor;
    },
    close: vi.fn(async () => {}),
  };
  const stream = { getTracks: () => tracks };
  return {
    audioContextFactory: () => ctx as unknown as AudioContext,
    mediaDevices: { getUserMedia: async () => stream as unknown as MediaStream },
    push(samples: Float32Array): void {
      const processor = processors[0];
      processor?.onaudioprocess?.({
        inputBuffer: { getChannelData: () => samples },
      } as unknown as AudioProcessingEvent);
    },
    pushFrame(): void {
      this.push(new Float32Array(FRAME).fill(0.25));
    },
    processors,
    tracks,
  };
}

interface AsrCall {
  url: string;
  body: FormData;
}

function createAsrFetch(result: { text?: string; ok?: boolean } = {}) {
  const calls: AsrCall[] = [];
  const fetcher = (async (input: RequestInfo | URL, init?: RequestInit) => {
    calls.push({ url: String(input), body: init?.body as FormData });
    const ok = result.ok !== false;
    return {
      ok,
      status: ok ? 200 : 500,
      text: async () =>
        ok ? JSON.stringify({ status: 'success', text: result.text ?? '你好' }) : 'boom',
      arrayBuffer: async () => new ArrayBuffer(0),
    };
  }) as unknown as typeof fetch;
  return { fetcher, calls };
}

/** 推进 0ms 去抖定时器并清空由此产生的微任务链。 */
async function flushAsync(): Promise<void> {
  await vi.advanceTimersByTimeAsync(0);
  for (let i = 0; i < 12; i++) await Promise.resolve();
}

function fileOf(call: AsrCall): Blob {
  const file = call.body.get('file');
  if (!(file instanceof Blob)) throw new Error('缺少 file 字段');
  return file;
}

describe('createMicCapture', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    FakeWebSocket.instances = [];
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it('按 512 帧、16k 发送到 VAD WebSocket', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv(16000);
    const wsFactory = (url: string) => new FakeWebSocket(url) as unknown as WebSocket;
    const mic = createMicCapture({
      vadEndpoint: '/vad',
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory,
      resolveWsUrl: (path) => `ws://test${path}`,
    });

    await mic.start();
    const ws = FakeWebSocket.instances[0];
    expect(ws?.url).toBe('ws://test/vad');
    ws?.open();

    env.pushFrame();
    env.pushFrame();
    expect(ws?.sent).toHaveLength(2);
    expect(ws?.sent[0]?.byteLength).toBe(FRAME * 4);
    expect(new Float32Array(ws?.sent[0] as ArrayBuffer)[0]).toBeCloseTo(0.25);

    mic.stop();
    expect(env.tracks[0]?.stop).toHaveBeenCalled();
  });

  it('48k 输入被重采样为 16k 并切成 512 帧', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv(48000);
    const mic = createMicCapture({
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
    });
    await mic.start();
    const ws = FakeWebSocket.instances[0];
    ws?.open();

    env.push(new Float32Array(4096).fill(0.1));
    // 4096 @48k → 1365 @16k → 2 帧，余 341
    expect(ws?.sent).toHaveLength(2);
    expect(resampleFloat32(new Float32Array(480), 48000, 16000)).toHaveLength(160);
  });

  it('pre-roll + 静音判定后提交 WAV 到 /asr', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const asr = createAsrFetch({ text: '你好' });
    const states: string[] = [];
    const texts: string[] = [];
    const mic = createMicCapture({
      asrEndpoint: '/asr',
      vadEndpoint: '/vad',
      vad: { endDebounceMs: 0 },
      fetch: asr.fetcher,
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
      onStateChange: (state) => states.push(state),
      onUserText: (text) => texts.push(text),
    });

    await mic.start();
    const ws = FakeWebSocket.instances[0];
    ws?.open();

    // 24 帧静音 → pre-roll 只保留最后 8 帧
    for (let i = 0; i < 24; i++) env.pushFrame();
    ws?.emit({ probability: 0.9, is_speech: true });
    expect(mic.state).toBe('speech');

    for (let i = 0; i < 16; i++) {
      env.pushFrame();
      ws?.emit({ probability: 0.9, is_speech: true });
    }
    // 22 帧静音 = 700ms
    for (let i = 0; i < 22; i++) ws?.emit({ probability: 0.05, is_speech: false });

    await flushAsync();
    expect(asr.calls).toHaveLength(1);
    expect(asr.calls[0]?.url).toBe('/asr');
    const file = fileOf(asr.calls[0] as AsrCall);
    // 8 帧 pre-roll + 16 帧语音
    expect(file.size).toBe(44 + 24 * FRAME * 2);
    expect(file.type).toBe('audio/wav');
    expect(texts).toEqual(['你好']);
    expect(states).toContain('recognizing');

    mic.stop();
  });

  it('is_speech 以服务端判定为准（阈值可配）', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const asr = createAsrFetch();
    const mic = createMicCapture({
      vad: { endDebounceMs: 0 },
      fetch: asr.fetcher,
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
    });

    await mic.start();
    const ws = FakeWebSocket.instances[0];
    ws?.open();
    for (let i = 0; i < 40; i++) ws?.emit({ probability: 0.9, is_speech: false });
    expect(mic.state).toBe('listening');
    expect(asr.calls).toHaveLength(0);
    ws?.emit({ probability: 0.9, is_speech: true });
    expect(mic.state).toBe('speech');
    mic.stop();
  });

  it('语音过短不上传', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const asr = createAsrFetch();
    const mic = createMicCapture({
      vad: { endDebounceMs: 0 },
      fetch: asr.fetcher,
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
    });

    await mic.start();
    const ws = FakeWebSocket.instances[0];
    ws?.open();

    ws?.emit({ probability: 0.9, is_speech: true });
    for (let i = 0; i < 22; i++) ws?.emit({ probability: 0.05, is_speech: false });
    await flushAsync();
    expect(asr.calls).toHaveLength(0);

    mic.stop();
  });

  it('VAD 连接状态从 connecting → ready → unavailable', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const states: string[] = [];
    const mic = createMicCapture({
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
      onVadState: (state) => states.push(state),
    });

    await mic.start();
    expect(states).toEqual(['connecting']);
    const ws = FakeWebSocket.instances[0];
    ws?.open();
    expect(states).toEqual(['connecting', 'ready']);
    ws?.close();
    expect(states).toEqual(['connecting', 'ready', 'unavailable']);
    mic.stop();
  });

  it('VAD 降级帧只标记不可用，不关麦也不触发 ASR', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const asr = createAsrFetch();
    const states: string[] = [];
    const mic = createMicCapture({
      fetch: asr.fetcher,
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
      onVadState: (state) => states.push(state),
    });

    await mic.start();
    const ws = FakeWebSocket.instances[0];
    ws?.open();
    for (let i = 0; i < 5; i++) {
      env.pushFrame();
      ws?.emit({ probability: 0, is_speech: false, error: 'VAD 不可用: torch missing' });
    }
    await flushAsync();
    expect(states).toEqual(['connecting', 'ready', 'unavailable']);
    expect(mic.active).toBe(true);
    expect(asr.calls).toHaveLength(0);

    ws?.emit({ probability: 0.8, is_speech: true });
    expect(states.at(-1)).toBe('ready');
    mic.stop();
  });

  it('VAD 不可用时默认不自动上传（与 Faust 一致）', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const asr = createAsrFetch();
    const mic = createMicCapture({
      fetch: asr.fetcher,
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
    });

    await mic.start();
    const ws = FakeWebSocket.instances[0];
    ws?.open();
    ws?.close();
    for (let i = 0; i < 40; i++) env.pushFrame();
    await flushAsync();
    expect(asr.calls).toHaveLength(0);

    mic.stop();
  });

  it('VAD 断开后降级为固定分段', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const asr = createAsrFetch();
    const errors: string[] = [];
    const mic = createMicCapture({
      vad: { fallbackSegmentMs: 320 },
      fetch: asr.fetcher,
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
      onError: (error) => errors.push(error.message),
    });

    await mic.start();
    const ws = FakeWebSocket.instances[0];
    ws?.open();
    ws?.close();
    const sentBefore = ws?.sent.length ?? 0;

    for (let i = 0; i < 10; i++) env.pushFrame();
    await flushAsync();
    expect(ws?.sent.length).toBe(sentBefore);
    expect(asr.calls).toHaveLength(1);
    const file = fileOf(asr.calls[0] as AsrCall);
    expect(file.size).toBe(44 + 10 * FRAME * 2);
    expect(errors).toHaveLength(0);

    mic.stop();
  });

  it('PTT 旁路 VAD，松手立即上传；全程无人声则忽略', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const asr = createAsrFetch();
    const mic = createMicCapture({
      fetch: asr.fetcher,
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
    });

    await mic.start();
    const ws = FakeWebSocket.instances[0];
    ws?.open();

    for (let i = 0; i < 5; i++) env.pushFrame();
    mic.pushToTalk(true);
    expect(mic.state).toBe('speech');
    for (let i = 0; i < 10; i++) env.pushFrame();
    mic.pushToTalk(false);
    await flushAsync();
    expect(asr.calls).toHaveLength(1);
    expect(fileOf(asr.calls[0] as AsrCall).size).toBe(44 + 15 * FRAME * 2);

    mic.pushToTalk(true);
    for (let i = 0; i < 10; i++) {
      env.pushFrame();
      ws?.emit({ probability: 0.01, is_speech: false });
    }
    mic.pushToTalk(false);
    await flushAsync();
    expect(asr.calls).toHaveLength(1);

    mic.stop();
  });

  it('ASR 服务错误走 onError', async () => {
    FakeWebSocket.instances = [];
    const env = createMicEnv();
    const asr = createAsrFetch({ ok: false });
    const errors: string[] = [];
    const mic = createMicCapture({
      vad: { endDebounceMs: 0 },
      fetch: asr.fetcher,
      audioContextFactory: env.audioContextFactory,
      mediaDevices: env.mediaDevices,
      wsFactory: (url) => new FakeWebSocket(url) as unknown as WebSocket,
      resolveWsUrl: (path) => path,
      onError: (error) => errors.push(error.message),
    });

    await mic.start();
    mic.pushToTalk(true);
    for (let i = 0; i < 12; i++) env.pushFrame();
    mic.pushToTalk(false);
    await flushAsync();
    expect(errors).toHaveLength(1);
    expect(errors[0]).toContain('ASR 500');

    mic.stop();
  });
});
