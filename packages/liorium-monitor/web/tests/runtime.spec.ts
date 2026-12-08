import { describe, expect, it } from 'vitest'
import { resolveRuntime } from '../src/runtime'

class MemoryStorage {
  private readonly map = new Map<string, string>()

  getItem(key: string): string | null {
    return this.map.get(key) ?? null
  }

  setItem(key: string, value: string): void {
    this.map.set(key, value)
  }
}

describe('resolveRuntime', () => {
  it('prefers query token and persists it', () => {
    const storage = new MemoryStorage()
    const runtime = resolveRuntime('https://example.test/f/monitor/alice/?token=abc', storage)
    expect(runtime.token).toBe('abc')
    expect(storage.getItem('liorium.monitor.token')).toBe('abc')
    expect(runtime.api('api/rpc')).toBe('https://example.test/f/monitor/alice/api/rpc')
    expect(runtime.ws('ws')).toBe('wss://example.test/f/monitor/alice/ws?token=abc')
  })

  it('falls back to session storage and handles http', () => {
    const storage = new MemoryStorage()
    storage.setItem('liorium.monitor.token', 'stored')
    const runtime = resolveRuntime('http://127.0.0.1:8080/f/monitor/alice/', storage)
    expect(runtime.token).toBe('stored')
    expect(runtime.ws('/ws')).toBe('ws://127.0.0.1:8080/f/monitor/alice/ws?token=stored')
  })

  it('works without storage', () => {
    const runtime = resolveRuntime('http://localhost:1/f/monitor/a/?token=', null)
    expect(runtime.token).toBe('')
    expect(runtime.ws('ws')).toBe('ws://localhost:1/f/monitor/a/ws')
  })
})
