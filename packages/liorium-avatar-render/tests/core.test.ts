// 舞台生命周期与错误路径：无模型/加载失败的可读错误、成功加载的 ready/capabilities、dispose。
import { describe, expect, it, vi } from 'vitest'
import { createAvatarStage, type AvatarStageEventMap, type AvatarStageOptions } from '../src/core'
import { createCustomTransport } from '../src/transport'
import { deriveFallbackProfile } from '../src/profile'
import type { AvatarStageError } from '../src/types'
import { createFakeAdapter } from './helpers/fake-adapter'

function createStage(options: AvatarStageOptions) {
  return createAvatarStage({
    requestFrame: () => 1,
    cancelFrame: () => {},
    logger: { warn: vi.fn(), info: vi.fn() },
    ...options,
  })
}

describe('舞台生命周期', () => {
  it('loadModel 失败：error 事件带可读消息（含原始原因）', async () => {
    const adapter = createFakeAdapter({ loadError: new Error('boom 404') })
    const stage = createStage({ adapter })
    const errors: AvatarStageError[] = []
    stage.on('error', (payload) => errors.push(payload))

    await stage.mount(document.createElement('div'))
    const ok = await stage.loadModel('models/missing.model3.json')

    expect(ok).toBe(false)
    expect(errors).toHaveLength(1)
    expect(errors[0]?.message).toContain('模型加载失败')
    expect(errors[0]?.message).toContain('boom 404')
    expect(stage.isReady()).toBe(false)
  })

  it('未挂载时 loadModel 直接给出可读错误', async () => {
    const adapter = createFakeAdapter()
    const stage = createStage({ adapter })
    const errors: AvatarStageError[] = []
    stage.on('error', (payload) => errors.push(payload))

    const ok = await stage.loadModel('models/foo.model3.json')
    expect(ok).toBe(false)
    expect(errors[0]?.message).toContain('舞台尚未挂载')
  })

  it('空 URL 不触发适配器加载', async () => {
    const adapter = createFakeAdapter()
    const stage = createStage({ adapter })
    const errors: AvatarStageError[] = []
    stage.on('error', (payload) => errors.push(payload))

    await stage.mount(document.createElement('div'))
    const ok = await stage.loadModel('   ')
    expect(ok).toBe(false)
    expect(errors[0]?.message).toContain('模型 URL 不能为空')
    expect(adapter.loadModel).not.toHaveBeenCalled()
  })

  it('成功加载：ready / model-changed / capabilities 事件与 transport 上报', async () => {
    const adapter = createFakeAdapter({ motions: ['Idle'], expressions: ['Happy'] })
    const send = vi.fn()
    const transport = createCustomTransport({ send })
    const stage = createStage({ adapter, transport })

    const ready: Array<AvatarStageEventMap['ready']> = []
    const changed: Array<AvatarStageEventMap['model-changed']> = []
    const capabilities: Array<AvatarStageEventMap['capabilities']> = []
    const errors: AvatarStageError[] = []
    stage.on('ready', (payload) => ready.push(payload))
    stage.on('model-changed', (payload) => changed.push(payload))
    stage.on('capabilities', (payload) => capabilities.push(payload))
    stage.on('error', (payload) => errors.push(payload))

    await stage.mount(document.createElement('div'))
    const ok = await stage.loadModel('models/foo.model3.json', {
      profileUrl: 'models/foo.soullink-profile.json',
    })

    expect(ok).toBe(true)
    expect(errors).toEqual([])
    expect(stage.isReady()).toBe(true)
    expect(adapter.setProfile).toHaveBeenCalledTimes(1)
    expect(adapter.state.profileSource).toBeTruthy()

    expect(ready).toHaveLength(1)
    expect(ready[0]?.modelUrl).toBe('models/foo.model3.json')
    expect(changed).toHaveLength(1)
    expect(capabilities).toHaveLength(1)
    expect(capabilities[0]?.model_type).toBe('live2d')
    expect(capabilities[0]?.model_path).toBe('models/foo.model3.json')
    expect(send).toHaveBeenCalledWith(
      expect.objectContaining({ type: 'avatar.capabilities' }),
    )
  })

  it('改用预生成 profile 时 source 为 generated', async () => {
    const adapter = createFakeAdapter({ motions: ['Idle'], expressions: [] })
    const stage = createStage({ adapter, profile: deriveFallbackProfile('foo') })
    await stage.mount(document.createElement('div'))
    await stage.loadModel('models/foo.model3.json')

    const capabilities = stage.getCapabilities()
    expect(capabilities.profile_source).toBe('generated')
    expect(capabilities.facs_keys.length).toBeGreaterThan(0)
  })

  it('unmount / dispose 向下转发；dispose 后不能再次 mount', async () => {
    const adapter = createFakeAdapter()
    const stage = createStage({ adapter })
    await stage.mount(document.createElement('div'))

    stage.unmount()
    expect(adapter.unmount).toHaveBeenCalledTimes(1)

    stage.dispose()
    expect(adapter.dispose).toHaveBeenCalledTimes(1)
    await expect(stage.mount(document.createElement('div'))).rejects.toThrow('dispose')
  })

  it('setSpeaking / attachAudio / setViewTransform 转发到适配器', async () => {
    const adapter = createFakeAdapter()
    const stage = createStage({ adapter })
    await stage.mount(document.createElement('div'))

    stage.setSpeaking(true)
    expect(adapter.setSpeaking).toHaveBeenCalledWith(true)
    expect(adapter.state.speaking).toBe(true)

    const analyser = { getByteTimeDomainData: () => {}, fftSize: 2048 } as unknown as AnalyserNode
    stage.attachAudio(analyser)
    expect(adapter.attachAudio).toHaveBeenCalledWith(analyser)

    stage.setViewTransform({ scale: 1.2, offsetX: 10 })
    expect(adapter.state.view).toEqual({ scale: 1.2, offsetX: 10, offsetY: 0 })
  })
})
