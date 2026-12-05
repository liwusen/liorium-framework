// Cubism Core 加载：默认官方 CDN，失败给明确错误，不偷偷回退到别的源（许可与来源必须可控）。
export const DEFAULT_CUBISM_CORE_URL =
  'https://cubism.live2d.com/sdk-web/cubismcore/live2dcubismcore.min.js'

/** 已注入的 URL → 就绪 Promise；同一个 URL 只注入一次 */
const pending = new Map<string, Promise<void>>()

function hasCore(): boolean {
  return typeof window !== 'undefined' && Boolean(window.Live2DCubismCore)
}

/**
 * 确保 `window.Live2DCubismCore` 可用。失败时抛出带 URL 与原因的错误，不做任何自动重试换源。
 */
export function loadCubismCore(coreUrl: string = DEFAULT_CUBISM_CORE_URL): Promise<void> {
  if (typeof window === 'undefined' || typeof document === 'undefined') {
    return Promise.reject(new Error('加载 Cubism Core 需要浏览器环境（缺少 window/document）'))
  }
  if (hasCore()) return Promise.resolve()
  const url = String(coreUrl || DEFAULT_CUBISM_CORE_URL)
  const cached = pending.get(url)
  if (cached) return cached

  const { promise, resolve, reject } = Promise.withResolvers<void>()
  const script = document.createElement('script')
  script.src = url
  script.async = true
  script.onload = () => {
    if (hasCore()) resolve()
    else {
      pending.delete(url)
      reject(
        new Error(
          `Cubism Core 脚本已加载但 window.Live2DCubismCore 不存在：${url}（请确认 cubismCoreUrl 指向官方 core 脚本）`,
        ),
      )
    }
  }
  script.onerror = () => {
    pending.delete(url)
    reject(new Error(`Cubism Core 加载失败：无法获取 ${url}。请检查网络或通过 cubismCoreUrl 指定本地 core 脚本`))
  }
  document.head.appendChild(script)
  pending.set(url, promise)
  return promise
}
