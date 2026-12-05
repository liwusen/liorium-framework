// beforeModelUpdate 参数注入 + 原生动画 token 去重 + suppressParamIds。
import { describe, expect, it, vi } from 'vitest'
import { attachModelInjection, type InjectModelLike } from '../src/inject'

function setup() {
  const listeners = new Map<string, Array<() => void>>()
  const setParameterValueById = vi.fn()
  const getParameterIndex = vi.fn((id: string) => ({ ParamAngleX: 0, ParamMouthOpenY: 1 })[id] ?? -1)
  const coreModel = { setParameterValueById, getParameterIndex }
  const internalModel = {
    coreModel,
    eyeBlink: {} as unknown,
    on: vi.fn((event: string, handler: () => void) => {
      const list = listeners.get(event) ?? []
      list.push(handler)
      listeners.set(event, list)
    }),
    off: vi.fn((event: string, handler: () => void) => {
      listeners.set(
        event,
        (listeners.get(event) ?? []).filter((item) => item !== handler),
      )
    }),
  }
  const expression = vi.fn()
  const motion = vi.fn()
  const model = { internalModel, expression, motion } as unknown as InjectModelLike

  const injection = attachModelInjection(model, () => ({ ParamAngleX: 12, ParamMouthOpenY: 0.5, ParamUnknown: 3 }))
  if (!injection) throw new Error('attachModelInjection 返回 null')

  const fire = (): void => {
    for (const handler of listeners.get('beforeModelUpdate') ?? []) handler()
  }
  return { injection, fire, setParameterValueById, getParameterIndex, expression, motion, internalModel }
}

describe('模型参数注入', () => {
  it('每帧写入存在的参数，跳过模型不认识的参数；接管内部眨眼', () => {
    const { fire, setParameterValueById, getParameterIndex, internalModel } = setup()
    fire()
    expect(getParameterIndex).toHaveBeenCalledWith('ParamAngleX')
    expect(setParameterValueById).toHaveBeenCalledWith('ParamAngleX', 12, 1)
    expect(setParameterValueById).toHaveBeenCalledWith('ParamMouthOpenY', 0.5, 1)
    expect(setParameterValueById).not.toHaveBeenCalledWith('ParamUnknown', 3, 1)
    expect(internalModel.eyeBlink).toBeUndefined()
  })

  it('同一 native token 只触发一次（不反复重启动作）', () => {
    const { injection, expression, motion } = setup()
    const directive = {
      token: 1_000_000_001,
      expression: 'Happy',
      motion: null,
      suppressParamIds: [] as string[],
    }
    injection.applyNativeAnimation(directive)
    injection.applyNativeAnimation(directive)
    expect(expression).toHaveBeenCalledTimes(1)
    expect(expression).toHaveBeenCalledWith('Happy')

    injection.applyNativeAnimation({ ...directive, token: 1_000_000_002, expression: 'Sad' })
    expect(expression).toHaveBeenCalledTimes(2)
    expect(expression).toHaveBeenLastCalledWith('Sad')

    injection.applyNativeAnimation({
      token: 1_000_000_003,
      expression: null,
      motion: { group: 'Wave', index: 0, priority: 'force' },
      suppressParamIds: [],
    })
    expect(motion).toHaveBeenCalledWith('Wave', 0, 3)
  })

  it('null 指令清除一次原生动画', () => {
    const { injection, expression } = setup()
    injection.applyNativeAnimation({
      token: 1_000_000_004,
      expression: 'Happy',
      motion: null,
      suppressParamIds: [],
    })
    expect(expression).toHaveBeenCalledTimes(1)

    injection.applyNativeAnimation(null)
    expect(expression).toHaveBeenCalledTimes(2)
    expect(expression).toHaveBeenLastCalledWith()

    // 重复 null 不再下发
    injection.applyNativeAnimation(null)
    expect(expression).toHaveBeenCalledTimes(2)
  })

  it('suppressParamIds 阻止对应参数写入', () => {
    const { injection, fire, setParameterValueById } = setup()
    injection.applyNativeAnimation({
      token: 1_000_000_005,
      expression: null,
      motion: null,
      suppressParamIds: ['ParamAngleX'],
    })
    fire()
    expect(setParameterValueById).not.toHaveBeenCalledWith('ParamAngleX', 12, 1)
    expect(setParameterValueById).toHaveBeenCalledWith('ParamMouthOpenY', 0.5, 1)
  })

  it('detach 后不再响应 beforeModelUpdate', () => {
    const { injection, fire, setParameterValueById } = setup()
    injection.detach()
    fire()
    expect(setParameterValueById).not.toHaveBeenCalled()
  })
})
