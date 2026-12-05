import { describe, expect, it } from 'vitest'
import { resolveRuntime } from '../src/runtime'

function memoryStorage(initial: Record<string, string> = {}) {
  const map = new Map(Object.entries(initial))
  return {
    getItem: (key: string) => map.get(key) ?? null,
    setItem: (key: string, value: string) => {
      map.set(key, value)
    },
  }
}

describe('resolveRuntime', () => {
  it('挂在 /f 前缀下时端点保持相对前缀', () => {
    const runtime = resolveRuntime('http://127.0.0.1:8080/f/avatar/alice/?token=abc', null)
    expect(runtime.token).toBe('abc')
    expect(runtime.api('tts')).toBe('http://127.0.0.1:8080/f/avatar/alice/tts')
    expect(runtime.api('/api/models')).toBe('http://127.0.0.1:8080/f/avatar/alice/api/models')
  })

  it('WS 端点换协议并带上 token', () => {
    const runtime = resolveRuntime('http://127.0.0.1:8080/f/avatar/alice/?token=abc', null)
    const url = new URL(runtime.ws('ws'))
    expect(url.protocol).toBe('ws:')
    expect(url.pathname).toBe('/f/avatar/alice/ws')
    expect(url.searchParams.get('token')).toBe('abc')
  })

  it('https 页面用 wss', () => {
    const runtime = resolveRuntime('https://example.com/f/a/?token=t', null)
    expect(runtime.ws('vad').startsWith('wss://')).toBe(true)
  })

  it('查询串没有 token 时退回 sessionStorage', () => {
    const storage = memoryStorage({ 'liorium.avatar.token': 'stored' })
    const runtime = resolveRuntime('http://host/f/a/', storage)
    expect(runtime.token).toBe('stored')
    expect(new URL(runtime.ws('ws')).searchParams.get('token')).toBe('stored')
  })

  it('新 token 写回 sessionStorage', () => {
    const storage = memoryStorage()
    resolveRuntime('http://host/f/a/?token=fresh', storage)
    expect(storage.getItem('liorium.avatar.token')).toBe('fresh')
  })

  it('没有任何 token 时 WS 不带查询串', () => {
    const runtime = resolveRuntime('http://host/', null)
    expect(runtime.token).toBe('')
    expect(new URL(runtime.ws('ws')).search).toBe('')
  })
})
