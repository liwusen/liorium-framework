// adapter 调用与参数：setEmotion / setExpression / playMotion / setParameters / clear，hold 夹取。
import { describe, expect, it, vi } from 'vitest'
import { PERFORMANCE_LIMITS, createPerformanceLayer } from '../src/performance'
import { createClock, createFakeAdapter } from './helpers/fake-adapter'

function setup(options: { engine?: boolean } = {}) {
  const adapter = createFakeAdapter()
  const clock = createClock()
  const vad = vi.fn()
  const engine = options.engine === false ? null : { applyVADTarget: vad }
  const layer = createPerformanceLayer({ adapter, now: clock.now, getEngine: () => engine })
  return { adapter, clock, layer, vad }
}

describe('adapter 调用', () => {
  it('AVATAR_EXPRESSION 调用 setExpression，hold 夹取到 30s 上限', () => {
    const { adapter, layer } = setup()
    const result = layer.applyCommand('AVATAR_EXPRESSION', { name: 'Happy', hold_ms: 999_999 })
    expect(result.ok).toBe(true)
    expect(adapter.setExpression).toHaveBeenCalledWith('Happy', PERFORMANCE_LIMITS.MAX_PRESS_MS)
  })

  it('AVATAR_MOTION 调用 playMotion(group, index, hold)', () => {
    const { adapter, layer } = setup()
    const result = layer.applyCommand('AVATAR_MOTION', { name: 'Wave', hold_ms: 1200 })
    expect(result.ok).toBe(true)
    expect(adapter.playMotion).toHaveBeenCalledWith('Wave', 0, 1200)
  })

  it('AVATAR_FACS 调用 setParameters，值夹到 [-1,1]', () => {
    const { adapter, layer } = setup()
    const result = layer.applyCommand('AVATAR_FACS', {
      facs: { mouthOpen: 2, browDown: -3, headX: 0.25 },
      hold_ms: 800,
    })
    expect(result.ok).toBe(true)
    expect(adapter.setParameters).toHaveBeenCalledWith(
      { mouthOpen: 1, browDown: -1, headX: 0.25 },
      800,
    )
  })

  it('非法 FACS 值不调用 adapter', () => {
    const { adapter, layer } = setup()
    const result = layer.applyCommand('AVATAR_FACS', { facs: { mouthOpen: 'nope' } })
    expect(result.ok).toBe(false)
    expect(adapter.setParameters).not.toHaveBeenCalled()
  })

  it('有引擎时 AVATAR_EMOTION 走 VAD（不直接换表情）', () => {
    const { adapter, layer, vad } = setup()
    const result = layer.applyCommand('AVATAR_EMOTION', { emotion: 'happy', intensity: 0.5 })
    expect(result.ok).toBe(true)
    expect(vad).toHaveBeenCalledTimes(1)
    expect(vad).toHaveBeenCalledWith(
      { valence: 0.75, arousal: 0.45 * 0.5, dominance: 0.35 },
      PERFORMANCE_LIMITS.VAD_APPLY_AMOUNT,
    )
    expect(adapter.setEmotion).not.toHaveBeenCalled()
  })

  it('无引擎时 AVATAR_EMOTION 退化为 adapter.setEmotion', () => {
    const { adapter, layer } = setup({ engine: false })
    const result = layer.applyCommand('AVATAR_EMOTION', { emotion: 'happy', intensity: 0.4 })
    expect(result.ok).toBe(true)
    expect(adapter.setEmotion).toHaveBeenCalledWith('happy', 0.4)
  })

  it('未知情绪 / 未知命令返回 ok:false', () => {
    const { adapter, layer } = setup({ engine: false })
    expect(layer.applyCommand('AVATAR_EMOTION', { emotion: 'nope' }).ok).toBe(false)
    expect(layer.applyCommand('AVATAR_NOPE').ok).toBe(false)
    expect(adapter.setEmotion).not.toHaveBeenCalled()
  })

  it('AVATAR_CLEAR 按 scope 调 adapter.clear，未知 scope 拒绝', () => {
    const { adapter, layer } = setup()
    layer.applyCommand('AVATAR_FACS', { facs: { mouthOpen: 0.5 }, hold_ms: 5000 })
    layer.applyCommand('AVATAR_EXPRESSION', { name: 'Happy', hold_ms: 5000 })
    adapter.clear.mockClear()

    expect(layer.applyCommand('AVATAR_CLEAR', { scope: 'facs' })).toEqual({ ok: true, scope: 'facs' })
    expect(adapter.clear.mock.calls).toEqual([['facs']])

    expect(layer.applyCommand('AVATAR_CLEAR', { scope: 'native' })).toEqual({ ok: true, scope: 'native' })
    expect(adapter.clear.mock.calls).toEqual([['facs'], ['native']])

    const bad = layer.applyCommand('AVATAR_CLEAR', { scope: 'everything' })
    expect(bad.ok).toBe(false)
  })

  it('requestNative 的 hold 夹取（负值/NaN → 0，超长 → 30s）', () => {
    const { adapter, layer } = setup()
    expect(layer.requestNative({ expression: 'Happy', holdMs: -5 })).toBe(true)
    expect(adapter.setExpression).toHaveBeenLastCalledWith('Happy', 0)

    expect(layer.requestNative({ expression: 'Sad', holdMs: Number.NaN })).toBe(true)
    expect(adapter.setExpression).toHaveBeenLastCalledWith('Sad', 0)

    expect(layer.requestNative({ expression: 'Calm', holdMs: 999_999 })).toBe(true)
    expect(adapter.setExpression).toHaveBeenLastCalledWith('Calm', PERFORMANCE_LIMITS.MAX_PRESS_MS)
  })
})
