// profile 加载 / 校验 / 回退。
// 优先模型同目录的 `<model>.soullink-profile.json`；缺失或校验失败时用标准参数映射回退，
// 保证呼吸 / 眨眼 / 注视 / 头部 / 身体微动 / 口型始终可用。
import { migrateProfile, validateModelProfile } from '@soullink-emotion/engine/internal'
import type { ModelCapabilities, ModelProfile, ParameterMapRule } from '@soullink-emotion/engine'
import type { ProfileSource } from './types'

const EMPTY_CAPABILITIES: ModelCapabilities = {
  headControl: false,
  bodyControl: false,
  eyeBlink: false,
  eyeSmile: false,
  gazeControl: false,
  mouthOpen: false,
  mouthSmile: false,
  browControl: false,
  blush: false,
  tear: false,
  sweat: false,
  breath: false,
}

/** 标准 Cubism 参数映射（参数不存在时 core 忽略，无副作用） */
export const STANDARD_FALLBACK_MAP: Record<string, ParameterMapRule> = {
  eyeOpen: { targets: ['ParamEyeLOpen', 'ParamEyeROpen'], mode: 'set', scale: 1, min: 0, max: 1.2 },
  eyeBlinkL: { target: 'ParamEyeLOpen', mode: 'subtract', scale: 1, min: 0, max: 1.2 },
  eyeBlinkR: { target: 'ParamEyeROpen', mode: 'subtract', scale: 1, min: 0, max: 1.2 },
  eyeSquint: { targets: ['ParamEyeLOpen', 'ParamEyeROpen'], mode: 'subtract', scale: 0.22, min: 0, max: 1.2 },
  gazeX: { target: 'ParamEyeBallX', mode: 'set', scale: 1, min: -1, max: 1 },
  gazeY: { target: 'ParamEyeBallY', mode: 'set', scale: 1, min: -1, max: 1 },
  headX: { target: 'ParamAngleX', mode: 'set', scale: 30, min: -30, max: 30 },
  headY: { target: 'ParamAngleY', mode: 'set', scale: 30, min: -30, max: 30 },
  headZ: { target: 'ParamAngleZ', mode: 'set', scale: 30, min: -30, max: 30 },
  bodyX: { target: 'ParamBodyAngleX', mode: 'set', scale: 12, min: -12, max: 12 },
  bodyY: { target: 'ParamBodyAngleY', mode: 'set', scale: 12, min: -12, max: 12 },
  bodyZ: { target: 'ParamBodyAngleZ', mode: 'set', scale: 12, min: -12, max: 12 },
  mouthSmile: { target: 'ParamMouthForm', mode: 'set', scale: 1, min: -1, max: 1 },
  mouthFrown: { target: 'ParamMouthForm', mode: 'subtract', scale: 1, min: -1, max: 1 },
  mouthOpen: { target: 'ParamMouthOpenY', mode: 'set', scale: 1, min: 0, max: 1 },
  browInnerUp: { targets: ['ParamBrowLY', 'ParamBrowRY'], mode: 'set', scale: 1, min: -1, max: 1 },
  browOuterUp: { targets: ['ParamBrowLAngle', 'ParamBrowRAngle'], mode: 'set', scale: 0.9, min: -1, max: 1 },
  browDown: { targets: ['ParamBrowLForm', 'ParamBrowRForm'], mode: 'set', scale: -0.85, min: -1, max: 1 },
  blush: { target: 'ParamCheek', mode: 'set', scale: 1, min: 0, max: 1 },
  breath: { target: 'ParamBreath', mode: 'set', scale: 1, min: 0, max: 1 },
}

/** 为标准模型补齐缺失的标准键映射（参数不存在的模型由 core 忽略） */
export function withStandardFallbackMappings(profile: ModelProfile | null | undefined): {
  profile: ModelProfile
  added: number
} {
  const map: Record<string, ParameterMapRule> = { ...(profile?.parameterMap ?? {}) }
  let added = 0
  for (const [key, rule] of Object.entries(STANDARD_FALLBACK_MAP)) {
    if (map[key] === undefined) {
      map[key] = rule
      added += 1
    }
  }
  const base: ModelProfile = profile ?? deriveFallbackProfile('fallback')
  return { profile: { ...base, parameterMap: map }, added }
}

/** 校验（含 schema 迁移）；返回 { ok, profile?, errors? } */
export function validateProfileObject(raw: unknown): {
  ok: boolean
  profile?: ModelProfile
  errors?: string[]
  warnings?: string[]
} {
  if (!raw || typeof raw !== 'object' || Array.isArray(raw)) {
    return { ok: false, errors: ['profile 必须是 JSON 对象'] }
  }
  try {
    const migrated = migrateProfile(raw)
    const result = validateModelProfile(migrated.profile)
    if (result.ok) return { ok: true, profile: result.profile, warnings: result.warnings || [] }
    return { ok: false, errors: result.errors || ['profile 校验失败'] }
  } catch (error) {
    return { ok: false, errors: [error instanceof Error ? error.message : String(error)] }
  }
}

/** 回退 profile：含标准参数映射，保证生命力在无生成 profile 时仍工作 */
export function deriveFallbackProfile(modelId: string): ModelProfile {
  const id = String(modelId || 'fallback')
  return {
    modelId: id,
    displayName: id,
    version: '1.0.0',
    modelPath: id,
    schemaVersion: 2,
    capabilities: { ...EMPTY_CAPABILITIES },
    parameterMap: { ...STANDARD_FALLBACK_MAP },
    idleConfig: {
      breath: [0.5, 1.0],
      eyeOpen: [0.9, 1.0],
      gazeX: [-0.15, 0.15],
      gazeY: [-0.1, 0.1],
      headX: [-3, 3],
      headY: [-3, 3],
      bodyX: [-1.5, 1.5],
      bodyY: [-1, 1],
    },
    neutralParams: {},
    parameterSmoothing: {},
  }
}

/**
 * 模型 URL → profile 候选地址，按优先级：
 *
 * 1. `<dir>/soullink.profile.json` —— FaustBot / `@soullink-emotion/profile-generator`
 *    的约定（生成器直接写这个文件名）；
 * 2. `<dir>/<model>.soullink-profile.json` —— 早期版本的约定，保留兼容。
 */
export function resolveProfileUrls(modelUrl: string): string[] {
  const match = /^(.*)\.(?:model3|model)\.json(?:[?#].*)?$/i.exec(String(modelUrl || ''))
  const base = match?.[1]
  if (!base) return []
  const dir = base.includes('/') ? base.slice(0, base.lastIndexOf('/') + 1) : ''
  return [`${dir}soullink.profile.json`, `${base}.soullink-profile.json`]
}

/** 首选 profile 地址（faust 约定）；无法识别时返回 null */
export function resolveProfileUrl(modelUrl: string): string | null {
  return resolveProfileUrls(modelUrl)[0] ?? null
}

/** 从模型 URL 提取目录名，作为回退 profile 的 modelId */
export function modelIdFromUrl(modelUrl: string): string {
  const clean = String(modelUrl || '').split(/[?#]/)[0] ?? ''
  const segments = clean.split('/').filter(Boolean)
  const file = segments.pop() ?? ''
  return file.replace(/\.(?:model3|model)\.json$/i, '') || segments.pop() || 'fallback'
}

async function fetchJson(url: string, fetcher: typeof fetch): Promise<unknown | null> {
  try {
    const response = await fetcher(url)
    if (!response.ok) return null
    return (await response.json()) as unknown
  } catch {
    return null
  }
}

export interface LoadProfileOptions {
  modelUrl: string
  /** 显式 profile 地址；为空时用模型同目录约定名 */
  profileUrl?: string
  /** 宿主预生成的 profile（profile-generator 产物），优先于约定文件 */
  generated?: ModelProfile | null
  fetch?: typeof fetch
}

export interface LoadedProfile {
  profile: ModelProfile
  source: ProfileSource
  warnings: string[]
}

/**
 * 加载 profile：generated（宿主提供）> cached（同目录 profile 文件）> fallback（标准映射）。
 * 校验失败时记录 warning 并回退，绝不因为 profile 缺失而拒绝渲染。
 */
export async function loadProfile(options: LoadProfileOptions): Promise<LoadedProfile> {
  const warnings: string[] = []
  const modelId = modelIdFromUrl(options.modelUrl)

  if (options.generated) {
    const checked = validateProfileObject(options.generated)
    if (checked.ok && checked.profile) {
      return { profile: withStandardFallbackMappings(checked.profile).profile, source: 'generated', warnings }
    }
    warnings.push(`预生成 profile 校验失败：${(checked.errors || []).join('; ')}`)
  }

  const fetcher = options.fetch ?? (typeof fetch === 'function' ? fetch : null)
  const candidates = options.profileUrl
    ? [options.profileUrl]
    : resolveProfileUrls(options.modelUrl)
  if (!candidates.length) {
    warnings.push('模型 URL 无法推导 profile 路径，使用标准映射回退')
    return { profile: deriveFallbackProfile(modelId), source: 'fallback', warnings }
  }
  if (!fetcher) {
    warnings.push('当前环境没有 fetch，使用标准映射回退')
    return { profile: deriveFallbackProfile(modelId), source: 'fallback', warnings }
  }

  for (const url of candidates) {
    const raw = await fetchJson(url, fetcher)
    if (raw === null) continue
    const checked = validateProfileObject(raw)
    if (!checked.ok || !checked.profile) {
      warnings.push(`profile 校验失败：${url}: ${(checked.errors || []).join('; ')}`)
      continue
    }
    return {
      profile: withStandardFallbackMappings(checked.profile).profile,
      source: 'cached',
      warnings,
    }
  }
  warnings.push(`未找到 profile 文件：${candidates.join(' / ')}（使用标准映射回退）`)
  return { profile: deriveFallbackProfile(modelId), source: 'fallback', warnings }
}
