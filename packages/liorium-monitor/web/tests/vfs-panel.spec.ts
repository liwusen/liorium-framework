import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import VfsPanel from '../src/panels/VfsPanel.vue'
import type { NodeInfo, ReadResult } from '../src/types'

const file: NodeInfo = {
  name: 'AGENT.md',
  path: '/AGENT.md',
  is_directory: false,
  is_symbolic: false,
  is_lazy: false,
  is_mount_point: false,
  writable: true,
  removable: true,
  readonly: false,
  description: '',
  meta: {},
  content_kind: 'text',
  size: 5,
}

describe('VfsPanel', () => {
  it('reads a clicked file exactly once without recursive navigation', async () => {
    const calls: string[] = []
    const rpc = async <T,>(action: string): Promise<T> => {
      calls.push(action)
      if (action === 'vfs.list') return { nodes: [file] } as T
      if (action === 'vfs.read') {
        return { kind: 'text', text: 'hello', size: 5, truncated: false } satisfies ReadResult as T
      }
      return {} as T
    }
    const wrapper = mount(VfsPanel, {
      props: { rpc, refreshTick: 0 },
      global: { stubs: { CodeEditor: true } },
    })
    await flushPromises()
    await wrapper.find('.file-table tbody tr').trigger('click')
    await flushPromises()
    expect(calls.filter((action) => action === 'vfs.read')).toHaveLength(1)
    expect(wrapper.find('.vfs-editor').exists()).toBe(true)
  })
})
