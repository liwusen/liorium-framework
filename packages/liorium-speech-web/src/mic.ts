// 麦克风采集：getUserMedia → 重采样 16k → 512 帧 → WS /vad；语音段 WAV → POST /asr。
// VAD 不可用时降级为固定分段；PTT 旁路 VAD，松手即上传。

export type MicState = 'idle' | 'listening' | 'speech' | 'recognizing';
export type VadConnectionState = 'connecting' | 'ready' | 'unavailable';

export interface VadConfig {
  /** 判为人声的概率阈值 */
  threshold: number;
  /** 连续静音多久算说完 */
  silenceMs: number;
  /** 最短语音时长，过短不上传 */
  minSpeechMs: number;
  /** 语音开始前保留的音频 */
  prerollMs: number;
  /** 送往 VAD 的帧长（采样点） */
  frameSize: number;
  /** 采集目标采样率 */
  sampleRate: number;
  /** VAD 不可用时的固定分段窗口；0 = 关闭（与 Faust 一致，只允许 PTT）。 */
  fallbackSegmentMs: number;
  /** 静音判定的去抖时长 */
  endDebounceMs: number;
}

export interface MicCaptureOptions {
  /** VAD WebSocket 端点（相对路径，如 '/vad'）。 */
  vadEndpoint?: string;
  /** ASR HTTP 端点（相对路径，如 '/asr'）。 */
  asrEndpoint?: string;
  lang?: string;
  vad?: Partial<VadConfig>;
  fetch?: typeof fetch;
  /** 注入 WS 构造（测试用）。 */
  wsFactory?: (url: string) => WebSocket;
  /** 注入 getUserMedia 宿主（测试用）。 */
  mediaDevices?: Pick<MediaDevices, 'getUserMedia'>;
  /** 注入 AudioContext 构造（测试用）。 */
  audioContextFactory?: () => AudioContext;
  /** 端点路径 → ws URL；默认按 location 推导。 */
  resolveWsUrl?: (path: string) => string;
  onUserText?: (text: string) => void;
  onSpeechStart?: () => void;
  onSpeechEnd?: (info: { probability: number; frames: number }) => void;
  onProbability?: (probability: number, isSpeech: boolean) => void;
  /** VAD WebSocket 连接状态（页面用于区分「0%」与「不可用」）。 */
  onVadState?: (state: VadConnectionState) => void;
  onStateChange?: (state: MicState) => void;
  onError?: (error: Error) => void;
}

export interface MicCapture {
  start(): Promise<void>;
  stop(): void;
  /** PTT：按住 true 时旁路 VAD，全量收集；false 时收尾上传。 */
  pushToTalk(active: boolean): void;
  readonly state: MicState;
  readonly active: boolean;
}

export const DEFAULT_VAD_CONFIG: VadConfig = {
  threshold: 0.5,
  silenceMs: 700,
  minSpeechMs: 250,
  prerollMs: 250,
  frameSize: 512,
  sampleRate: 16000,
  fallbackSegmentMs: 0,
  endDebounceMs: 300,
};

const PTT_SILENCE_HIT_RATIO = 0.1;
const SCRIPT_BUFFER_SIZE = 4096;
const WORKLET_NAME = 'liorium-mic-capture';
const WORKLET_SOURCE = `
class LioriumMicCapture extends AudioWorkletProcessor {
  process(inputs) {
    const channel = inputs[0] && inputs[0][0];
    if (channel) this.port.postMessage(new Float32Array(channel));
    return true;
  }
}
registerProcessor('${WORKLET_NAME}', LioriumMicCapture);
`;

/** 线性插值重采样（与 faust audio-utils.resampleFloat32 同算法）。 */
export function resampleFloat32(
  input: Float32Array,
  srcRate: number,
  dstRate: number,
): Float32Array {
  if (srcRate === dstRate) return input;
  const ratio = srcRate / dstRate;
  const newLen = Math.round(input.length / ratio);
  const out = new Float32Array(newLen);
  for (let i = 0; i < newLen; i++) {
    const idx = i * ratio;
    const i0 = Math.floor(idx);
    const i1 = Math.min(Math.ceil(idx), input.length - 1);
    const t = idx - i0;
    out[i] = (1 - t) * (input[i0] ?? 0) + t * (input[i1] ?? 0);
  }
  return out;
}

/** 单声道 16-bit WAV 编码。 */
export function encodeWav(samples: Float32Array, sampleRate: number): Blob {
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const writeString = (offset: number, text: string): void => {
    for (let i = 0; i < text.length; i++) view.setUint8(offset + i, text.charCodeAt(i));
  };
  writeString(0, 'RIFF');
  view.setUint32(4, 36 + samples.length * 2, true);
  writeString(8, 'WAVE');
  writeString(12, 'fmt ');
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeString(36, 'data');
  view.setUint32(40, samples.length * 2, true);
  let offset = 44;
  for (let i = 0; i < samples.length; i++, offset += 2) {
    const s = Math.max(-1, Math.min(1, samples[i] ?? 0));
    view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Blob([buffer], { type: 'audio/wav' });
}

function toError(err: unknown): Error {
  return err instanceof Error ? err : new Error(String(err));
}

function defaultMediaDevices(): Pick<MediaDevices, 'getUserMedia'> {
  if (typeof navigator === 'undefined' || !navigator.mediaDevices) {
    throw new Error('当前环境没有麦克风 API');
  }
  return navigator.mediaDevices;
}

function defaultContextFactory(): AudioContext {
  const Ctor =
    typeof AudioContext !== 'undefined'
      ? AudioContext
      : (globalThis as unknown as { webkitAudioContext?: typeof AudioContext })
          .webkitAudioContext;
  if (!Ctor) throw new Error('当前环境不支持 WebAudio');
  return new Ctor();
}

function defaultWsUrl(path: string): string {
  if (/^wss?:\/\//i.test(path)) return path;
  if (/^https?:\/\//i.test(path)) return path.replace(/^http/i, 'ws');
  if (typeof location === 'undefined') return path;
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${location.host}${path.startsWith('/') ? path : `/${path}`}`;
}

function concatFrames(frames: Float32Array[]): Float32Array {
  let total = 0;
  for (const f of frames) total += f.length;
  const out = new Float32Array(total);
  let offset = 0;
  for (const f of frames) {
    out.set(f, offset);
    offset += f.length;
  }
  return out;
}

export function createMicCapture(options: MicCaptureOptions = {}): MicCapture {
  const cfg: VadConfig = { ...DEFAULT_VAD_CONFIG, ...(options.vad ?? {}) };
  const doFetch = options.fetch ?? globalThis.fetch;
  const vadPath = options.vadEndpoint ?? '/vad';
  const asrPath = options.asrEndpoint ?? '/asr';
  const resolveWsUrl = options.resolveWsUrl ?? defaultWsUrl;

  const frameMs = (cfg.frameSize / cfg.sampleRate) * 1000;
  const prerollFrames = Math.max(1, Math.ceil(cfg.prerollMs / frameMs));
  const silenceFrames = Math.max(1, Math.ceil(cfg.silenceMs / frameMs));
  const minSpeechFrames = Math.max(1, Math.ceil(cfg.minSpeechMs / frameMs));
  const fallbackFrames =
    cfg.fallbackSegmentMs > 0 ? Math.max(1, Math.ceil(cfg.fallbackSegmentMs / frameMs)) : 0;

  let state: MicState = 'idle';
  let running = false;
  let ctx: AudioContext | null = null;
  let stream: MediaStream | null = null;
  let scriptNode: ScriptProcessorNode | null = null;
  let workletNode: AudioWorkletNode | null = null;
  let sourceNode: MediaStreamAudioSourceNode | null = null;
  let ws: WebSocket | null = null;
  let useVad = true;
  let vadOpen = false;
  let vadConnState: VadConnectionState = 'unavailable';

  let leftover = new Float32Array(0);
  let preBuffer: Float32Array[] = [];
  let uploadFrames: Float32Array[] = [];
  let inSpeech = false;
  let noVoiceFrames = 0;
  let speechFrames = 0;
  let fallbackFramesInSegment = 0;
  let endTimer: ReturnType<typeof setTimeout> | null = null;

  let pttActive = false;
  let pttOwnedMic = false;
  let pttFrames = 0;
  let pttHits = 0;

  function setState(next: MicState): void {
    if (state === next) return;
    state = next;
    options.onStateChange?.(next);
  }

  function emitError(err: unknown): void {
    options.onError?.(toError(err));
  }

  function resetSpeech(): void {
    uploadFrames = [];
    inSpeech = false;
    noVoiceFrames = 0;
    speechFrames = 0;
    fallbackFramesInSegment = 0;
    if (endTimer !== null) {
      clearTimeout(endTimer);
      endTimer = null;
    }
  }

  async function uploadSegment(frames: Float32Array[]): Promise<void> {
    if (!doFetch) {
      emitError(new Error('当前环境没有 fetch，无法提交 ASR'));
      return;
    }
    setState('recognizing');
    try {
      const wav = encodeWav(concatFrames(frames), cfg.sampleRate);
      const body = new FormData();
      body.append('file', wav, 'chunk.wav');
      const res = await doFetch(asrPath, { method: 'POST', body });
      const raw = await res.text();
      let payload: { status?: string; text?: string; message?: string } | null = null;
      try {
        payload = raw ? JSON.parse(raw) : null;
      } catch {
        payload = null;
      }
      if (!res.ok) {
        emitError(new Error(`ASR ${res.status}${raw ? ` ${raw.slice(0, 200)}` : ''}`));
        return;
      }
      if (payload?.status === 'error') {
        emitError(new Error(payload.message || 'ASR 服务错误'));
        return;
      }
      const text = String(payload?.text ?? '').trim();
      if (text) options.onUserText?.(text);
    } catch (err) {
      emitError(err);
    } finally {
      setState(running ? 'listening' : 'idle');
    }
  }

  function finalizeSpeech(probability: number, ignored: boolean): void {
    const frames = uploadFrames;
    const spokenEnough = speechFrames >= minSpeechFrames;
    resetSpeech();
    options.onSpeechEnd?.({ probability, frames: frames.length });
    if (ignored || !spokenEnough || frames.length === 0) {
      setState(running ? 'listening' : 'idle');
      return;
    }
    void uploadSegment(frames);
  }

  function startSpeech(): void {
    inSpeech = true;
    speechFrames = 1;
    uploadFrames = preBuffer.slice();
    preBuffer = [];
    setState('speech');
    options.onSpeechStart?.();
  }

  function handleVadResult(probability: number, isSpeech: boolean): void {
    options.onProbability?.(probability, isSpeech);
    if (!running) return;
    if (pttActive) {
      pttFrames += 1;
      if (isSpeech) pttHits += 1;
      return;
    }
    if (isSpeech) {
      noVoiceFrames = 0;
      speechFrames += 1;
      if (!inSpeech) startSpeech();
      if (endTimer !== null) {
        clearTimeout(endTimer);
        endTimer = null;
      }
      return;
    }
    noVoiceFrames += 1;
    if (inSpeech && noVoiceFrames >= silenceFrames && endTimer === null) {
      endTimer = setTimeout(() => {
        endTimer = null;
        finalizeSpeech(probability, false);
      }, cfg.endDebounceMs);
    }
  }

  // 语音开始时把 pre-roll 帧（不含当前帧）作为开头
  function takePreroll(): Float32Array[] {
    const frames = preBuffer.length > 1 ? preBuffer.slice(0, -1) : [];
    preBuffer = [];
    return frames;
  }

  function handleFrame(frame: Float32Array): void {
    if (!running) return;
    if (useVad && vadOpen && ws && ws.readyState === 1) {
      try {
        ws.send(frame.buffer.slice(frame.byteOffset, frame.byteOffset + frame.byteLength));
      } catch (err) {
        emitError(err);
      }
    }
    preBuffer.push(frame.slice(0));
    if (preBuffer.length > prerollFrames) preBuffer.shift();

    if (pttActive) {
      if (!inSpeech) {
        inSpeech = true;
        speechFrames = 1;
        uploadFrames = takePreroll();
      }
      uploadFrames.push(frame.slice(0));
      speechFrames += 1;
      return;
    }
    if (useVad) {
      if (inSpeech) uploadFrames.push(frame.slice(0));
      return;
    }
    // 降级：只有显式配置了 fallbackSegmentMs 才定时分段；默认与 Faust 一样只靠 VAD / PTT。
    if (fallbackFrames <= 0) return;
    if (!inSpeech) {
      inSpeech = true;
      speechFrames = 1;
      uploadFrames = takePreroll();
      setState('speech');
      options.onSpeechStart?.();
    }
    uploadFrames.push(frame.slice(0));
    speechFrames += 1;
    fallbackFramesInSegment += 1;
    if (fallbackFramesInSegment >= fallbackFrames) finalizeSpeech(0, false);
  }

  function handleSamples(samples: Float32Array, srcRate: number): void {
    const resampled = resampleFloat32(samples, srcRate, cfg.sampleRate);
    let combined: Float32Array;
    if (leftover.length > 0) {
      combined = new Float32Array(leftover.length + resampled.length);
      combined.set(leftover, 0);
      combined.set(resampled, leftover.length);
    } else {
      combined = resampled;
    }
    let offset = 0;
    while (combined.length - offset >= cfg.frameSize) {
      handleFrame(combined.subarray(offset, offset + cfg.frameSize));
      offset += cfg.frameSize;
    }
    const rest = combined.subarray(offset);
    leftover = new Float32Array(rest.length);
    leftover.set(rest);
  }

  function setVadState(next: VadConnectionState): void {
    if (vadConnState === next) return;
    vadConnState = next;
    options.onVadState?.(next);
  }

  function degradeVad(): void {
    if (!useVad) return;
    useVad = false;
    vadOpen = false;
    setVadState('unavailable');
    resetSpeech();
    setState(running ? 'listening' : 'idle');
  }

  function openVadSocket(): void {
    if (!options.wsFactory && typeof WebSocket === 'undefined') {
      useVad = false;
      setVadState('unavailable');
      return;
    }
    setVadState('connecting');
    try {
      const factory = options.wsFactory ?? ((url: string) => new WebSocket(url));
      ws = factory(resolveWsUrl(vadPath));
      ws.binaryType = 'arraybuffer';
      ws.onopen = () => {
        vadOpen = true;
        useVad = true;
        setVadState('ready');
      };
      ws.onmessage = (ev: MessageEvent) => {
        try {
          const raw =
            typeof ev.data === 'string'
              ? ev.data
              : new TextDecoder().decode(ev.data as ArrayBuffer);
          const msg = JSON.parse(raw) as {
            probability?: number;
            is_speech?: boolean;
            error?: unknown;
          };
          if (msg && 'error' in msg) {
            // Faust：连接保持，后端按退避重试；这里不降级/不关麦，只标记不可用。
            setVadState('unavailable');
            return;
          }
          setVadState('ready');
          const probability =
            typeof msg?.probability !== 'undefined'
              ? Number(msg.probability) || 0
              : msg?.is_speech
                ? 1
                : 0;
          const isSpeech =
            typeof msg?.is_speech === 'boolean'
              ? msg.is_speech
              : probability > cfg.threshold;
          handleVadResult(probability, isSpeech);
        } catch (err) {
          emitError(err);
        }
      };
      ws.onerror = () => degradeVad();
      ws.onclose = () => degradeVad();
    } catch (err) {
      emitError(err);
      useVad = false;
      setVadState('unavailable');
    }
  }

  async function setupCapture(): Promise<void> {
    const audioCtx = ctx;
    const mediaStream = stream;
    if (!audioCtx) throw new Error('AudioContext 未初始化');
    if (!mediaStream) throw new Error('麦克风流未初始化');
    sourceNode = audioCtx.createMediaStreamSource(mediaStream);
    const connectProcessor = (): void => {
      const node = audioCtx.createScriptProcessor(SCRIPT_BUFFER_SIZE, 1, 1);
      node.onaudioprocess = (ev: AudioProcessingEvent) => {
        const input = ev.inputBuffer.getChannelData(0);
        handleSamples(input, audioCtx.sampleRate);
      };
      sourceNode?.connect(node);
      node.connect(audioCtx.destination);
      scriptNode = node;
    };
    const worklet = audioCtx.audioWorklet;
    if (
      worklet &&
      typeof worklet.addModule === 'function' &&
      typeof AudioWorkletNode !== 'undefined'
    ) {
      try {
        const url = URL.createObjectURL(new Blob([WORKLET_SOURCE], { type: 'text/javascript' }));
        await worklet.addModule(url);
        URL.revokeObjectURL(url);
        const node = new AudioWorkletNode(audioCtx, WORKLET_NAME);
        node.port.onmessage = (ev: MessageEvent) => {
          handleSamples(ev.data as Float32Array, audioCtx.sampleRate);
        };
        sourceNode.connect(node);
        node.connect(audioCtx.destination);
        workletNode = node;
        return;
      } catch {
        // AudioWorklet 不可用：退回 ScriptProcessor
      }
    }
    connectProcessor();
  }

  function cleanup(): void {
    if (ws) {
      try {
        ws.close();
      } catch {
        /* 已关闭 */
      }
      ws = null;
    }
    vadOpen = false;
    if (scriptNode) {
      try {
        scriptNode.disconnect();
        scriptNode.onaudioprocess = null;
      } catch {
        /* 忽略 */
      }
      scriptNode = null;
    }
    if (workletNode) {
      try {
        workletNode.disconnect();
        workletNode.port.onmessage = null;
      } catch {
        /* 忽略 */
      }
      workletNode = null;
    }
    if (sourceNode) {
      try {
        sourceNode.disconnect();
      } catch {
        /* 忽略 */
      }
      sourceNode = null;
    }
    if (ctx) {
      try {
        void ctx.close();
      } catch {
        /* 忽略 */
      }
      ctx = null;
    }
    if (stream) {
      for (const track of stream.getTracks()) {
        try {
          track.stop();
        } catch {
          /* 忽略 */
        }
      }
      stream = null;
    }
    leftover = new Float32Array(0);
    preBuffer = [];
    useVad = true;
    pttActive = false;
    pttFrames = 0;
    pttHits = 0;
  }

  async function start(): Promise<void> {
    if (running) return;
    const mediaDevices = options.mediaDevices ?? defaultMediaDevices();
    const factory = options.audioContextFactory ?? defaultContextFactory;
    running = true;
    try {
      stream = await mediaDevices.getUserMedia({ audio: true });
      ctx = factory();
      await setupCapture();
      resetSpeech();
      openVadSocket();
      setState(pttActive ? 'speech' : 'listening');
    } catch (err) {
      running = false;
      emitError(err);
      cleanup();
      setState('idle');
      throw toError(err);
    }
  }

  function stop(): void {
    if (!running) {
      cleanup();
      setState('idle');
      return;
    }
    running = false;
    const frames = uploadFrames;
    resetSpeech();
    options.onSpeechEnd?.({ probability: 0, frames: frames.length });
    cleanup();
    setState('idle');
    if (frames.length > 0) void uploadSegment(frames);
  }

  function pushToTalk(active: boolean): void {
    if (active) {
      if (pttActive) return;
      pttActive = true;
      pttFrames = 0;
      pttHits = 0;
      inSpeech = true;
      speechFrames = Math.max(speechFrames, 1);
      uploadFrames = preBuffer.slice();
      preBuffer = [];
      setState('speech');
      options.onSpeechStart?.();
      if (!running) {
        pttOwnedMic = true;
        void start().catch(() => {
          pttActive = false;
          pttOwnedMic = false;
        });
      } else {
        pttOwnedMic = false;
      }
      return;
    }
    if (!pttActive) return;
    pttActive = false;
    const noSpeech = pttFrames > 0 && pttHits / pttFrames < PTT_SILENCE_HIT_RATIO;
    pttFrames = 0;
    pttHits = 0;
    finalizeSpeech(1, noSpeech);
    if (pttOwnedMic) {
      pttOwnedMic = false;
      stop();
    }
  }

  return {
    start,
    stop,
    pushToTalk,
    get state() {
      return state;
    },
    get active() {
      return running;
    },
  };
}
