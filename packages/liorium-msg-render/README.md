# liorium-msg-render

条目渲染内核：Markdown / 代码块复制 / mermaid 占位，以及结果气泡的条目 HTML
与就地补丁（从 Faust `bubble-utils.js` 移植）。**不提供 Vue 组件**；气泡外壳、
输入栏、快捷栏在 `liorium-chat-ui`。

```bash
npm i liorium-msg-render
```

```ts
import {
  renderEntriesHtml,
  renderEntryHtml,
  patchEntryNode,
  entryKey,
  entryHash,
  renderMarkdown,
  hydrateMermaid,
  type MessageEntry,
} from 'liorium-msg-render'
import 'liorium-msg-render/style.css'
```

## 条目 schema

```ts
type EntryType = 'text' | 'md' | 'reasoning' | 'tool' | 'compact' | 'error'

interface MessageEntry {
  id: string                    // 逻辑消息 id
  role: 'user' | 'assistant' | 'system' | 'tool' | string
  type: EntryType
  text?: string                 // text / md / reasoning / compact / error 的正文
  meta?: EntryMeta              // 工具与压缩字段，其余键由宿主自定义
  ts?: number | string
  pending?: boolean             // 流式中；压缩卡片用它区分「进行中/已完成」
}
```

`tool` 卡片字段：`meta.tool_name` / `meta.args` / `meta.output` / `meta.call_id` /
`meta.status`（`running` / `ok` / `error`）；`compact` 用 `meta.ok=false` 表示失败。

## API

| 函数 | 说明 |
| --- | --- |
| `renderEntryHtml(source, entry, index, reasoningIndex?, compactIndex?)` | 单条 HTML；空 text 返回 `''` |
| `renderEntriesHtml(source, entries)` | 全部条目拼接（跳过空条目） |
| `patchEntryNode(node, source, entry, index, reasoningIndex?, compactIndex?)` | 就地更新；返回 `false` 表示要重建节点 |
| `entryKey(source, entry, index)` | 节点复用键（tool 用 `call_id`，其余按下标） |
| `entryHash(entry, source)` | 内容指纹（不含 `<details>` 的 open 状态） |
| `renderMarkdown(text)` | marked + DOMPurify |
| `hydrateMermaid(root, renderer)` | 对 `[data-lr-mermaid]` 调用宿主钩子，每节点一次 |

`source` 是 `'user' | 'ai' | 'error'`：`user` 给文本加 `用户：` 前缀，配色由宿主承担。

增量约定：同一轮内条目顺序稳定；内容变化时替换条目对象并重新 `patchEntryNode`
（`<details>` 的展开状态会保留）。结构变了（例如 `md` → `reasoning`）时函数返回
`false`，宿主重建即可。

## mermaid 钩子

mermaid 不在依赖里：

```ts
import mermaid from 'mermaid'

await hydrateMermaid(root, async (source, container) => {
  const { svg } = await mermaid.render(`m-${Date.now()}`, source)
  container.innerHTML = svg
})
```

## 样式

本包的 `style.css` 只覆盖自己的标记（`[data-lr-code]`、`.lr-code__copy`、
`[data-lr-mermaid]`）。Markdown 排版、气泡配色与折叠卡片由宿主样式负责
（参考 `liorium-chat-ui/style.css`）。
