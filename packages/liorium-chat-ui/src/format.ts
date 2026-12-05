/** 上下文 pill 的数字格式（Faust `formatTokenCount` 同款：12.3K / 128K）。 */
import type { UsageInfo } from './types'

function compact(value: number): string {
  if (!Number.isFinite(value) || value < 0) return '—'
  if (value < 1000) return String(Math.round(value))
  const units: Array<[number, string]> = [
    [1_000_000_000, 'B'],
    [1_000_000, 'M'],
    [1_000, 'K'],
  ]
  for (const [size, suffix] of units) {
    if (value >= size) {
      const scaled = value / size
      const text = scaled >= 100 ? scaled.toFixed(0) : scaled.toFixed(1)
      return `${text.replace(/\.0$/, '')}${suffix}`
    }
  }
  return String(Math.round(value))
}

/** 单个数字：未知 → `—`。 */
export function formatTokenCount(value?: number | null): string {
  if (value === null || value === undefined) return '—'
  return compact(Number(value))
}

/**
 * 上下文 pill：`12.3K / 128K`。
 * - `usage` 为空 → 空串（宿主隐藏 pill）；
 * - 已用未知 / 压缩后待重报 → `— / 128K`（窗口已知时保留分母）；
 * - 窗口未知 → 只显示已用。
 */
export function formatUsage(usage?: UsageInfo | null): string {
  if (!usage) return ''
  const usedKnown = usage.stale !== true && usage.used !== null && usage.used !== undefined
  const used = usedKnown ? formatTokenCount(usage.used) : '—'
  const window = usage.window && usage.window > 0 ? formatTokenCount(usage.window) : ''
  if (window) return `${used} / ${window}`
  if (!usedKnown) return ''
  return used
}
