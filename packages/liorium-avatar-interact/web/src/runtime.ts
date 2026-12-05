/**
 * live 页面的运行期事实：页面挂载前缀、token 与端点 URL。
 *
 * 页面既可以挂在 gateway 的 `/f/avatar/<conversation>/` 下，也可以由
 * `liorium-avatar` 独立进程直接服务；两种情况都靠"相对当前文档"解析端点，
 * 不硬编码任何前缀。
 */

export interface LiveRuntime {
  /** 页面所在目录（末尾带 `/`），用于拼相对端点。 */
  readonly base: URL
  /** 会话级 token：`?token=` 优先，其次 sessionStorage，最后空串。 */
  readonly token: string
  /** API 端点绝对路径（同源）。 */
  api(path: string): string
  /** WebSocket 端点 URL（带 token 查询串）。 */
  ws(path: string): string
}

const TOKEN_KEY = 'liorium.avatar.token'

function normalizeBase(href: string): URL {
  // 去掉查询串与 hash：`new URL('.', href)` 只保留目录。
  return new URL('.', href)
}

function readToken(href: string, stored: string | null | undefined): string {
  try {
    const url = new URL(href)
    const token = url.searchParams.get('token')
    if (token) return token
  } catch {
    // href 不是绝对 URL（测试里常见）：退回存储值。
  }
  return stored ?? ''
}

/**
 * 解析运行期参数。`storage` 默认用 `sessionStorage`（刷新页面仍能带上 token，
 * 关掉标签页即失效）；非浏览器环境传 `null` 关闭持久化。
 */
export function resolveRuntime(
  href: string,
  storage: Pick<Storage, 'getItem' | 'setItem'> | null | undefined = defaultStorage(),
): LiveRuntime {
  const token = readToken(href, storage?.getItem(TOKEN_KEY))
  if (token && storage) {
    try {
      storage.setItem(TOKEN_KEY, token)
    } catch {
      // 隐私模式下写入可能抛错：token 仍在内存里，忽略。
    }
  }
  const base = normalizeBase(href)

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

function defaultStorage(): Pick<Storage, 'getItem' | 'setItem'> | null {
  try {
    return typeof sessionStorage === 'undefined' ? null : sessionStorage
  } catch {
    return null
  }
}
