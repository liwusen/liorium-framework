// token cue：<{Wave}> / <{EXPRESSION:Happy}> 解析、跨 chunk、同 token 不重复。
import { describe, expect, it } from 'vitest'
import { createAvatarStage } from '../src/core'
import { MotionTokenStream, parseMotionTokens } from '../src/token'
import { createFakeAdapter } from './helpers/fake-adapter'

describe('parseMotionTokens', () => {
  it('识别动作与表达式 token，并从可见文本移除', () => {
    const parsed = parseMotionTokens('你好<{Wave}>，<{EXPRESSION:Happy}>再见')
    expect(parsed.text).toBe('你好，再见')
    expect(parsed.tokens.map((token) => [token.kind, token.name])).toEqual([
      ['motion', 'Wave'],
      ['expression', 'Happy'],
    ])
  })

  it('未闭合片段挂起，不进入可见文本', () => {
    const parsed = parseMotionTokens('前<{Wa')
    expect(parsed.text).toBe('前')
    expect(parsed.tokens).toEqual([])
  })

  it('含空白的 token 不触发，且不进入可见文本（与 faust 解析语义一致）', () => {
    const parsed = parseMotionTokens('<{EXPRESSION: Happy}>')
    expect(parsed.tokens).toEqual([])
    expect(parsed.text).toBe('')
  })
})

describe('MotionTokenStream', () => {
  it('跨 chunk 的 token 不漏，同一 token 不重复触发', () => {
    const stream = new MotionTokenStream()
    expect(stream.push('前<{Wa')).toEqual([])
    const tokens = stream.push('ve}>后')
    expect(tokens.map((token) => token.name)).toEqual(['Wave'])
    expect(stream.visible).toBe('前后')

    // 用完整文本再刷新：已投递的同一位置 token 不再触发
    expect(stream.apply('前<{Wave}>后')).toEqual([])
  })
})

describe('舞台 token cue', () => {
  it('pushText / applyText 触发适配器，且不重复', () => {
    const adapter = createFakeAdapter({ motions: ['Wave'], expressions: ['Happy'] })
    const stage = createAvatarStage({ adapter, requestFrame: () => 1, cancelFrame: () => {} })

    expect(stage.pushText('你好<{Wave}>')).toBe('你好')
    expect(adapter.playMotion).toHaveBeenCalledWith('Wave', 0, 4000)

    // 同一份完整文本重复刷新：动作/表情均不重复触发
    expect(stage.applyText('你好<{Wave}> <{EXPRESSION:Happy}>')).toBe('你好 ')
    expect(adapter.playMotion).toHaveBeenCalledTimes(1)
    expect(adapter.setExpression).toHaveBeenCalledTimes(1)
    expect(adapter.setExpression).toHaveBeenCalledWith('Happy', 4000)
  })

  it('模型没有的表情被拒绝，不调用 adapter', () => {
    const adapter = createFakeAdapter({ motions: ['Wave'], expressions: ['Happy'] })
    const stage = createAvatarStage({ adapter, requestFrame: () => 1, cancelFrame: () => {} })
    expect(stage.pushText('<{EXPRESSION:Angry}>')).toBe('')
    expect(adapter.setExpression).not.toHaveBeenCalled()
    expect(stage.triggerExpression('Happy')).toBe(true)
    expect(adapter.setExpression).toHaveBeenCalledWith('Happy', 4000)
  })
})
