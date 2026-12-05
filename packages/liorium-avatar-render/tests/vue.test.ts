// Vue 组件：挂载创建舞台、事件透传、prop 变更、卸载 dispose、SSR 不创建舞台。
import { flushPromises, mount } from '@vue/test-utils'
import { createSSRApp, h } from 'vue'
import { renderToString } from '@vue/server-renderer'
import { beforeEach, describe, expect, it, vi, type Mock } from 'vitest'

type EventHandler = (payload: unknown) => void

interface MockedInstance {
  stage: Record<string, Mock>
  handlers: Map<string, EventHandler[]>
  args: Record<string, unknown>
}

const hoisted = vi.hoisted(() => {
  const instances: MockedInstance[] = []
  return { instances }
})

vi.mock('../src/core', () => ({
  createAvatarStage: (options: Record<string, unknown>): MockedInstance['stage'] => {
    const handlers = new Map<string, EventHandler[]>()
    const stage: MockedInstance['stage'] = {
      mount: vi.fn(async () => {}),
      unmount: vi.fn(),
      loadModel: vi.fn(async () => true),
      setTransport: vi.fn(),
      attachAudio: vi.fn(),
      setSpeaking: vi.fn(),
      setViewTransform: vi.fn(),
      playMotionByName: vi.fn(() => true),
      triggerExpression: vi.fn(() => true),
      pushText: vi.fn(() => ''),
      applyText: vi.fn(() => ''),
      applyCommand: vi.fn(() => ({ ok: true })),
      getCapabilities: vi.fn(() => ({ model_type: 'live2d' })),
      isReady: vi.fn(() => true),
      on: vi.fn((event: string, handler: EventHandler) => {
        const list = handlers.get(event) ?? []
        list.push(handler)
        handlers.set(event, list)
        return () => {
          handlers.set(
            event,
            (handlers.get(event) ?? []).filter((item) => item !== handler),
          )
        }
      }),
      dispose: vi.fn(),
    }
    hoisted.instances.push({ stage, handlers, args: options })
    return stage
  },
}))

import { AvatarStage } from '../src/vue'

const EVENTS: Array<[string, unknown]> = [
  ['ready', { modelUrl: 'm.model3.json', capabilities: { model_type: 'live2d' } }],
  ['capabilities', { model_type: 'live2d' }],
  ['interaction', { kind: 'tap', tier: 'light' }],
  ['error', { message: '加载失败' }],
  ['model-changed', { modelUrl: 'm2.model3.json', capabilities: { model_type: 'live2d' } }],
]

function lastInstance(): MockedInstance {
  const instance = hoisted.instances[hoisted.instances.length - 1]
  if (!instance) throw new Error('组件没有创建舞台')
  return instance
}

describe('AvatarStage 组件', () => {
  beforeEach(() => {
    hoisted.instances.length = 0
  })

  it('挂载后创建舞台并透传全部事件', async () => {
    const transport = { send: vi.fn(), onMessage: vi.fn(() => () => {}), close: vi.fn() }
    const wrapper = mount(AvatarStage, {
      props: {
        transport,
        modelUrl: 'm.model3.json',
        cubismCoreUrl: 'core.js',
        profileUrl: 'p.soullink-profile.json',
        viewTransform: { scale: 2, offsetX: 3 },
      },
    })
    await flushPromises()

    expect(hoisted.instances).toHaveLength(1)
    const { stage, handlers, args } = lastInstance()
    expect(stage.mount).toHaveBeenCalledTimes(1)
    expect(args).toMatchObject({
      transport,
      modelUrl: 'm.model3.json',
      cubismCoreUrl: 'core.js',
      profileUrl: 'p.soullink-profile.json',
    })
    expect(args.viewTransform).toEqual({ scale: 2, offsetX: 3 })

    for (const [event, payload] of EVENTS) {
      for (const handler of handlers.get(event) ?? []) handler(payload)
      const emitted = wrapper.emitted(event)
      expect(emitted?.[0]?.[0]).toEqual(payload)
    }

    expect(wrapper.find('.liorium-avatar-stage').exists()).toBe(true)
  })

  it('卸载时 dispose 舞台', async () => {
    const wrapper = mount(AvatarStage, { props: { modelUrl: 'm.model3.json' } })
    await flushPromises()
    const { stage } = lastInstance()

    wrapper.unmount()
    expect(stage.dispose).toHaveBeenCalledTimes(1)
  })

  it('modelUrl / transport prop 变更转发到舞台', async () => {
    const first = { send: vi.fn(), onMessage: vi.fn(() => () => {}), close: vi.fn() }
    const second = { send: vi.fn(), onMessage: vi.fn(() => () => {}), close: vi.fn() }
    const wrapper = mount(AvatarStage, { props: { transport: first, modelUrl: 'a.model3.json' } })
    await flushPromises()
    const { stage } = lastInstance()

    await wrapper.setProps({ modelUrl: 'b.model3.json' })
    await flushPromises()
    expect(stage.loadModel).toHaveBeenCalledWith('b.model3.json', undefined)

    await wrapper.setProps({ transport: second })
    await flushPromises()
    expect(stage.setTransport).toHaveBeenCalledWith(second)

    await wrapper.setProps({ viewTransform: { scale: 1.5 } })
    await flushPromises()
    expect(stage.setViewTransform).toHaveBeenCalledWith({ scale: 1.5 })
  })

  it('SSR：只渲染容器，不创建舞台（不碰 PIXI）', async () => {
    const app = createSSRApp({ render: () => h(AvatarStage, { modelUrl: 'm.model3.json' }) })
    const html = await renderToString(app)
    expect(html).toContain('liorium-avatar-stage')
    expect(hoisted.instances).toHaveLength(0)
  })
})
