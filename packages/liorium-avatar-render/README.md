# liorium-avatar-render

Live2D 舞台与表演层：PIXI 渲染、soullink 引擎驱动、覆盖仲裁（**agent > 交互脉冲 > 引擎**）、
手势分级、口型注入，以及 Vue 3 组件。

- 框架无关控制器 `createAvatarStage()` + 可选 Vue 组件 `AvatarStage`。
- 覆盖仲裁与交互分级是纯计算层，无 DOM 依赖，可直接在 Node / vitest 里驱动。
- **不包含** Cubism Core、不含模型文件；两者都由宿主提供（见下）。

```bash
npm i liorium-avatar-render
```

## 两个入口

| 入口 | 说明 | 体积（本仓库构建） |
|---|---|---|
| `liorium-avatar-render` | 自包含 ESM 单文件：`pixi.js`、`pixi-live2d-display`、`@soullink-emotion/*` 全部打进包 | ~1.4 MB |
| `liorium-avatar-render/peer` | 同上导出面，但上述依赖全部 external，供已经装有这些库的宿主复用实例，避免重复打包 | ~56 KB |

`vue` 在两种形态里都是 **peer dependency**（可选），只有使用 `AvatarStage` 组件时才需要。
`peer` 与主入口由同一份 `src/index.ts` 构建，导出名字完全一致。

```ts
// 自包含
import { AvatarStage, createAvatarStage } from 'liorium-avatar-render'

// 宿主已有 pixi / soullink 实例
import { AvatarStage, createAvatarStage } from 'liorium-avatar-render/peer'

// 组件样式（容器自适应 + 触摸手势）
import 'liorium-avatar-render/style.css'
```

## 快速使用

### Vue 组件

```vue
<script setup lang="ts">
import { AvatarStage, WebSocketTransport } from 'liorium-avatar-render'
import 'liorium-avatar-render/style.css'

const transport = new WebSocketTransport('/ws/avatar')
</script>

<template>
  <div class="stage-slot">
    <AvatarStage
      :transport="transport"
      model-url="/models/hiyori/hiyori.model3.json"
      @ready="onReady"
      @capabilities="onCapabilities"
      @interaction="onInteraction"
      @error="onError"
      @model-changed="onModelChanged"
    />
  </div>
</template>

<style scoped>
.stage-slot { width: 100%; height: 100%; }
</style>
```

组件在 `onMounted` 后才创建舞台/PIXI（SSR 安全），`onBeforeUnmount` 自动 `dispose()`；
容器跟随父元素尺寸（父元素必须有明确宽高）。

### 框架无关

```ts
import { createAvatarStage } from 'liorium-avatar-render'

const stage = createAvatarStage({
  transport: new WebSocketTransport('/ws/avatar'),
  modelUrl: '/models/hiyori/hiyori.model3.json',
  viewTransform: { scale: 1, offsetY: 0 },
})

stage.on('error', ({ message }) => console.error(message))
await stage.mount(document.querySelector('#stage')!)
stage.setSpeaking(true)
stage.attachAudio(audioAnalyser) // 口型；没有 analyser 时合成口型

// 流式文本里的动作 cue
const visible = stage.pushText('你好<{Wave}>，今天<{EXPRESSION:Happy}>也很开心')

// 释放
stage.dispose()
```

## Cubism Core（许可与加载）

Cubism Core **不在本包内分发**，也不允许随包再分发。默认从官方 CDN 加载：

```
https://cubism.live2d.com/sdk-web/cubismcore/live2dcubismcore.min.js
```

- 可用 `cubismCoreUrl`（组件同名 prop）指向宿主自托管的 core 脚本。
- 加载失败会给出带 URL 与原因的明确错误，**不会**静默换源或退回其它实现。
- 加载发生在真正加载模型之前（`loadCubismCore()`），可以在页面上延后注入。

**模型文件同样不随包分发。** 需要遵循 Live2D 的模型许可自行提供
`*.model3.json` 及其资源；`modelUrl` 指向模型定义文件即可。

## `AvatarAdapter`

Live2D 是当前唯一内置实现（`Live2DAdapter`），接口为 VRM / 图片模型保留扩展位。
所有方法都必须容忍“尚未加载模型”（返回 `false` / 空操作），不得抛异常。

```ts
interface AvatarAdapter {
  readonly kind: 'live2d' | 'vrm' | 'images' | 'unknown'
  mount(container: HTMLElement): Promise<void>
  unmount(): void
  loadModel(url: string, options?: { profileUrl?: string }): Promise<void>
  setEmotion(name: string, intensity: number): boolean
  setExpression(name: string, holdMs: number): boolean
  playMotion(group: string, index: number, holdMs: number): boolean
  setParameters(facs: Record<string, number>, holdMs: number): boolean
  clear(scope: 'all' | 'facs' | 'native'): void
  getCapabilities(): AvatarCapabilities
  attachAudio(source: HTMLMediaElement | AudioNode | AnalyserNode | null): void
  setSpeaking(active: boolean): void
  setViewTransform(scale: number, offsetX: number, offsetY: number): void
  dispose(): void
}
```

可选扩展接口：

- `FrameDrivenAdapter.applyEngineFrame({ params, native })`：每帧接收引擎参数（Live2D 用）。
- `ProfileAwareAdapter.setProfile(profile, source)`：接收 soullink profile（FACS → 参数映射）。

`AvatarCapabilities`：`{ model_type, model_path, emotions, expressions, motions, facs_keys,
profile_source, at }`；模型加载成功后通过 `transport` 上报，并可由
`avatar.request_capabilities` 触发重报。

## `createAvatarStage` 选项

| 选项 | 类型 | 说明 |
|---|---|---|
| `adapter` | `AvatarAdapter` | 自定义适配器；默认 `new Live2DAdapter()`（构造不碰 DOM） |
| `transport` | `AvatarTransport \| null` | 建好即挂上；也可后调 `setTransport()` |
| `modelUrl` | `string` | `mount()` 成功后自动加载 |
| `cubismCoreUrl` | `string` | Cubism Core 地址，默认官方 CDN |
| `profileUrl` | `string` | 显式 profile；默认先找同目录 `soullink.profile.json`（profile-generator 约定），再找 `<model>.soullink-profile.json` |
| `viewTransform` | `{ scale?, offsetX?, offsetY? }` | 模型视图变换 |
| `profile` | `ModelProfile \| null` | 宿主预生成的 profile（优先于同目录文件） |
| `motionStyle` / `personality` / `seed` | soullink 选项 | 表演风格与随机种子 |
| `fetch` | `typeof fetch` | 注入 fetch（测试 / 非浏览器） |
| `now` / `requestFrame` / `cancelFrame` | 函数 | 注入时钟与帧调度（测试） |
| `logger` | `Pick<Console, 'warn' \| 'info'>` | 警告输出 |

返回的 `AvatarStage`：`mount` / `unmount` / `loadModel` / `setTransport` / `attachAudio` /
`setSpeaking` / `setViewTransform` / `playMotionByName` / `triggerExpression` / `pushText` /
`applyText` / `applyCommand` / `getCapabilities` / `isReady` / `on` / `dispose`。

## 事件

| 事件 | payload | 触发时机 |
|---|---|---|
| `ready` | `{ modelUrl, capabilities }` | 模型加载成功、能力已上报 |
| `capabilities` | `AvatarCapabilities` | 加载完成、收到 `avatar.request_capabilities` |
| `interaction` | `AvatarInteraction` | 手势分级产出（tap / multi_tap / long_press / stroke / hover） |
| `error` | `{ message, cause? }` | 加载失败、未挂载就加载、URL 为空等（`message` 可直接展示） |
| `model-changed` | `{ modelUrl, capabilities }` | 切换到新模型后（先于 `ready`） |

Vue 组件用同名 `@event` 透传（`@model-changed` 对应 `model-changed`）。
组件还 `expose` 了 `getStage()` / `loadModel()` / `applyCommand()` / `getCapabilities()`。

| 组件 prop | 说明 |
|---|---|
| `transport` | `AvatarTransport \| null` |
| `modelUrl` | 模型 URL；变化时重新加载 |
| `cubismCoreUrl` | Cubism Core 地址 |
| `profileUrl` | 显式 profile 地址 |
| `viewTransform` | `{ scale?, offsetX?, offsetY? }` |

## 命令

`stage.applyCommand(command, payload)`，或通过 transport 下发
`{ type: 'avatar.command', command, payload, id? }`（回 `avatar.command_result`）。

| 命令 | payload | 落地 |
|---|---|---|
| `AVATAR_EMOTION` | `{ emotion, intensity? }` | 有引擎时走 VAD 漂移；否则 `adapter.setEmotion` |
| `AVATAR_EXPRESSION` | `{ name, hold_ms? }` | `adapter.setExpression` |
| `AVATAR_MOTION` | `{ name, hold_ms? }` | `adapter.playMotion` |
| `AVATAR_FACS` | `{ facs, hold_ms? }` | `adapter.setParameters`（值夹到 `[-1,1]`） |
| `AVATAR_CLEAR` | `{ scope: 'all' \| 'facs' \| 'native' }` | `adapter.clear` |

`hold_ms` 统一夹取到 `0..30000`；缺省/非法值用 `DEFAULT_TOOL_HOLD_MS`（命令层 3000ms）。

动作 cue：流式文本里的 `<{Wave}>` / `<{EXPRESSION:Happy}>` 由 `pushText` / `applyText`
解析并触发；跨 chunk 不漏、同一 token 不重复。可见文本里的 token 会被移除。

## 交互分级与常量

`tier`：`tap` / `hover` 为 `light`，`multi_tap` / `long_press` / `stroke` 为 `heavy`。

| 常量 | 值 | 含义 |
|---|---|---|
| `TAP_MAX_MS` | 300 | tap 时长上限 |
| `TAP_MAX_MOVE_PX` | 6 | tap 累计路径上限（手抖容差） |
| `MULTI_TAP_WINDOW_MS` | 1500 | 连续点击窗口 |
| `MULTI_TAP_COUNT` | 3 | 升级为 multi_tap 的次数 |
| `LONG_PRESS_MS` | 800 | 长按时长阈值 |
| `STROKE_MIN_MS` | 250 | 抚摸最短时长 |
| `STROKE_MIN_PX` | 120 | 抚摸累计路径下限 |
| `STROKE_MIN_EXCURSION_PX` | 60 | 离按下点的最小偏移（区分原地抖动） |
| `STROKE_MIN_REVERSALS` | 2 | 主运动轴方向反转次数（单向拖动不算抚摸） |
| `STROKE_DIR_DEADBAND_PX` | 4 | 方向判定死区 |
| `MAX_PRESS_MS` | 30000 | 按住超过此值视为 up 丢失，按压作废 |
| `HOVER_MIN_DWELL_MS` | 600 | hover 驻留上报阈值 |
| `HOVER_COOLDOWN_MS` | 10000 | hover 冷却窗 |
| `TAP_PULSE_MS` | 600 | 交互脉冲保持时长 |
| `DEFAULT_TOOL_HOLD_MS` | 3000 | 命令缺省 hold |
| `VAD_APPLY_AMOUNT` / `VAD_DRIFT_AMOUNT` | 0.65 / 0.4 | 情绪 VAD 混合量 |
| `NATIVE_TOKEN_BASE` | 1e9 | agent 覆盖 token 起点（避开引擎的小整数 token） |

常量由 `PERFORMANCE_LIMITS` 导出；调参改这一处。

## 传输层

```ts
const ws = new WebSocketTransport('/ws/avatar', {
  reconnect: true,       // 非主动 close 自动重连（指数退避）
  minDelayMs: 500,
  maxDelayMs: 8000,
  factor: 2,
  hello: { type: 'hello', version: 1, client: 'web' },
})

const bridge = createCustomTransport({
  send: (message) => ipcRenderer.send('avatar', message),
  subscribe: (dispatch) => { ipcRenderer.on('avatar', (_e, m) => dispatch(m)); return () => ipcRenderer.off('avatar') },
})
```

自定义传输额外提供 `push(message)` / `notifyOpen()` / `notifyClose()` 供宿主投递入站消息与连接状态。

## 开发

```bash
npm run build      # vite 单文件构建 + d.ts + peer 子路径
npm test           # vitest（jsdom）
npm run typecheck  # vue-tsc --noEmit
```

构建期会对 `pixi-live2d-display/cubism4` 做两处精确字符串补丁（模式不匹配则构建失败）：

1. `_clippingManager` 空值保护（不使用剪裁遮罩的模型在 resize / 上下文重建时不崩）。
2. 单文件构建下 Cubism Core 的“模块求值期必须存在”检查改为延迟到 `loadCubismCore()`，
   避免宿主在注入 core 之前 import 包就抛错（Node ESM smoke 测试同理）。

独立脚本 / 原生宿主也可以只用 `createPerformanceLayer()` 驱动自己的适配器：

```ts
const layer = createPerformanceLayer({ adapter, now: () => performance.now() })
layer.requestNative({ expression: 'Happy', source: 'tool', holdMs: 2000 })
layer.onPointer('down', { t: 0 })
layer.onPointer('up', { t: 120 })
layer.tick(performance.now() / 1000)
```

## 许可

MIT（本包代码）。Cubism Core、Live2D 模型与 `pixi-live2d-display` 各自遵循其原始许可。
