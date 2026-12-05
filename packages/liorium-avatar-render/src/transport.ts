// 传输层：默认 WebSocket（指数退避自动重连），宿主也可注入自定义桥（Electron IPC / postMessage / 测试桩）。
import type { AvatarTransport } from './types'

type MessageHandler = (message: unknown) => void
type CloseHandler = () => void
type OpenHandler = () => void

interface HandlerSet<T> {
  add(handler: T): () => void
  forEach(callback: (handler: T) => void): void
  clear(): void
  readonly size: number
}

function createHandlerSet<T>(): HandlerSet<T> {
  const handlers = new Set<T>()
  return {
    add(handler) {
      handlers.add(handler)
      return () => handlers.delete(handler)
    },
    forEach(callback) {
      handlers.forEach(callback)
    },
    clear() {
      handlers.clear()
    },
    get size() {
      return handlers.size
    },
  }
}

export interface WebSocketTransportOptions {
  /** 断线自动重连（默认 true）；close() 之后不再重连 */
  reconnect?: boolean
  /** 首次重连延迟（毫秒，默认 500） */
  minDelayMs?: number
  /** 重连延迟上限（毫秒，默认 8000） */
  maxDelayMs?: number
  /** 退避倍数（默认 2） */
  factor?: number
  /** 注入 WebSocket 实现（测试 / 非浏览器环境） */
  WebSocketImpl?: typeof WebSocket
  /** 打开后先发送的首帧（例如 {type:"hello",version:1,client:"web"}） */
  hello?: unknown
  logger?: Pick<Console, 'warn'>
}

/**
 * WebSocket 传输：JSON 编解码；`send` 在连接未就绪时排队（最多 16 条，超出丢最旧）。
 * 非主动关闭会触发 `onClose` 回调，让上层做重连后的能力重报。
 */
export class WebSocketTransport implements AvatarTransport {
  private readonly url: string
  private readonly options: Required<Omit<WebSocketTransportOptions, 'WebSocketImpl' | 'hello' | 'logger'>>
  private readonly WebSocketImpl: typeof WebSocket | null
  private readonly queue: unknown[] = []
  private socket: WebSocket | null = null
  private readonly messageHandlers = createHandlerSet<MessageHandler>()
  private readonly closeHandlers = createHandlerSet<CloseHandler>()
  private readonly openHandlers = createHandlerSet<OpenHandler>()
  private reconnectAttempts = 0
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private closedByUser = false
  private readonly hello: unknown
  private readonly logger: Pick<Console, 'warn'>

  constructor(url: string, options: WebSocketTransportOptions = {}) {
    this.url = String(url || '')
    this.options = {
      reconnect: options.reconnect !== false,
      minDelayMs: Math.max(0, Number(options.minDelayMs ?? 500)),
      maxDelayMs: Math.max(0, Number(options.maxDelayMs ?? 8000)),
      factor: Math.max(1, Number(options.factor ?? 2)),
    }
    this.WebSocketImpl =
      options.WebSocketImpl ?? (typeof WebSocket === 'function' ? WebSocket : null)
    this.hello = options.hello ?? null
    this.logger = options.logger ?? console
    this.connect()
  }

  send(message: unknown): void {
    if (this.socket && this.socket.readyState === 1) {
      try {
        this.socket.send(JSON.stringify(message))
        return
      } catch (error) {
        this.logger.warn('[avatar:transport] 发送失败', error)
      }
    }
    this.queue.push(message)
    if (this.queue.length > 16) this.queue.shift()
  }

  onMessage(handler: MessageHandler): () => void {
    return this.messageHandlers.add(handler)
  }

  onClose(handler: CloseHandler): () => void {
    return this.closeHandlers.add(handler)
  }

  onOpen(handler: OpenHandler): () => void {
    return this.openHandlers.add(handler)
  }

  /** 当前连接是否就绪 */
  get isOpen(): boolean {
    return this.socket?.readyState === 1
  }

  close(): void {
    this.closedByUser = true
    if (this.reconnectTimer !== null) {
      clearTimeout(this.reconnectTimer)
      this.reconnectTimer = null
    }
    try {
      this.socket?.close()
    } catch {
      // 忽略
    }
    this.socket = null
    this.queue.length = 0
    this.messageHandlers.clear()
    this.closeHandlers.clear()
    this.openHandlers.clear()
  }

  private connect(): void {
    const Impl = this.WebSocketImpl
    if (!Impl) {
      this.logger.warn('[avatar:transport] 当前环境没有 WebSocket，无法连接', this.url)
      return
    }
    let socket: WebSocket
    try {
      socket = new Impl(this.url)
    } catch (error) {
      this.logger.warn('[avatar:transport] WebSocket 创建失败', error)
      this.scheduleReconnect()
      return
    }
    this.socket = socket

    socket.onopen = () => {
      this.reconnectAttempts = 0
      if (this.hello !== null) {
        try {
          socket.send(JSON.stringify(this.hello))
        } catch {
          // 忽略
        }
      }
      this.flushQueue()
      this.openHandlers.forEach((handler) => handler())
    }

    socket.onmessage = (event: MessageEvent) => {
      const data = (event as MessageEvent<unknown>).data
      if (typeof data !== 'string') return
      let parsed: unknown
      try {
        parsed = JSON.parse(data)
      } catch {
        this.logger.warn('[avatar:transport] 收到非 JSON 消息，已忽略')
        return
      }
      this.messageHandlers.forEach((handler) => handler(parsed))
    }

    socket.onerror = () => {
      // 具体原因由 onclose 统一处理（浏览器不给 error 细节）
    }

    socket.onclose = () => {
      this.socket = null
      if (this.closedByUser) return
      this.closeHandlers.forEach((handler) => handler())
      this.scheduleReconnect()
    }
  }

  private flushQueue(): void {
    const socket = this.socket
    if (!socket) return
    while (this.queue.length) {
      const message = this.queue.shift()
      try {
        socket.send(JSON.stringify(message))
      } catch (error) {
        this.logger.warn('[avatar:transport] 重连后补发失败', error)
        break
      }
    }
  }

  private scheduleReconnect(): void {
    if (!this.options.reconnect || this.closedByUser || this.reconnectTimer !== null) return
    const delay = Math.min(
      this.options.maxDelayMs,
      this.options.minDelayMs * Math.pow(this.options.factor, this.reconnectAttempts),
    )
    this.reconnectAttempts += 1
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null
      if (!this.closedByUser) this.connect()
    }, delay)
  }
}

export interface CustomTransportOptions {
  /** 出站：把消息交给宿主的桥（IPC / postMessage / 测试桩） */
  send: (message: unknown) => void
  /** 入站：注册订阅，返回取消订阅函数；宿主收到消息时调用 dispatch(message) */
  subscribe?: (dispatch: (message: unknown) => void) => (() => void) | void
  /** 主动关闭时清理桥 */
  close?: () => void
}

export interface CustomTransport extends AvatarTransport {
  /** 宿主把入站消息投递进来（也可用 subscribe 的 dispatch） */
  push(message: unknown): void
  /** 宿主通知连接断开 */
  notifyClose(): void
  /** 宿主通知连接就绪 */
  notifyOpen(): void
}

/** 自定义桥传输：Electron IPC / postMessage / 测试桩都能接 */
export function createCustomTransport(options: CustomTransportOptions): CustomTransport {
  const messageHandlers = createHandlerSet<MessageHandler>()
  const closeHandlers = createHandlerSet<CloseHandler>()
  const openHandlers = createHandlerSet<OpenHandler>()
  let unsubscribe: (() => void) | void

  const dispatch = (message: unknown): void => {
    messageHandlers.forEach((handler) => handler(message))
  }

  if (options.subscribe) {
    const result = options.subscribe(dispatch)
    if (typeof result === 'function') unsubscribe = result
  }

  return {
    send(message) {
      options.send(message)
    },
    onMessage(handler) {
      return messageHandlers.add(handler)
    },
    onClose(handler) {
      return closeHandlers.add(handler)
    },
    onOpen(handler) {
      return openHandlers.add(handler)
    },
    close() {
      if (typeof unsubscribe === 'function') unsubscribe()
      unsubscribe = undefined
      messageHandlers.clear()
      closeHandlers.clear()
      openHandlers.clear()
      options.close?.()
    },
    push: dispatch,
    notifyClose() {
      closeHandlers.forEach((handler) => handler())
    },
    notifyOpen() {
      openHandlers.forEach((handler) => handler())
    },
  }
}
