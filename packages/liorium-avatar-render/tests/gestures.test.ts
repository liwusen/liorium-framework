// 手势分级：tap / multi_tap / long_press / stroke / hover，以及 up 丢失与单向拖动的负例。
import { describe, expect, it } from 'vitest'
import { PERFORMANCE_LIMITS, createPerformanceLayer, type InteractionResult, type PointerMetrics } from '../src/performance'
import { createClock, createFakeAdapter } from './helpers/fake-adapter'

const POSITION = { x: 0.5, y: 0.5 }

function setup() {
  const adapter = createFakeAdapter()
  const clock = createClock()
  const layer = createPerformanceLayer({ adapter, now: clock.now })
  return { adapter, clock, layer }
}

function metrics(t: number, extra: Partial<PointerMetrics> = {}): PointerMetrics {
  return { t, position: POSITION, hitArea: 'head', ...extra }
}

describe('手势分级', () => {
  it('tap：时长与位移都在阈值内，light，本地脉冲下发 FACS', () => {
    const { adapter, layer } = setup()
    expect(layer.onPointer('down', metrics(0))).toBeNull()
    const result = layer.onPointer('up', metrics(120, { dx: 0, dy: 0 }))
    expect(result).not.toBeNull()
    expect(result?.payload.kind).toBe('tap')
    expect(result?.payload.tier).toBe('light')
    expect(result?.payload.duration_ms).toBe(120)
    expect(result?.payload.area).toBe('head')
    expect(result?.payload.position).toEqual(POSITION)
    expect(adapter.setParameters).toHaveBeenCalled()
  })

  it('multi_tap：1.5s 内第三下升级为 heavy', () => {
    const { layer } = setup()
    const taps = [
      [0, 50],
      [200, 250],
      [400, 450],
    ] as const
    let last: InteractionResult | null = null
    for (const [downT, upT] of taps) {
      layer.onPointer('down', metrics(downT))
      const result = layer.onPointer('up', metrics(upT))
      if (result) last = result
    }
    expect(last?.payload.kind).toBe('multi_tap')
    expect(last?.payload.tier).toBe('heavy')
    expect(last?.payload.count).toBe(3)
    expect(last?.payload.summary).toContain('3')
  })

  it('long_press：按住不动超过 LONG_PRESS_MS', () => {
    const { layer } = setup()
    layer.onPointer('down', metrics(0))
    const result = layer.onPointer('up', metrics(PERFORMANCE_LIMITS.LONG_PRESS_MS + 100))
    expect(result?.payload.kind).toBe('long_press')
    expect(result?.payload.tier).toBe('heavy')
  })

  it('stroke：来回拖动（足够路径 + 离点 + 反转）在 move 阶段即时判定', () => {
    const { layer } = setup()
    layer.onPointer('down', metrics(0))
    expect(layer.onPointer('move', metrics(100, { dx: 70, dy: 0 }))).toBeNull()
    expect(layer.onPointer('move', metrics(150, { dx: -70, dy: 0 }))).toBeNull()
    expect(layer.onPointer('move', metrics(200, { dx: -70, dy: 0 }))).toBeNull()
    const result = layer.onPointer('move', metrics(300, { dx: 70, dy: 0 }))

    expect(result?.payload.kind).toBe('stroke')
    expect(result?.payload.tier).toBe('heavy')
    expect(result?.payload.distance_px).toBe(280)
    expect(result?.payload.excursion_px).toBe(70)
    expect(result?.payload.reversals).toBe(2)
  })

  it('单向拖动不算 stroke（搬模型不是抚摸）', () => {
    const { layer } = setup()
    layer.onPointer('down', metrics(0))
    let cursor = 0
    for (let i = 1; i <= 10; i += 1) {
      const result = layer.onPointer('move', metrics(i * 100, { dx: 50, dy: 0 }))
      expect(result).toBeNull()
      cursor = i * 100
    }
    expect(cursor).toBe(1000)
    const result = layer.onPointer('up', metrics(1100, { dx: 50, dy: 0 }))
    expect(result).toBeNull()
  })

  it('MAX_PRESS_MS 超时视为 up 丢失，不再产出交互', () => {
    const { layer } = setup()
    layer.onPointer('down', metrics(0))
    expect(
      layer.onPointer('move', metrics(PERFORMANCE_LIMITS.MAX_PRESS_MS + 1, { dx: 1, dy: 0, buttons: 1 })),
    ).toBeNull()
    expect(layer.onPointer('up', metrics(PERFORMANCE_LIMITS.MAX_PRESS_MS + 100))).toBeNull()
  })

  it('move 时 buttons=0 说明 pointerup 丢失，整个按压作废', () => {
    const { layer } = setup()
    layer.onPointer('down', metrics(0))
    expect(layer.onPointer('move', metrics(50, { dx: 0, dy: 0, buttons: 0 }))).toBeNull()
    // 即使按住时长已可判长按，也因状态已重置而不产出
    expect(layer.onPointer('up', metrics(PERFORMANCE_LIMITS.LONG_PRESS_MS + 500))).toBeNull()
  })

  it('hover：驻留超过阈值才上报，冷却窗内不重复', () => {
    const { clock, layer } = setup()
    clock.set(0)
    expect(layer.onPointer('hover', metrics(0))).toBeNull()
    expect(layer.tick(0.4)).toBeNull()
    const result = layer.tick(0.7)
    expect(result?.payload.kind).toBe('hover')
    expect(result?.payload.tier).toBe('light')

    clock.set(1000)
    layer.onPointer('hover', metrics(1000))
    expect(layer.tick(3)).toBeNull()
  })
})
