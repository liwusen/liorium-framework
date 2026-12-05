import { describe, expect, it } from 'vitest'
import { formatTokenCount, formatUsage } from '../src/format'
import { clampToViewport, createSessionStore } from '../src/position'

describe('formatTokenCount', () => {
  it('千分位缩写', () => {
    expect(formatTokenCount(999)).toBe('999')
    expect(formatTokenCount(1200)).toBe('1.2K')
    expect(formatTokenCount(12_300)).toBe('12.3K')
    expect(formatTokenCount(128_000)).toBe('128K')
    expect(formatTokenCount(1_250_000)).toBe('1.3M')
  })

  it('未知值给破折号', () => {
    expect(formatTokenCount(null)).toBe('—')
    expect(formatTokenCount(undefined)).toBe('—')
    expect(formatTokenCount(Number.NaN)).toBe('—')
  })
})

describe('formatUsage', () => {
  it('已用 / 窗口', () => {
    expect(formatUsage({ used: 12_300, window: 128_000 })).toBe('12.3K / 128K')
  })

  it('压缩后待重报保留分母', () => {
    expect(formatUsage({ used: 12_300, window: 128_000, stale: true })).toBe('— / 128K')
  })

  it('窗口未知只显示已用', () => {
    expect(formatUsage({ used: 900, window: 0 })).toBe('900')
  })

  it('没有数据返回空串（宿主隐藏 pill）', () => {
    expect(formatUsage(null)).toBe('')
    expect(formatUsage({})).toBe('')
  })
})

describe('clampToViewport', () => {
  it('把越界坐标拉回视口', () => {
    const size = { width: 350, height: 200 }
    const viewport = { width: 1000, height: 800 }
    expect(clampToViewport({ x: -50, y: -20 }, size, viewport)).toEqual({ x: 8, y: 8 })
    expect(clampToViewport({ x: 900, y: 700 }, size, viewport)).toEqual({ x: 642, y: 592 })
    expect(clampToViewport({ x: 100, y: 100 }, size, viewport)).toEqual({ x: 100, y: 100 })
  })

  it('窗口比组件还小时贴左上角', () => {
    expect(
      clampToViewport({ x: 50, y: 50 }, { width: 400, height: 300 }, { width: 300, height: 200 }),
    ).toEqual({ x: 8, y: 8 })
  })
})

describe('createSessionStore', () => {
  function memory(): Storage {
    const data = new Map<string, string>()
    return {
      get length() {
        return data.size
      },
      clear: () => data.clear(),
      getItem: (key: string) => data.get(key) ?? null,
      key: (index: number) => Array.from(data.keys())[index] ?? null,
      removeItem: (key: string) => void data.delete(key),
      setItem: (key: string, value: string) => void data.set(key, value),
    }
  }

  it('按会话命名空间读写坐标', () => {
    const storage = memory()
    const store = createSessionStore('alice', storage)
    expect(store.key('bubble')).toBe('liorium.avatar.alice.bubble')
    store.writePoint('bubble', { x: 10.4, y: 20.6 })
    expect(JSON.parse(storage.getItem('liorium.avatar.alice.bubble') ?? '')).toEqual({
      x: 10,
      y: 21,
    })
    expect(store.readPoint('bubble')).toEqual({ x: 10, y: 21 })
    store.clear('bubble')
    expect(store.readPoint('bubble')).toBeNull()
  })

  it('坏 JSON 与无 storage 都不抛', () => {
    const storage = memory()
    storage.setItem('liorium.avatar.bob.stage', '{oops')
    const store = createSessionStore('bob', storage)
    expect(store.readPoint('stage')).toBeNull()
    const empty = createSessionStore('bob', null)
    empty.writePoint('stage', { x: 1, y: 2 })
    expect(empty.readPoint('stage')).toBeNull()
  })
})
