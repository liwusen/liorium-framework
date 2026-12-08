import { mount } from '@vue/test-utils'
import { nextTick } from 'vue'
import { describe, expect, it } from 'vitest'
import type { MessageEntry } from 'liorium-msg-render'
import EntryList from '../src/components/ui/EntryList.vue'

describe('EntryList', () => {
  it('patches a growing text entry and appends a tool card', async () => {
    const entries: MessageEntry[] = [
      { id: 'turn:t1:text:0', role: 'assistant', type: 'md', text: 'hello', pending: true },
    ]
    const wrapper = mount(EntryList, { props: { entries } })
    await nextTick()
    expect(wrapper.findAll('.result-bubble-main')).toHaveLength(1)
    expect(wrapper.text()).toContain('hello')

    const grown: MessageEntry[] = [{ ...entries[0]!, text: 'hello world' }]
    await wrapper.setProps({ entries: grown })
    await nextTick()
    expect(wrapper.findAll('.result-bubble-main')).toHaveLength(1)
    expect(wrapper.text()).toContain('hello world')

    const withTool: MessageEntry[] = [
      ...grown,
      {
        id: 'tool:c1',
        role: 'tool',
        type: 'tool',
        meta: { tool_name: 'read', args: { path: 'a.md' }, call_id: 'c1', status: 'running' },
      },
    ]
    await wrapper.setProps({ entries: withTool })
    await nextTick()
    expect(wrapper.findAll('.thinking-card')).toHaveLength(1)
    expect(wrapper.text()).toContain('读取文件: a.md')
  })
})
