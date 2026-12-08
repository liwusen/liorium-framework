import type { NodeInfo } from '../types'

export function joinPath(parent: string, name: string): string {
  const base = parent === '/' ? '' : parent.replace(/\/+$/, '')
  return `${base}/${name.replace(/^\/+/, '')}`
}

export function parentPath(path: string): string {
  if (!path || path === '/') return '/'
  const trimmed = path.replace(/\/+$/, '')
  const index = trimmed.lastIndexOf('/')
  return index <= 0 ? '/' : trimmed.slice(0, index)
}

export function formatSize(size: number | null | undefined): string {
  if (size === null || size === undefined) return '—'
  if (size < 1024) return `${size} B`
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KiB`
  return `${(size / (1024 * 1024)).toFixed(2)} MiB`
}

export function editorLanguage(node: NodeInfo | null): 'text' | 'json' | 'markdown' {
  const name = node?.name.toLowerCase() ?? ''
  if (name.endsWith('.json')) return 'json'
  if (name.endsWith('.md') || name.endsWith('.markdown')) return 'markdown'
  return 'text'
}

export function base64ToBlob(base64: string, mime: string): Blob {
  const raw = atob(base64)
  const bytes = new Uint8Array(raw.length)
  for (let index = 0; index < raw.length; index += 1) bytes[index] = raw.charCodeAt(index)
  return new Blob([bytes], { type: mime || 'application/octet-stream' })
}

export function downloadBase64(base64: string, mime: string, filename: string): void {
  const url = URL.createObjectURL(base64ToBlob(base64, mime))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}

export function downloadText(text: string, filename: string): void {
  const url = URL.createObjectURL(new Blob([text], { type: 'text/plain;charset=utf-8' }))
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = filename
  anchor.click()
  window.setTimeout(() => URL.revokeObjectURL(url), 1000)
}
