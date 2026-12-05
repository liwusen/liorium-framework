// AudioNode / HTMLMediaElement 的 analyser → engine AudioLevelAnalyzer 适配
// 口型增益与 faust 一致：mouth = min(1, rms * 5)
import type { AudioLevelAnalyzer } from '@soullink-emotion/engine'

interface AnalyserLike {
  fftSize?: number
  getByteTimeDomainData?: (data: Uint8Array) => void
  context?: { state?: string } | null
}

/** analyser（getByteTimeDomainData）→ engine AudioLevelAnalyzer；无可用 analyser 时返回 null */
export function createAudioLevelAnalyzer(analyser: AnalyserNode | AnalyserLike | null): AudioLevelAnalyzer | null {
  if (!analyser || typeof analyser.getByteTimeDomainData !== 'function') return null
  const target = analyser
  const data = new Uint8Array(target.fftSize || 2048)
  let peak = 0
  let lastLevel = 0

  function readLevel(): number {
    try {
      target.getByteTimeDomainData?.(data)
      let sum = 0
      for (let i = 0; i < data.length; i += 1) {
        const value = ((data[i] ?? 128) - 128) / 128
        sum += value * value
      }
      lastLevel = Math.min(1, Math.sqrt(sum / data.length) * 5)
    } catch {
      lastLevel = 0
    }
    return lastLevel
  }

  return {
    // engine 每帧先调 getLevel() 再调 getPeak()：getLevel 计算一次，getPeak 复用结果
    getLevel: readLevel,
    // 上升沿峰值 + 缓慢衰减（对齐 soullink 语音峰值重音 accent）
    getPeak() {
      if (lastLevel > peak) peak = lastLevel
      else peak = Math.max(0, peak - 0.04)
      return peak
    },
    isAvailable() {
      try {
        const context = target.context
        return !!(context && context.state && context.state !== 'closed')
      } catch {
        return false
      }
    },
    reset() {
      peak = 0
      lastLevel = 0
    },
  }
}
