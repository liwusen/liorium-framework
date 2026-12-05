// 模型拖动 / 缩放：包围盒命中、60% 约束、持久化、双击复位、视线互动抑制。
import { describe, expect, it, vi } from 'vitest'
import { createAvatarStage, type AvatarStage } from '../src/core'
import { createCustomTransport } from '../src/transport'
import type { AvatarModelBounds } from '../src/types'
import { createFakeAdapter } from './helpers/fake-adapter'

const BOUNDS: AvatarModelBounds = { x: 300, y: 150, width: 200, height: 300 }

function setup(options: { bounds?: AvatarModelBounds | null; storage?: Storage } = {}) {
  const adapter = createFakeAdapter()
  const bounds = options.bounds === undefined ? BOUNDS : options.bounds
  ;(adapter as unknown as { getModelBounds: () => AvatarModelBounds | null }).getModelBounds =
    () => bounds
  const stage: AvatarStage = createAvatarStage({
    adapter,
    requestFrame: () => 1,
    cancelFrame: () => {},
    logger: { warn: vi.fn(), info: vi.fn() },
  })
  const container = document.createElement('div')
  Object.defineProperty(container, 'clientWidth', { configurable: true, value: 800 })
  Object.defineProperty(container, 'clientHeight', { configurable: true, value: 600 })
  container.getBoundingClientRect = () =>
    ({ left: 0, top: 0, right: 800, bottom: 600, width: 800, height: 600, x: 0, y: 0 }) as DOMRect
  return { adapter, stage, container, storage: options.storage }
}

function pointer(
  target: HTMLElement,
  type: string,
  x: number,
  y: number,
  button = 0,
): void {
  target.dispatchEvent(
    new MouseEvent(type, { clientX: x, clientY: y, button, bubbles: true }),
  )
}

function memoryStorage(): Storage {
  const data = new Map<string, string>()
  return {
    length: 0,
    clear: () => data.clear(),
    getItem: (key: string) => data.get(key) ?? null,
    key: (index: number) => Array.from(data.keys())[index] ?? null,
    removeItem: (key: string) => void data.delete(key),
    setItem: (key: string, value: string) => void data.set(key, value),
  } as Storage
}

describe('模型包围盒与缩放', () => {
  it('没有模型或适配器不支持时返回 null', async () => {
    const adapter = createFakeAdapter()
    const stage = createAvatarStage({
      adapter,
      requestFrame: () => 1,
      cancelFrame: () => {},
      logger: { warn: vi.fn(), info: vi.fn() },
    })
    await stage.mount(document.createElement('div'))
    expect(stage.getModelBounds()).toBeNull()
    expect(stage.isPointOnModel(0, 0)).toBe(false)
  })

  it('setModelScale 夹到 0.1–2.0', async () => {
    const { adapter, stage, container } = setup()
    await stage.mount(container)
    stage.setModelScale(9)
    expect(stage.getModelScale()).toBe(2)
    expect(adapter.state.view.scale).toBe(2)
    stage.setModelScale(0)
    expect(stage.getModelScale()).toBe(0.1)
    stage.setModelScale(Number.NaN)
    expect(stage.getModelScale()).toBe(0.1)
  })

  it('isPointOnModel 按包围盒判定', async () => {
    const { stage, container } = setup()
    await stage.mount(container)
    expect(stage.isPointOnModel(350, 200)).toBe(true)
    expect(stage.isPointOnModel(50, 200)).toBe(false)
  })
})

describe('enableModelDrag', () => {
  it('模型上拖动更新偏移并持久化；模型外拖动不启动', async () => {
    const storage = memoryStorage()
    const { adapter, stage, container } = setup({ storage })
    await stage.mount(container)
    const onEnd = vi.fn()
    stage.enableModelDrag({ persistKey: 'liorium.avatar.alice.stage.pos', storage, onDragEnd: onEnd })

    pointer(container, 'pointerdown', 50, 50)
    pointer(container, 'pointermove', 70, 60)
    pointer(container, 'pointerup', 70, 60)
    expect(adapter.state.view.offsetX).toBe(0)
    expect(adapter.state.view.offsetY).toBe(0)

    pointer(container, 'pointerdown', 350, 200)
    pointer(container, 'pointermove', 400, 240)
    pointer(container, 'pointerup', 400, 240)

    expect(adapter.state.view.offsetX).toBe(50)
    expect(adapter.state.view.offsetY).toBe(40)
    expect(onEnd).toHaveBeenCalledWith({ offsetX: 50, offsetY: 40 })
    expect(JSON.parse(storage.getItem('liorium.avatar.alice.stage.pos') ?? '')).toEqual({
      offsetX: 50,
      offsetY: 40,
    })
  })

  it('约束模型至少 60% 留在画布内', async () => {
    const { adapter, stage, container } = setup()
    await stage.mount(container)
    stage.enableModelDrag()
    // 往右下猛拖：模型宽 200，最小可见 120 → 最大 dx = 800 - 120 - 300 = 380
    pointer(container, 'pointerdown', 350, 200)
    pointer(container, 'pointermove', 1300, 1000)
    pointer(container, 'pointerup', 1300, 1000)
    expect(adapter.state.view.offsetX).toBe(380)
    // 高 300，最小可见 180 → 最大 dy = 600 - 180 - 150 = 270
    expect(adapter.state.view.offsetY).toBe(270)

    pointer(container, 'pointerdown', 400, 200)
    pointer(container, 'pointermove', -800, -800)
    pointer(container, 'pointerup', -800, -800)
    // 反向最小：dx >= 120 - (300+200) = -380
    expect(adapter.state.view.offsetX).toBe(0)
  })

  it('双击模型复位并写回 0', async () => {
    const storage = memoryStorage()
    const { adapter, stage, container } = setup({ storage })
    await stage.mount(container)
    stage.enableModelDrag({ persistKey: 'pos', storage })
    stage.setModelPosition({ offsetX: 60, offsetY: -30 })
    pointer(container, 'dblclick', 350, 200)
    expect(adapter.state.view.offsetX).toBe(0)
    expect(adapter.state.view.offsetY).toBe(0)
    expect(storage.getItem('pos')).toBe(JSON.stringify({ offsetX: 0, offsetY: 0 }))
  })

  it('启用时从存储恢复位置；坏数据忽略', async () => {
    const storage = memoryStorage()
    storage.setItem('pos', JSON.stringify({ offsetX: 25, offsetY: -10 }))
    const { adapter, stage, container } = setup({ storage })
    await stage.mount(container)
    stage.enableModelDrag({ persistKey: 'pos', storage })
    expect(adapter.state.view.offsetX).toBe(25)
    expect(adapter.state.view.offsetY).toBe(-10)

    const storage2 = memoryStorage()
    storage2.setItem('pos', '{oops')
    const second = setup({ storage: storage2 })
    await second.stage.mount(second.container)
    second.stage.enableModelDrag({ persistKey: 'pos', storage: storage2 })
    expect(second.adapter.state.view.offsetX).toBe(0)
  })

  it('拖动期间不上报交互，也不报告 heavy 情绪', async () => {
    const { stage, container } = setup()
    const send = vi.fn()
    stage.setTransport(createCustomTransport({ send }))
    await stage.mount(container)
    stage.enableModelDrag()
    pointer(container, 'pointerdown', 350, 200)
    pointer(container, 'pointermove', 380, 220)
    pointer(container, 'pointermove', 420, 250)
    pointer(container, 'pointerup', 420, 250)
    const interactions = send.mock.calls.filter(
      (call) => (call[0] as { type?: string }).type === 'avatar.interaction',
    )
    expect(interactions).toHaveLength(0)
  })

  it('拖动过程中回调 onDragMove，双击复位回调 onDragEnd(0,0)', async () => {
    const { stage, container } = setup()
    await stage.mount(container)
    const moves: Array<{ offsetX: number; offsetY: number }> = []
    const ends: Array<{ offsetX: number; offsetY: number }> = []
    stage.enableModelDrag({
      onDragMove: (position) => moves.push(position),
      onDragEnd: (position) => ends.push(position),
    })
    pointer(container, 'pointerdown', 350, 200)
    pointer(container, 'pointermove', 370, 220)
    pointer(container, 'pointermove', 390, 240)
    pointer(container, 'pointerup', 390, 240)
    expect(moves).toEqual([
      { offsetX: 20, offsetY: 20 },
      { offsetX: 40, offsetY: 40 },
    ])
    expect(ends.at(-1)).toEqual({ offsetX: 40, offsetY: 40 })

    pointer(container, 'dblclick', 350, 200)
    expect(ends.at(-1)).toEqual({ offsetX: 0, offsetY: 0 })
  })

  it('解绑后不再响应拖动', async () => {
    const { adapter, stage, container } = setup()
    await stage.mount(container)
    const detach = stage.enableModelDrag()
    detach()
    pointer(container, 'pointerdown', 350, 200)
    pointer(container, 'pointermove', 400, 240)
    pointer(container, 'pointerup', 400, 240)
    expect(adapter.state.view.offsetX).toBe(0)
  })
})
