import { describe, expect, it } from 'vitest'
import type { MessageEntry } from '../src/types'
import { stableStringify } from '../src/types'
import { hydrateMermaid, renderMarkdown, summarizeToolArgs } from '../src/render'
import {
  entryHash,
  entryKey,
  formatBubbleText,
  patchEntryNode,
  renderEntriesHtml,
  renderEntryHtml,
  summarizeToolCall,
} from '../src/bubble'

function entry(overrides: Partial<MessageEntry> = {}): MessageEntry {
  return { id: 'e1', role: 'assistant', type: 'text', text: '', ...overrides }
}

function node(html: string): HTMLElement {
  const holder = document.createElement('div')
  holder.innerHTML = html
  return holder
}

describe('stableStringify', () => {
  it('忽略键顺序并处理循环引用', () => {
    expect(stableStringify({ b: 1, a: 2 })).toBe(stableStringify({ a: 2, b: 1 }))
    const cyclic: Record<string, unknown> = {}
    cyclic.self = cyclic
    expect(() => stableStringify(cyclic)).not.toThrow()
  })
})

describe('renderMarkdown', () => {
  it('渲染 Markdown 与代码复制按钮', () => {
    const html = renderMarkdown('**粗体**\n\n```ts\nconst a = 1\n```')
    expect(html).toContain('<strong>粗体</strong>')
    expect(html).toContain('data-lr-copy')
    expect(html).toContain('language-ts')
  })

  it('清理脚本与事件属性', () => {
    const html = renderMarkdown('<img src=x onerror="alert(1)"><script>x</script>ok')
    expect(html).not.toContain('onerror')
    expect(html).not.toContain('<script')
    expect(html).toContain('ok')
  })
})

describe('summarizeToolArgs / summarizeToolCall', () => {
  it('工具参数压成一行摘要', () => {
    expect(summarizeToolArgs({ a: 1, b: 2 })).toBe('{"a":1,"b":2}')
    expect(summarizeToolArgs('x'.repeat(10), 5)).toBe('xxxx…')
  })

  it('常见工具用中文措辞（Faust 同款）', () => {
    expect(summarizeToolCall('read', { uri: 'a.md' })).toBe('读取文件: a.md')
    expect(summarizeToolCall('execute', { code: 'ls' })).toBe('执行命令: ls')
    expect(summarizeToolCall('custom', { a: 1, b: 2, c: 3 })).toBe(
      '工具调用:custom:a=1, b=2',
    )
  })
})

describe('formatBubbleText', () => {
  it('用户消息加前缀，错误原文直出', () => {
    expect(formatBubbleText('user', ' 你好 ')).toBe('用户：你好')
    expect(formatBubbleText('error', 'boom')).toBe('boom')
    expect(formatBubbleText('ai', '')).toBe('')
  })
})

describe('entryKey / entryHash', () => {
  it('tool 用 call_id，其余按下标', () => {
    expect(entryKey('ai', entry({ type: 'text' }), 3)).toBe('text:3')
    expect(
      entryKey('ai', entry({ type: 'tool', meta: { call_id: 'c9' } }), 0),
    ).toBe('tool:c9')
    expect(entryKey('ai', entry({ type: 'tool' }), 2)).toBe('tool:u2')
  })

  it('hash 感知内容与状态变化', () => {
    const base = entry({ type: 'md', text: 'a' })
    expect(entryHash(base, 'ai')).toBe(entryHash({ ...base }, 'ai'))
    expect(entryHash(base, 'ai')).not.toBe(entryHash({ ...base, text: 'b' }, 'ai'))
    const tool = entry({
      type: 'tool',
      meta: { call_id: 'c', status: 'running', output: '' },
    })
    expect(entryHash(tool, 'ai')).not.toBe(
      entryHash({ ...tool, meta: { ...tool.meta, status: 'ok' } }, 'ai'),
    )
  })
})

describe('renderEntryHtml', () => {
  it('text：转义并加角色前缀', () => {
    const html = renderEntryHtml('user', entry({ text: 'a < b & c' }), 0)
    expect(html).toContain('class="result-bubble-main"')
    expect(html).toContain('用户：a &lt; b &amp; c')
  })

  it('md：输出 Markdown 到 md-block', () => {
    const html = renderEntryHtml('ai', entry({ type: 'md', text: '**粗**' }), 0)
    expect(html).toContain('class="result-bubble-main md-block"')
    expect(html).toContain('<strong>粗</strong>')
  })

  it('reasoning：折叠卡片与字数', () => {
    const html = renderEntryHtml('ai', entry({ type: 'reasoning', text: '想想' }), 2, 0)
    expect(html).toContain('data-r="0"')
    expect(html).toContain('思考:2字')
    expect(html).toContain('thinking-content')
  })

  it('compact：进行中 / 已完成 / 失败三态', () => {
    const running = renderEntryHtml(
      'ai',
      entry({ type: 'compact', text: '压缩中', pending: true }),
      0,
      0,
      0,
    )
    expect(running).toContain('进行中')
    expect(running).toContain('compact-status')
    const done = renderEntryHtml(
      'ai',
      entry({ type: 'compact', text: '**摘要**', meta: { ok: true } }),
      0,
      0,
      0,
    )
    expect(done).toContain('已完成')
    expect(done).toContain('<strong>摘要</strong>')
    const failed = renderEntryHtml(
      'ai',
      entry({ type: 'compact', text: '坏了', meta: { ok: false } }),
      0,
      0,
      0,
    )
    expect(failed).toContain('失败')
    expect(failed).toContain('compact-status-error')
  })

  it('tool：参数/输出/状态都在卡片里', () => {
    const html = renderEntryHtml(
      'ai',
      entry({
        type: 'tool',
        meta: { call_id: 'c1', tool_name: 'read', args: { uri: 'a.md' }, output: 'ok', status: 'ok' },
      }),
      0,
    )
    expect(html).toContain('data-call-id="c1"')
    expect(html).toContain('读取文件: a.md')
    expect(html).toContain('完成')
    expect(html).toContain('thinking-pre')
  })

  it('空 text 条目返回空串', () => {
    expect(renderEntryHtml('ai', entry({ text: '' }), 0)).toBe('')
  })
})

describe('renderEntriesHtml', () => {
  it('跳过空文本并保持 reasoning/compact 序号', () => {
    const html = renderEntriesHtml('ai', [
      entry({ type: 'text', text: '' }),
      entry({ type: 'reasoning', text: 'a' }),
      entry({ type: 'reasoning', text: 'b' }),
      entry({ type: 'compact', text: 'c', meta: { ok: true } }),
    ])
    expect(html).toContain('data-r="0"')
    expect(html).toContain('data-r="1"')
    expect(html).toContain('data-c="0"')
  })
})

describe('patchEntryNode', () => {
  it('reasoning：更新正文与字数', () => {
    const holder = node(renderEntryHtml('ai', entry({ type: 'reasoning', text: 'a' }), 0, 0))
    const target = holder.firstElementChild as HTMLElement
    expect(
      patchEntryNode(target, 'ai', entry({ type: 'reasoning', text: 'abc' }), 0, 0),
    ).toBe(true)
    expect(target.querySelector('.thinking-content')?.textContent).toBe('abc')
    expect(target.querySelector('.thinking-word-count')?.textContent).toBe('思考:3字')
  })

  it('tool：状态与输出就地更新', () => {
    const initial = entry({
      type: 'tool',
      meta: { call_id: 'c1', tool_name: 'read', args: { uri: 'a' }, output: '', status: 'running' },
    })
    const holder = node(renderEntryHtml('ai', initial, 0))
    const target = holder.firstElementChild as HTMLElement
    const updated = entry({ ...initial, meta: { ...initial.meta, status: 'ok', output: 'done' } })
    expect(patchEntryNode(target, 'ai', updated, 0)).toBe(true)
    const pres = target.querySelectorAll('.thinking-pre')
    expect(target.querySelector('.thinking-status')?.textContent).toBe('完成')
    expect(pres[1]?.textContent).toBe('done')
  })

  it('形态不符时返回 false 交给调用方重建', () => {
    const holder = node(renderEntryHtml('ai', entry({ type: 'md', text: 'a' }), 0))
    const target = holder.firstElementChild as HTMLElement
    expect(patchEntryNode(target, 'ai', entry({ type: 'reasoning', text: 'a' }), 0)).toBe(false)
  })
})

describe('hydrateMermaid', () => {
  it('每个节点只水合一次', async () => {
    const holder = document.createElement('div')
    holder.innerHTML =
      '<div data-lr-mermaid><code>graph TD; A-->B</code></div>' +
      '<div data-lr-mermaid><code>graph TD; C-->D</code></div>'
    const seen: string[] = []
    await hydrateMermaid(holder, (source) => {
      seen.push(source)
    })
    await hydrateMermaid(holder, (source) => {
      seen.push(source)
    })
    expect(seen).toHaveLength(2)
  })
})
