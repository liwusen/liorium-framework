// 公开导出面：计划 §7.2 要求的名字必须存在（peer 与主入口同构，由同一入口保证）。
import { describe, expect, it } from 'vitest'
import * as api from '../src/index'

const REQUIRED = [
  'AvatarStage',
  'createAvatarStage',
  'Live2DAdapter',
  'WebSocketTransport',
  'createCustomTransport',
  'createPerformanceLayer',
] as const

describe('公开导出面', () => {
  it('导出计划要求的运行时符号', () => {
    for (const name of REQUIRED) {
      expect(api).toHaveProperty(name)
    }
  })

  it('AvatarStage 是具名 Vue 组件，createPerformanceLayer 可调用', () => {
    expect(api.AvatarStage.name).toBe('AvatarStage')
    expect(typeof api.createPerformanceLayer).toBe('function')
    expect(typeof api.createAvatarStage).toBe('function')
    expect(typeof api.createCustomTransport).toBe('function')
  })
})
