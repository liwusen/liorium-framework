import type { MonitorRuntime } from './runtime'

export class RpcError extends Error {
  readonly type: string

  constructor(type: string, message: string) {
    super(message)
    this.name = 'RpcError'
    this.type = type
  }
}

interface RpcEnvelope {
  ok?: boolean
  result?: unknown
  error?: { type?: string; message?: string }
}

export type RpcCaller = <T = unknown>(
  action: string,
  params?: Record<string, unknown>,
) => Promise<T>

export function createRpc(runtime: MonitorRuntime): RpcCaller {
  return async function rpc<T = unknown>(
    action: string,
    params: Record<string, unknown> = {},
  ): Promise<T> {
    const headers: Record<string, string> = { 'content-type': 'application/json' }
    if (runtime.token) headers.authorization = `Bearer ${runtime.token}`
    const response = await fetch(runtime.api('api/rpc'), {
      method: 'POST',
      credentials: 'same-origin',
      headers,
      body: JSON.stringify({ action, params }),
    })
    if (!response.ok) {
      throw new RpcError(`HTTP ${response.status}`, response.statusText || 'request failed')
    }
    const payload = (await response.json()) as RpcEnvelope
    if (!payload.ok) {
      throw new RpcError(
        payload.error?.type || 'RpcError',
        payload.error?.message || 'request failed',
      )
    }
    return payload.result as T
  }
}
