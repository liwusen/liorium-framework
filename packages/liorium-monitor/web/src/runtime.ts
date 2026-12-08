/**
 * 页面运行期事实：挂载前缀、token 与端点 URL。
 * 一律相对当前文档解析，因此 Gateway 的 `/f/monitor/<conversation>/` 与测试根路径都能工作。
 */
export interface MonitorRuntime {
  readonly base: URL
  readonly token: string
  api(path: string): string
  ws(path: string): string
}

const TOKEN_KEY = 'liorium.monitor.token'

function defaultStorage(): Pick<Storage, 'getItem' | 'setItem'> | null {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage
  } catch {
    return null
  }
}

function readToken(href: string, stored: string | null | undefined): string {
  try {
    const url = new URL(href)
    const token = url.searchParams.get('token')
    if (token) return token
  } catch {
    // 测试里的相对 href：退回 sessionStorage。
  }
  return stored ?? ''
}

export function resolveRuntime(
  href: string,
  storage: Pick<Storage, 'getItem' | 'setItem'> | null | undefined = defaultStorage(),
): MonitorRuntime {
  const token = readToken(href, storage?.getItem(TOKEN_KEY))
  if (token && storage) {
    try {
      storage.setItem(TOKEN_KEY, token)
    } catch {
      // 隐私模式：忽略写入失败，token 仍在内存里。
    }
  }
  const base = new URL('.', href)
  return {
    base,
    token,
    api(path: string): string {
      return new URL(path.replace(/^\/+/, ''), base).toString()
    },
    ws(path: string): string {
      const url = new URL(path.replace(/^\/+/, ''), base)
      url.protocol = url.protocol === 'https:' ? 'wss:' : 'ws:'
      if (token) url.searchParams.set('token', token)
      return url.toString()
    },
  }
}

/** 页面加载成功后从地址栏移除 token，避免被复制到截图/历史记录里。 */
export function stripTokenFromUrl(href: string): void {
  try {
    const url = new URL(href)
    if (!url.searchParams.has('token')) return
    url.searchParams.delete('token')
    const next = `${url.pathname}${url.search}${url.hash}`
    window.history.replaceState(null, '', next)
  } catch {
    // 非浏览器环境 / about:blank：忽略。
  }
}
