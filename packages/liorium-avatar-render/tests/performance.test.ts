// 覆盖仲裁：agent > 交互脉冲 > 引擎；hold 到期交还；clear 作用域；native token 基数/去重。
import { describe, expect, it, vi } from 'vitest'
import { PERFORMANCE_LIMITS, createPerformanceLayer } from '../src/performance'
import { createClock, createFakeAdapter, directive } from './helpers/fake-adapter'

function setup() {
  const adapter = createFakeAdapter()
  const clock = createClock()
  const onInteraction = vi.fn()
  const layer = createPerformanceLayer({ adapter, now: clock.now, onInteraction })
  return { adapter, clock, layer, onInteraction }
}

describe('表演覆盖仲裁', () => {
  it('agent 覆盖屏蔽引擎原生动画，交互脉冲不能抢占 agent', () => {
    const { adapter, layer } = setup()
    const engineDirective = directive()

    expect(layer.resolveNativeAnimation(engineDirective)).toBe(engineDirective)

    expect(layer.requestNative({ expression: 'Happy', source: 'tool', holdMs: 1000 })).toBe(true)
    expect(adapter.setExpression).toHaveBeenCalledWith('Happy', 1000)
    expect(layer.isNativeOverridden()).toBe(true)
    expect(layer.resolveNativeAnimation(engineDirective)).toBeNull()

    // agent 存活期间，交互脉冲被拒绝且不改写适配器
    expect(layer.requestNative({ expression: 'Sad', source: 'interaction', holdMs: 1000 })).toBe(false)
    expect(adapter.setExpression).toHaveBeenCalledTimes(1)
    expect(layer.getState().interactionNative).toBeNull()
  })

  it('无 agent 时交互脉冲生效，并屏蔽引擎', () => {
    const { adapter, layer } = setup()
    const engineDirective = directive()

    expect(layer.requestNative({ expression: 'Shy', source: 'interaction', holdMs: 500 })).toBe(true)
    expect(adapter.setExpression).toHaveBeenCalledWith('Shy', 500)
    expect(layer.resolveNativeAnimation(engineDirective)).toBeNull()
  })

  it('hold 到期后清除原生覆盖并把引擎指令交还', () => {
    const { adapter, layer, clock } = setup()
    const engineDirective = directive()

    layer.requestNative({ expression: 'Happy', source: 'tool', holdMs: 500 })
    clock.advance(400)
    layer.tick(clock.seconds())
    expect(layer.isNativeOverridden()).toBe(true)
    expect(adapter.clear).not.toHaveBeenCalled()

    clock.advance(200)
    layer.tick(clock.seconds())
    expect(layer.isNativeOverridden()).toBe(false)
    expect(adapter.clear).toHaveBeenCalledWith('native')
    expect(layer.resolveNativeAnimation(engineDirective)).toBe(engineDirective)
  })

  it('clear(scope) 只清对应槽位', () => {
    const { adapter, layer } = setup()

    layer.applyCommand('AVATAR_FACS', { facs: { mouthOpen: 0.5 }, hold_ms: 5000 })
    layer.requestNative({ expression: 'Happy', source: 'tool', holdMs: 5000 })
    expect(adapter.setParameters).toHaveBeenCalledTimes(1)
    expect(adapter.setExpression).toHaveBeenCalledTimes(1)

    adapter.clear.mockClear()
    layer.clearAll('facs')
    expect(adapter.clear.mock.calls).toEqual([['facs']])
    expect(layer.isNativeOverridden()).toBe(true)
    expect(layer.getState().agentFacs).toBeNull()

    adapter.clear.mockClear()
    layer.clearAll('native')
    expect(adapter.clear.mock.calls).toEqual([['native']])
    expect(layer.isNativeOverridden()).toBe(false)

    // all：facs 与 native 都清；此时两者都已为空，不再重复下发 clear
    adapter.clear.mockClear()
    layer.clearAll('all')
    expect(adapter.clear).not.toHaveBeenCalled()
  })

  it('clear(all) 同时清空两类覆盖', () => {
    const { adapter, layer } = setup()
    layer.applyCommand('AVATAR_FACS', { facs: { mouthOpen: 0.5 }, hold_ms: 5000 })
    layer.requestNative({ expression: 'Happy', source: 'tool', holdMs: 5000 })

    adapter.clear.mockClear()
    layer.clearAll('all')
    expect(adapter.clear.mock.calls).toEqual([['facs'], ['native']])
    expect(layer.getState().agentFacs).toBeNull()
    expect(layer.isNativeOverridden()).toBe(false)
  })

  it('native token 从 1e9 起，存活期间同一覆盖不重复下发', () => {
    const { adapter, layer, clock } = setup()

    expect(layer.getState().nativeToken).toBe(PERFORMANCE_LIMITS.NATIVE_TOKEN_BASE)
    expect(PERFORMANCE_LIMITS.NATIVE_TOKEN_BASE).toBe(1_000_000_000)

    layer.requestNative({ expression: 'Happy', source: 'tool', holdMs: 10_000 })
    const state = layer.getState()
    expect(state.nativeToken).toBe(1_000_000_001)
    expect(state.appliedNativeToken).toBe(1_000_000_001)
    expect(adapter.setExpression).toHaveBeenCalledTimes(1)

    // TTL 检查不应重复下发同一 token
    clock.advance(5000)
    layer.tick(clock.seconds())
    expect(adapter.setExpression).toHaveBeenCalledTimes(1)
    expect(layer.getState().appliedNativeToken).toBe(1_000_000_001)
  })
})
