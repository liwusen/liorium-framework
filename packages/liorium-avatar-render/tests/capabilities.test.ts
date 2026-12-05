// 能力快照形状 + avatar.request_capabilities 重报（假 transport）。
import { describe, expect, it, vi } from 'vitest'
import { createAvatarStage } from '../src/core'
import { createPerformanceLayer } from '../src/performance'
import { createCustomTransport } from '../src/transport'
import { createFakeAdapter } from './helpers/fake-adapter'

describe('能力快照', () => {
  it('createPerformanceLayer.getCapabilities 返回完整形状，facs_keys 按引擎键表过滤', () => {
    const adapter = createFakeAdapter({ motions: ['Idle', 'Tap@head'], expressions: ['Happy'], profileSource: 'cached' })
    const layer = createPerformanceLayer({
      adapter,
      getModelPath: () => 'models/foo.model3.json',
      getProfileSource: () => 'cached',
      getFacsKeys: () => ['mouthOpen', 'bogus'],
    })

    const capabilities = layer.getCapabilities()
    expect(Object.keys(capabilities).sort()).toEqual(
      ['at', 'emotions', 'expressions', 'facs_keys', 'model_path', 'model_type', 'motions', 'profile_source'].sort(),
    )
    expect(capabilities.model_type).toBe('live2d')
    expect(capabilities.model_path).toBe('models/foo.model3.json')
    expect(capabilities.profile_source).toBe('cached')
    expect(capabilities.expressions).toEqual(['Happy'])
    expect(capabilities.motions).toEqual(['Idle', 'Tap@head'])
    expect(capabilities.facs_keys).toEqual(['mouthOpen'])
    expect(capabilities.emotions).toContain('happy')
    expect(typeof capabilities.at).toBe('number')
  })

  it('图片模型：emotions 用动作组，facs/表达式为空', () => {
    const adapter = createFakeAdapter({ kind: 'images', motions: ['idle', 'happy'], expressions: ['ignored'] })
    const layer = createPerformanceLayer({ adapter })
    const capabilities = layer.getCapabilities()
    expect(capabilities.model_type).toBe('images')
    expect(capabilities.emotions).toEqual(['idle', 'happy'])
    expect(capabilities.expressions).toEqual([])
    expect(capabilities.motions).toEqual([])
    expect(capabilities.facs_keys).toEqual([])
  })

  it('舞台装订期快照包含引擎情绪表与适配器能力', () => {
    const adapter = createFakeAdapter({ motions: ['Idle'], expressions: ['Happy'], facsKeys: ['mouthOpen'] })
    const stage = createAvatarStage({ adapter, requestFrame: () => 1, cancelFrame: () => {} })
    const capabilities = stage.getCapabilities()
    expect(capabilities.model_type).toBe('live2d')
    expect(capabilities.expressions).toEqual(['Happy'])
    expect(capabilities.motions).toEqual(['Idle'])
    expect(capabilities.emotions).toContain('happy')
    expect(typeof capabilities.at).toBe('number')
  })

  it('avatar.request_capabilities 通过 transport 重报能力', async () => {
    const adapter = createFakeAdapter({ motions: ['Idle'], expressions: ['Happy'] })
    const send = vi.fn()
    const transport = createCustomTransport({ send })
    const stage = createAvatarStage({ adapter, transport, requestFrame: () => 1, cancelFrame: () => {} })

    const received: unknown[] = []
    stage.on('capabilities', (payload) => received.push(payload))

    const container = document.createElement('div')
    await stage.mount(container)

    transport.push({ type: 'avatar.request_capabilities' })

    expect(received).toHaveLength(1)
    expect(received[0]).toMatchObject({ model_type: 'live2d', expressions: ['Happy'] })
    expect(send).toHaveBeenCalledWith({ type: 'avatar.capabilities', capabilities: received[0] })
  })
})
