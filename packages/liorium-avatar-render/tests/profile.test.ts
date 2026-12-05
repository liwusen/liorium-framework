// profile 查找顺序：faust 约定（soullink.profile.json）优先，旧命名兼容。
import { describe, expect, it } from 'vitest'
import { loadProfile, resolveProfileUrl, resolveProfileUrls } from '../src/profile'

const MINIMAL = {
  modelId: 'yumi',
  displayName: 'Yumi',
  version: '1.0.0',
  modelPath: '2D/yumi/yumi.model3.json',
  schemaVersion: 2,
  capabilities: { mouthOpen: true },
  parameterMap: { mouthOpen: { target: 'ParamMouthOpenY', mode: 'set', scale: 1, min: 0, max: 1 } },
  idleConfig: {},
  neutralParams: {},
  parameterSmoothing: {},
}

function fakeFetch(files: Record<string, unknown>) {
  return (async (url: string) => {
    const key = Object.keys(files).find((candidate) => url.endsWith(candidate))
    if (!key) return { ok: false, status: 404, json: async () => ({}) } as Response
    return { ok: true, status: 200, json: async () => files[key] } as Response
  }) as unknown as typeof fetch
}

describe('profile 查找', () => {
  it('候选顺序：soullink.profile.json 在前，<model>.soullink-profile.json 兼容', () => {
    expect(resolveProfileUrls('models/2D/yumi/yumi.model3.json')).toEqual([
      'models/2D/yumi/soullink.profile.json',
      'models/2D/yumi/yumi.soullink-profile.json',
    ])
    expect(resolveProfileUrl('models/foo.model3.json')).toBe('models/soullink.profile.json')
    expect(resolveProfileUrls('nonsense')).toEqual([])
  })

  it('优先读 faust 命名的 profile（cached）', async () => {
    const loaded = await loadProfile({
      modelUrl: 'models/2D/yumi/yumi.model3.json',
      fetch: fakeFetch({ 'soullink.profile.json': MINIMAL }),
    })
    expect(loaded.source).toBe('cached')
    expect(loaded.profile.parameterMap.mouthOpen?.target).toBe('ParamMouthOpenY')
  })

  it('旧命名仍可读（兼容已有宿主）', async () => {
    const loaded = await loadProfile({
      modelUrl: 'models/2D/yumi/yumi.model3.json',
      fetch: fakeFetch({ 'yumi.soullink-profile.json': MINIMAL }),
    })
    expect(loaded.source).toBe('cached')
  })

  it('两个都没有时回退标准映射并记录 warning', async () => {
    const loaded = await loadProfile({
      modelUrl: 'models/yumi.model3.json',
      fetch: fakeFetch({}),
    })
    expect(loaded.source).toBe('fallback')
    expect(loaded.warnings.some((text) => text.includes('未找到 profile'))).toBe(true)
  })

  it('显式 profileUrl 只读那一个', async () => {
    const loaded = await loadProfile({
      modelUrl: 'models/yumi.model3.json',
      profileUrl: 'custom.json',
      fetch: fakeFetch({ 'custom.json': MINIMAL, 'soullink.profile.json': {} }),
    })
    expect(loaded.source).toBe('cached')
  })
})
