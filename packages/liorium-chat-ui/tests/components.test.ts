import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { nextTick } from 'vue'
import type { MessageEntry } from 'liorium-msg-render'
import Composer from '../src/Composer.vue'
import QuickBar from '../src/QuickBar.vue'
import ResultBubble from '../src/ResultBubble.vue'
import StatusDock from '../src/StatusDock.vue'
import type { AttachmentChip, AutocompleteItem, QuickItem } from '../src/types'

const ATTACHMENTS: AttachmentChip[] = [
  { id: 'a1', name: '猫.png', kind: 'image', status: 'ready' },
  { id: 'a2', name: '说明.pdf', kind: 'file', status: 'uploading' },
]

/** 补全下拉 Teleport 到 body：每个测试后清掉，避免跨用例串 DOM。 */
afterEach(() => {
  document.body.innerHTML = ''
})

const COMMANDS: AutocompleteItem[] = [
  { name: '/help', usage: '/help', detail: '显示全部命令', insert_text: '/help ', kind: 'command' },
  {
    name: '/skill:demo',
    usage: '/skill:demo',
    detail: '技能',
    insert_text: '/skill:demo ',
    kind: 'skill',
  },
]

function entry(overrides: Partial<MessageEntry> = {}): MessageEntry {
  return { id: 'e', role: 'assistant', type: 'text', text: '', ...overrides }
}

describe('Composer', () => {
  beforeEach(() => {
    vi.useRealTimers()
  })

  it('按附件 prop 渲染 chip 并发出移除事件', async () => {
    const wrapper = mount(Composer, { props: { attachments: ATTACHMENTS } })
    const chips = wrapper.findAll('[data-testid="attachment-chip"]')
    expect(chips).toHaveLength(2)
    expect(chips[0]?.classes()).toContain('is-image')
    expect(chips[1]?.classes()).toContain('is-uploading')
    await chips[0]?.find('button').trigger('click')
    expect(wrapper.emitted('remove-attachment')?.[0]).toEqual(['a1'])
  })

  it('输入文本后发送键可用，提交清空并带附件', async () => {
    const wrapper = mount(Composer, { props: { attachments: ATTACHMENTS } })
    const input = wrapper.get('#textChatInput')
    expect(wrapper.get('#textChatSendBtn').attributes('disabled')).toBeDefined()
    await input.setValue('你好')
    expect(wrapper.get('#textChatSendBtn').attributes('disabled')).toBeUndefined()
    await wrapper.get('#textChatSendBtn').trigger('click')
    expect(wrapper.emitted('submit')?.[0]?.[0]).toMatchObject({
      text: '你好',
      attachments: ATTACHMENTS,
    })
    expect((input.element as HTMLTextAreaElement).value).toBe('')
  })

  it('上传中或发送中禁用发送', async () => {
    const wrapper = mount(Composer, {
      props: { blocked: true, attachments: ATTACHMENTS },
    })
    await wrapper.get('#textChatInput').setValue('x')
    expect(wrapper.get('#textChatSendBtn').attributes('disabled')).toBeDefined()
    await wrapper.setProps({ blocked: false, sending: true })
    expect(wrapper.get('#textChatSendBtn').attributes('disabled')).toBeDefined()
    expect(wrapper.classes()).toContain('is-sending')
    expect(wrapper.get('#textChatHint').text()).toBe('发送中…')
  })

  it('回车发送、Shift+Enter 不发送', async () => {
    const wrapper = mount(Composer)
    const input = wrapper.get('#textChatInput')
    await input.setValue('line')
    await input.trigger('keydown', { key: 'Enter', shiftKey: true })
    expect(wrapper.emitted('submit')).toBeUndefined()
    await input.trigger('keydown', { key: 'Enter' })
    expect(wrapper.emitted('submit')?.[0]?.[0]).toMatchObject({ text: 'line' })
  })

  it('textarea 自适应高度封顶 6 行', async () => {
    const wrapper = mount(Composer)
    const textarea = wrapper.get('#textChatInput').element as HTMLTextAreaElement
    Object.defineProperty(textarea, 'scrollHeight', { configurable: true, value: 900 })
    await wrapper.get('#textChatInput').setValue('a\nb\nc\nd\ne\nf\ng')
    await nextTick()
    expect(textarea.style.height).toBe(`${6 * 24 + 8}px`)
    expect(textarea.style.overflowY).toBe('auto')
  })

  it('输入 / 触发命令查询，Tab/Enter 采纳补全', async () => {
    const wrapper = mount(Composer, { props: { autocomplete: COMMANDS } })
    const input = wrapper.get('#textChatInput')
    await input.setValue('/sk')
    expect(wrapper.emitted('query-commands')?.[0]).toEqual(['/sk'])
    expect(document.querySelector('.autocomplete-dropdown')).not.toBeNull()
    await input.trigger('keydown', { key: 'ArrowDown' })
    await input.trigger('keydown', { key: 'Enter' })
    expect((input.element as HTMLTextAreaElement).value).toBe('/skill:demo ')
    expect(wrapper.emitted('submit')).toBeUndefined()
    await input.trigger('keydown', { key: 'Enter' })
    expect(wrapper.emitted('submit')?.[0]?.[0]).toMatchObject({ text: '/skill:demo' })
  })

  it('输入即命中无参命令时 Enter 直接发送', async () => {
    const wrapper = mount(Composer, {
      props: { autocomplete: [{ name: '/help', usage: '/help', insert_text: '/help' }] },
    })
    const input = wrapper.get('#textChatInput')
    await input.setValue('/help')
    await input.trigger('keydown', { key: 'Enter' })
    expect(wrapper.emitted('submit')?.[0]?.[0]).toMatchObject({ text: '/help' })
  })

  it('Esc 关闭下拉，无匹配时显示提示', async () => {
    const wrapper = mount(Composer, {
      props: { autocomplete: [{ name: '/help', usage: '/help' }] },
    })
    const input = wrapper.get('#textChatInput')
    await input.setValue('/he')
    await input.trigger('keydown', { key: 'Escape' })
    expect(document.querySelector('.autocomplete-dropdown')).toBeNull()
    await wrapper.setProps({ autocomplete: [] })
    await input.setValue('/zz')
    expect(document.querySelector('.autocomplete-dropdown')).toBeNull()
  })

  it('粘贴与拖放文件发出 add-files', async () => {
    const wrapper = mount(Composer)
    const file = new File(['x'], 'a.txt', { type: 'text/plain' })
    await wrapper.get('#textChatInput').trigger('paste', {
      clipboardData: { files: [file] },
    })
    expect(wrapper.emitted('add-files')?.[0]?.[0]).toEqual([file])
    await wrapper.get('#textChatBar').trigger('drop', {
      dataTransfer: { files: [file] },
    })
    expect(wrapper.emitted('add-files')?.[1]?.[0]).toEqual([file])
  })

  it('错误提示 4s 后请求宿主还原', async () => {
    vi.useFakeTimers()
    const wrapper = mount(Composer, {
      props: { tone: 'error', hint: '网络错误' },
    })
    expect(wrapper.get('#textChatHint').text()).toBe('网络错误')
    expect(wrapper.classes()).toContain('is-error')
    vi.advanceTimersByTime(4000)
    expect(wrapper.emitted('clear-hint')).toHaveLength(1)
    vi.useRealTimers()
  })
})

describe('QuickBar', () => {
  const items: QuickItem[] = [
    { name: 'asr.toggle', label: '语音识别', icon: 'mic' },
    { name: 'stop', label: '停止', icon: 'stop' },
    { name: 'motion.random', label: '随机动作', icon: 'motion' },
    { name: 'model.set', label: '模型', icon: 'model' },
  ]

  it('渲染按键与 active 状态', () => {
    const wrapper = mount(QuickBar, {
      props: { items, active: { 'asr.toggle': true } },
    })
    const buttons = wrapper.findAll('#modelQuickController button')
    expect(buttons).toHaveLength(4)
    expect(buttons[0]?.classes()).toContain('active')
    expect(buttons[1]?.text()).toContain('停止')
  })

  it('普通键点击 emit activate', async () => {
    const wrapper = mount(QuickBar, { props: { items } })
    await wrapper.get('[data-action="stop"]').trigger('click')
    expect(wrapper.emitted('activate')?.[0]).toEqual(['stop'])
  })

  it('PTT 键按住/松开 emit hold', async () => {
    const wrapper = mount(QuickBar, {
      props: { items: [{ name: 'ptt.down', label: '按住说话', holdable: true }] },
    })
    await wrapper.get('[data-action="ptt.down"]').trigger('pointerdown')
    expect(wrapper.emitted('hold-start')?.[0]).toEqual(['ptt.down'])
    window.dispatchEvent(new Event('pointerup'))
    await nextTick()
    expect(wrapper.emitted('hold-end')?.[0]).toEqual(['ptt.down'])
  })

  it('模型键展开列表并选择', async () => {
    const wrapper = mount(QuickBar, {
      props: { items, models: ['2D/yumi.model3.json'], currentModel: '2D/yumi.model3.json' },
    })
    await wrapper.get('[data-action="model.set"]').trigger('click')
    const list = wrapper.get('[data-testid="quick-models"]')
    expect(list.text()).toContain('✓ 2D/yumi.model3.json')
    await list.find('button').trigger('click')
    expect(wrapper.emitted('select-model')?.[0]).toEqual(['2D/yumi.model3.json'])
  })

  it('拖动整栏 emit drag-end，双击背景复位', async () => {
    const wrapper = mount(QuickBar, { props: { items, position: { x: 100, y: 100 } } })
    const root = wrapper.get('#modelQuickController')
    await root.trigger('pointerdown', { button: 0, clientX: 10, clientY: 10, pointerId: 1 })
    await root.trigger('pointermove', { clientX: 40, clientY: 30, pointerId: 1 })
    await root.trigger('pointerup', { pointerId: 1 })
    expect(wrapper.emitted('drag-end')?.[0]?.[0]).toEqual({ x: 130, y: 120 })
    await root.trigger('dblclick')
    expect(wrapper.emitted('reset-position')).toHaveLength(1)
  })
})

describe('ResultBubble', () => {
  const md = entry({ id: 'm1', type: 'md', text: '**粗体**' })

  it('可见性与 data-source 切换', async () => {
    const wrapper = mount(ResultBubble, {
      props: { entries: [md], visible: true, source: 'ai' },
    })
    const bubble = wrapper.get('#asrBubble')
    expect(bubble.classes()).toContain('is-visible')
    expect(bubble.attributes('data-source')).toBe('ai')
    await wrapper.setProps({ source: 'user' })
    expect(wrapper.get('#asrBubble').attributes('data-source')).toBe('user')
  })

  it('渲染条目并在 patch 时保留 details 展开状态', async () => {
    const wrapper = mount(ResultBubble, {
      props: {
        visible: true,
        entries: [
          entry({
            id: 't1',
            type: 'tool',
            meta: { call_id: 'c1', tool_name: 'read', args: { uri: 'a' }, status: 'running' },
          }),
        ],
      },
    })
    const details = wrapper.get('details.thinking-details').element as HTMLDetailsElement
    details.open = true
    await wrapper.setProps({
      entries: [
        entry({
          id: 't1',
          type: 'tool',
          meta: {
            call_id: 'c1',
            tool_name: 'read',
            args: { uri: 'a' },
            status: 'ok',
            output: 'done',
          },
        }),
      ],
    })
    await nextTick()
    await nextTick()
    const after = wrapper.get('details.thinking-details').element as HTMLDetailsElement
    expect(after.open).toBe(true)
    expect(wrapper.get('.thinking-status').text()).toBe('完成')
    expect(wrapper.findAll('.thinking-pre')[1]?.text()).toBe('done')
  })

  it('流式文本增量更新同一个节点', async () => {
    const wrapper = mount(ResultBubble, {
      props: { visible: true, entries: [entry({ type: 'md', text: 'a' })] },
    })
    const text = () => wrapper.get('#asrText').text()
    expect(text()).toContain('a')
    await wrapper.setProps({ entries: [entry({ type: 'md', text: 'ab' })] })
    await nextTick()
    await nextTick()
    expect(text()).toContain('ab')
    expect(wrapper.findAll('#asrText > div')).toHaveLength(1)
  })

  it('空条目隐藏内容；× 发出 hide', async () => {
    const wrapper = mount(ResultBubble, { props: { entries: [], visible: false } })
    expect(wrapper.get('#asrText').element.children).toHaveLength(0)
    await wrapper.setProps({ visible: true })
    await wrapper.get('[data-testid="hide-bubble"]').trigger('click')
    expect(wrapper.emitted('hide')).toHaveLength(1)
  })
})

describe('StatusDock', () => {
  it('四项顺序、图标、文案与 VAD 百分比', () => {
    const wrapper = mount(StatusDock, {
      props: { chat: 'streaming', asr: 'ignored', tts: 'speaking', vadRatio: 0.42 },
    })
    const text = wrapper.text()
    expect(text).toContain('(已忽略)')
    expect(text).toContain('生成中')
    expect(text).toContain('播放中')
    expect(text).toContain('42%')
    expect(text.indexOf('(已忽略)')).toBeLessThan(text.indexOf('生成中'))
    expect(text.indexOf('生成中')).toBeLessThan(text.indexOf('播放中'))
    expect(wrapper.findAll('#statusDock .status-icon')).toHaveLength(4)
  })

  it('vadRatio 为 null 时显示 0%，仍渲染 VAD 项', () => {
    const wrapper = mount(StatusDock)
    expect(wrapper.find('.status-vad').exists()).toBe(true)
    expect(wrapper.get('.status-vad').text()).toContain('0%')
  })

  it('VAD 关闭/不可用时显示原因而不是假装 0%', () => {
    const off = mount(StatusDock, { props: { vadState: 'off' } })
    expect(off.get('.status-vad').text()).toContain('关闭')
    expect(off.find('.status-vad progress').exists()).toBe(false)
    const down = mount(StatusDock, { props: { vadState: 'unavailable' } })
    expect(down.get('.status-vad').text()).toContain('不可用')
  })
})
