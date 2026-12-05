# liorium-chat-ui

Liorium live 页面的聊天 UI（Vue 3）：Chat-Composer、快捷控制栏、单浮动结果气泡、状态栏。
视觉与交互对齐 FaustBot（`#textChatBar` / `#modelQuickController` / `#asrBubble` /
`#statusDock`），只删掉 Electron 专有分支（路径制附件、窗口控制）。

```bash
npm i liorium-chat-ui vue liorium-msg-render
```

```ts
import 'liorium-chat-ui/style.css'
import { Composer, QuickBar, ResultBubble, StatusDock } from 'liorium-chat-ui'
```

## 组件

| 组件 | 责任 | 不负责 |
| --- | --- | --- |
| `Composer` | 多行自适应（6 行封顶）、附件 chip、提示三态、上下文 pill、`/` 补全键盘语义 | 上传、发消息、查询补全 |
| `QuickBar` | 按键渲染/active、模型子列表、整栏拖动、双击复位 | 动作语义、位置持久化 |
| `ResultBubble` | 条目增量渲染、`<details>` 展开保持、贴底跟随、拖动 | 回合归约、mermaid 实现 |
| `StatusDock` | 聊天/ASR/TTS/VAD 四项文案 | 状态采集 |

### Composer

```vue
<Composer
  :attachments="chips"
  :autocomplete="items"
  :usage="{ used: 12300, window: 128000 }"
  :sending="sending"
  :blocked="uploading > 0"
  tone="normal"
  hint="Enter 发送 · Shift+Enter 换行"
  :position="composerPosition"
  :scale="layoutScale"
  @submit="onSubmit"
  @pick-files="openFileDialog"
  @add-files="uploadFiles"
  @remove-attachment="removeChip"
  @query-commands="queryCommands"
  @clear-hint="tone = 'normal'"
/>
```

- `submit` 载荷是 `{ text, attachments }`；组件自己清空输入。
- 附件与补全项都由宿主维护（`AttachmentChip` / `AutocompleteItem`）。
- `tone="error"` 时 4s 后发 `clear-hint`，宿主把 `tone` 置回 `normal`。
- `blocked` 用于「还有附件在上传」：发送键 disabled，回车也不提交。
- 输入以 `/` 开头时发 `query-commands`（宿主 300ms 去抖后回填 `autocomplete`）。
- 补全下拉 Teleport 到 `body`，按锚点实际高度上下翻转并夹在视口内。
- `Enter`：无高亮时发送；输入已经是高亮的**无参命令**时直接发送；否则采纳补全。
  `Tab` 采纳；`Esc` 关闭。
- 给了 `position`（模型腰部的视口中心，`translate(-50%,-50%)`）就跟随模型；
  `scale` 对应 Faust 的 widget.scale（页面默认 1）；不给 position 则退回底部居中。
- 发送键/附件键的 SVG 与 Faust `index.html` 逐 path 一致（20×20、`.composer-icon`）。

### QuickBar

```vue
<QuickBar
  :items="[
    { name: 'asr.toggle', label: '语音识别', icon: 'mic', active: listening },
    { name: 'stop', label: '停止', icon: 'stop' },
    { name: 'motion.random', label: '随机动作', icon: 'motion' },
    { name: 'model.set', label: '模型', icon: 'model' },
    { name: 'ptt.down', label: '按住说话', icon: 'ptt', holdable: true },
  ]"
  :models="models"
  :current-model="model"
  :position="quickbarPosition"
  :scale="layoutScale"
  :visible="quickbarVisible"
  @activate="quick"
  @hold-start="pttDown"
  @hold-end="pttUp"
  @select-model="switchModel"
  @drag-end="p => (quickbarPosition = clamp(p))"
  @reset-position="resetQuickBar"
/>
```

`holdable` 键用 `pointerdown`/`pointerup`（`pointercancel` 也收尾）；宿主还要有
120s 兜底（PTT failsafe），见 live 页面。

`visible=false` 时整栏 `opacity:0` + 左移 10px（Faust 的「悬停模型才出现」），仍保留命中用于
悬停唤出。`position` 是面板中心，`scale` 以中心为原点（Faust `translate(-50%,-50%)`）。

### StatusDock

```vue
<StatusDock chat="online" asr="listening" tts="idle" :vad-ratio="0.42" />
```

四项顺序固定为「语音识别 / 聊天 / TTS / VAD」，文案与图标对齐 Faust；`vad-ratio` 为
`null` 时按 0% 渲染（Faust 的 VAD 项常驻）。

### ResultBubble

```vue
<ResultBubble
  :entries="entries"
  :source="source"
  :visible="visible"
  :position="bubblePosition"
  :render-mermaid="renderMermaid"
  @hide="visible = false"
  @drag-end="p => (bubblePosition = clamp(p))"
  @reset-position="resetBubble"
/>
```

`entries` 是 `liorium-msg-render` 的 `MessageEntry[]`，整轮替换即可；组件按
`entryKey`/`entryHash` 复用节点，展开状态保留。条目顺序由宿主决定：思考/工具/正文必须
按事件到达顺序分段追加，不能把所有正文合并到首条。`visible` 由宿主控制：页面在回合
`start` 先清空并隐藏，首个思考/正文/工具到达时显示；`×` 置 false。

滚动与 Faust 一致：仅当距离底部 ≤24px 时用 rAF 指数骑近（每帧 0.25、最小 1px、0.5px
吸附），程序化滚动有 120ms grace，避免自己的 scroll 事件把跟随动画判成用户上滚；
用户滚轮/触控/按键会立即取消跟随。展开/折叠思考卡时抵消布局位移，卡片保持原位。

## 位置与持久化

```ts
import { clampToViewport, createSessionStore } from 'liorium-chat-ui'

const store = createSessionStore(conversation)      // localStorage
const pos = store.readPoint('bubble') ?? defaultBubblePosition
store.writePoint('bubble', clampToViewport(pos, { width: 350, height: 240 }, viewport))
```

键名固定为 `liorium.avatar.<conversation>.<name>`，同一 Gateway 上多个 Agent 的
页面互不干扰。组件本身不写存储（宿主决定存储介质与时机）。

## 样式

`style.css` 会带上 `tokens.css`（`--faust-*` 令牌 + 两个径向光斑）。ID 刻意保留
Faust 原名（`#textChatBar` / `#modelQuickController` / `#asrBubble` / `#statusDock`），
因此**每个页面只挂一份实例**；需要换主题时覆盖 `--faust-*` 变量。

`ResultBubble` 的 Markdown / 折叠卡片样式也在本包内（`.md-block`、
`.thinking-*`、`.compact-*`）。
