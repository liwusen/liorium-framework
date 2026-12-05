/** 浮动组件的位置：视口约束 + `liorium.avatar.<conv>.<key>` 持久化。 */
import type { Point } from './types'

export interface Size {
  width: number
  height: number
}

export interface Viewport {
  width: number
  height: number
}

const STORAGE_PREFIX = 'liorium.avatar.'

/** 位置约束：整块留在视口内（允许 `margin` 的贴边内缩）。 */
export function clampToViewport(
  point: Point,
  size: Size,
  viewport: Viewport,
  margin = 8,
): Point {
  const maxX = Math.max(margin, viewport.width - size.width - margin)
  const maxY = Math.max(margin, viewport.height - size.height - margin)
  return {
    x: Math.min(Math.max(point.x, margin), maxX),
    y: Math.min(Math.max(point.y, margin), maxY),
  }
}

function readPoint(raw: string | null): Point | null {
  if (!raw) return null
  try {
    const data = JSON.parse(raw) as { x?: unknown; y?: unknown }
    if (typeof data.x !== 'number' || typeof data.y !== 'number') return null
    if (!Number.isFinite(data.x) || !Number.isFinite(data.y)) return null
    return { x: data.x, y: data.y }
  } catch {
    return null
  }
}

/** 会话级 localStorage：`liorium.avatar.<conversation>.<key>`。 */
export interface SessionStore {
  key(name: string): string
  read(name: string): string | null
  write(name: string, value: string): void
  readPoint(name: string): Point | null
  writePoint(name: string, point: Point): void
  readNumber(name: string): number | null
  writeNumber(name: string, value: number): void
  clear(name: string): void
}

export function createSessionStore(
  conversation: string,
  storage: Pick<Storage, 'getItem' | 'setItem' | 'removeItem'> | null = defaultStorage(),
): SessionStore {
  const safe = String(conversation || 'default').replace(/[^\w.@-]+/g, '_')
  const prefix = `${STORAGE_PREFIX}${safe}.`
  const read = (name: string): string | null => {
    if (!storage) return null
    try {
      return storage.getItem(prefix + name)
    } catch {
      return null
    }
  }
  const write = (name: string, value: string): void => {
    if (!storage) return
    try {
      storage.setItem(prefix + name, value)
    } catch {
      // 隐私模式：位置只在本次会话生效。
    }
  }
  return {
    key: (name: string) => prefix + name,
    read,
    write,
    readPoint: (name: string) => readPoint(read(name)),
    writePoint(name: string, point: Point): void {
      write(name, JSON.stringify({ x: Math.round(point.x), y: Math.round(point.y) }))
    },
    readNumber(name: string): number | null {
      const raw = read(name)
      if (raw === null || raw.trim() === '') return null
      const value = Number(raw)
      return Number.isFinite(value) ? value : null
    },
    writeNumber(name: string, value: number): void {
      if (Number.isFinite(value)) write(name, String(value))
    },
    clear(name: string): void {
      try {
        storage?.removeItem(prefix + name)
      } catch {
        // ignore
      }
    },
  }
}

function defaultStorage(): Pick<Storage, 'getItem' | 'setItem' | 'removeItem'> | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage
  } catch {
    return null
  }
}
