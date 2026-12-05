# liorium-speech-web

浏览器语音交互：TTS 流式分块、并发合成、顺序播放；麦克风 → VAD → ASR；打断。
不含 Live2D/PIXI/聊天消息渲染，也不直接连聊天 WebSocket。

```bash
npm i liorium-speech-web
```

## 快速使用

```ts
import { createSpeechController } from 'liorium-speech-web';

const speech = createSpeechController({
  endpoints: { tts: '/tts', asr: '/asr', vad: '/vad' },
  lang: 'zh',
  chunkIdealTokens: 30,
  vad: { threshold: 0.5, silenceMs: 700, minSpeechMs: 250, prerollMs: 250 },
  onUserText: (text) => send({ type: 'user_message', text }),
  onAssistantDelta: (text) => messageList.append(text),
  onChunkStart: ({ motions }) => avatar.playMotions(motions),
  onAnalyser: (analyser) => avatar.attachAudio(analyser),
  onState: (state) => statusBar.set(state),
});

await speech.start(); // 打开麦克风/VAD
// 聊天 WS 收到 delta：
speech.feed(delta);
// 收到 done / interrupted / error：
await speech.endTurn();
// 用户打断：
speech.abort();
```

## API

| 导出 | 说明 |
|---|---|
| `createSpeechController(options)` | 总控：状态机、TTS 队列、播放器、麦克风/ASR |
| `useSpeech(options)` | Vue 生命周期包装（onMounted 启动、onUnmounted 释放） |
| `TtsSplitter` | `{ tokenLength, extractCompletedSentences, createChunker, demoSplit }`，与 faust 原实现逐行为准 |
| `createChunker(idealTokens)` | 流式分块：`feed(delta)` 返回块数组，`flush()` 收尾 |
| `createTtsQueue(options)` | delta → 分块 → 并发合成 → 按序播放 |
| `createAudioPlayer(options)` | WebAudio 播放 + `AnalyserNode` |
| `createMicCapture(options)` | 麦克风采集、VAD、ASR 提交、PTT |
| `stripMotionTokens` / `extractMotions` / `createMotionTokenExtractor` | `<{MotionName}>` / `<{EXPRESSION:Name}>` 解析 |

### `createSpeechController`

```ts
interface SpeechController {
  feed(delta: string): string; // 返回剥掉动作 token 后的可见文本
  endTurn(): Promise<void>;    // flush 分块器尾部，等全部播完
  abort(): void;               // 清空队列、停音频（默认继续监听）
  start(): Promise<void>;      // 打开麦克风/VAD
  stop(): void;                // 释放麦克风、清空队列
  pushToTalk(active: boolean): void;
  dispose(): void;
  readonly state: SpeechState;
  readonly analyser: AnalyserNode | null;
}
```

选项：`endpoints`、`lang`、`chunkIdealTokens`、`vad`、`mic`/`tts` 开关、
`abortStopsMic`（默认 `false`，打断后保持监听）、回调
`onUserText` / `onAssistantDelta` / `onChunkStart` / `onAnalyser` / `onState` /
`onVadProbability` / `onError`，以及测试注入点
`fetch` / `mediaDevices` / `wsFactory` / `audioContextFactory` / `resolveWsUrl`。

### 状态机

```
idle ──start()──► listening ──feed(delta)──► thinking ──首块开播──► speaking
  ▲                   ▲                          │                    │
  └──stop()/dispose()─┴────────endTurn()─────────┴────────────────────┘
```

- `idle`：未启动，或麦克风已释放。
- `listening`：麦克风/VAD 监听中（ASR 提交时内部短暂进入 `recognizing`）。
- `thinking`：已喂入 delta，等待/合成音频。
- `speaking`：有音频块正在播放。
- `abort()` 回落到 `listening`（麦克风仍在）或 `idle`。

### `useSpeech`

vue 是可选 peer，且**不在 import 期加载**（本包不静态 import vue）。
composable 默认从全局 `Vue`（CDN/全局构建）取 `onMounted`/`onUnmounted`；
打包场景二选一：

```ts
import { onMounted, onUnmounted } from 'vue';
import { useSpeech, setVueLifecycleHooks } from 'liorium-speech-web';

setVueLifecycleHooks({ onMounted, onUnmounted }); // 应用启动期一次
const speech = useSpeech({ autoStart: true });
```

或直接传 `useSpeech({ hooks: { onMounted, onUnmounted } })`。都取不到时退化为
setup 期立即 `start()`，卸载清理交给调用方的 `dispose()`。

## 端点契约（全部相对路径可配）

### `POST endpoints.tts`

请求 `Content-Type: application/json`，body `{ "text": string, "lang": string }`；
响应为音频二进制（`audio/wav` 等），非 2xx 视为该块失败。

### `POST endpoints.asr`

`multipart/form-data`，字段名 `file`，文件名 `chunk.wav`，内容为 16k 单声道 PCM16 WAV。
响应 JSON：`{ "status": "success", "text": "..." }`（也接受直接 `{ "text": "..." }`）；
`status: "error"` 或非 2xx 触发 `onError`。

### `WS endpoints.vad`

- 客户端发送二进制帧：小端 `Float32`，每帧 512 采样点（16k 下 32ms）。
- 服务端返回文本 JSON：`{ "probability": 0..1, "is_speech": bool }`。
- 连接失败/报错/关闭 → 降级为固定分段（`fallbackSegmentMs`，默认 5s）上传，
  语音段仍照常走 ASR。

## 分块与动作 cue

- `TtsSplitter` 按 token 权重（CJK/中文标点 1，其余 0.5）与 `idealTokens`（夹在
  10..100）在句末/逗号处切块；块长不超过 `2 × ideal`（无标点长串按硬切）。
  金样测试把 faust 的 `tts-splitter.js` 原样作为 fixture 比对文本与偏移。
- `<{MotionName}>` / `<{EXPRESSION:Name}>` 在送入分块器前剥离，按其在可见文本中的
  偏移归属到所在块，通过 `onChunkStart({ motions })` 透传。
- **分工**：本包只做 cue 透传，不触发任何动作；`liorium-avatar-render` 负责
  `playMotionByName` / 表情和口型。`onAnalyser` 也交给 avatar 的 `attachAudio`，
  本包不驱动模型。

## 顺序与失败语义

- 合成并发、播放严格按块序号：后块先合成完也要等前面的块播完。
- 单块合成/解码失败：跳过该块、回调 `onError(error, {index, text})`，后续块照常播放。
- `abort()`：清空待播队列、停止当前音频；未完成的合成结果被丢弃。
- 每次 `endTurn()` 都 flush 分块器尾部（无标点的收尾文本也会被朗读）。
