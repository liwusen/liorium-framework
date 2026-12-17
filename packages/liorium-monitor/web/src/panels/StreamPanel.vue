<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import EmptyState from '../components/ui/EmptyState.vue'
import StatusBadge from '../components/ui/StatusBadge.vue'
import type { RpcCaller } from '../rpc'
import {
  deliveryCount,
  formatDateTime,
  formatDuration,
  formatTime,
  formatTimecode,
  segmentAsrText,
  streamInputEvents,
  timelineBlocks,
  timelineRange,
  type StreamDetail,
  type StreamOverview,
  type StreamSegment,
  type StreamSegmentIndex,
  type StreamWatchSummary,
} from '../stores/stream'
import type { EventFrame, ReadResult } from '../types'

const props = defineProps<{
  rpc: RpcCaller
  refreshTick: number
  frames: EventFrame[]
  active: boolean
}>()

const overview = ref<StreamOverview | null>(null)
const selectedKind = ref<'watch' | 'result'>('watch')
const selectedId = ref('')
const detail = ref<StreamDetail | null>(null)
const selectedSegmentId = ref('')
const segmentDetail = ref<StreamSegment | null>(null)
const selectedFrameIndex = ref(0)
const viewMode = ref<'contact' | 'frame' | 'full'>('contact')
const followLive = ref(true)
const autoRefresh = ref(true)
const summaryExpanded = ref(false)
const selectionTouched = ref(false)
const loading = ref(false)
const detailLoading = ref(false)
const segmentLoading = ref(false)
const error = ref('')
const detailError = ref('')
const lastUpdated = ref('')
const assets = ref<Record<string, string>>({})
const assetErrors = ref<Record<string, string>>({})
const pendingAssets = new Set<string>()
let pollTimer = 0
let overviewBusy = false
let detailToken = 0
let previousLatest = ''
let segmentToken = 0
let lastSegmentAt = 0

const watches = computed(() => overview.value?.watches ?? [])
const results = computed(() => overview.value?.results ?? [])
const segments = computed<StreamSegmentIndex[]>(() => detail.value?.segments ?? [])
const selectedWatch = computed<StreamWatchSummary | null>(() => {
  if (selectedKind.value !== 'watch') return null
  return watches.value.find((watch) => watch.watch_id === selectedId.value) ?? null
})
const watchStatus = computed<StreamWatchSummary | null>(() =>
  selectedKind.value === 'watch' ? detail.value?.status ?? selectedWatch.value : null,
)
const manifest = computed(() => detail.value?.manifest ?? {})
const deckState = computed(() =>
  selectedKind.value === 'watch' ? watchStatus.value?.state ?? 'unknown' : 'done',
)
const selectedIndex = computed<StreamSegmentIndex | null>(() => {
  const list = segments.value
  return (
    list.find((segment) => segment.segment_id === selectedSegmentId.value) ??
    list[list.length - 1] ??
    null
  )
})
const selectedSegment = computed<StreamSegment | null>(() =>
  segmentDetail.value?.segment_id === selectedIndex.value?.segment_id
    ? segmentDetail.value
    : null,
)
const hasFullResolution = computed(
  () => (selectedIndex.value?.full_resolution_count ?? 0) > 0,
)
const fullResolutionCount = computed(() => selectedIndex.value?.full_resolution_count ?? 0)
const selectedFrame = computed(() => {
  const frames = selectedSegment.value?.frames ?? []
  const index = Math.min(Math.max(0, selectedFrameIndex.value), Math.max(0, frames.length - 1))
  return frames[index] ?? null
})
const selectedUri = computed(() => {
  if (viewMode.value === 'full') return selectedFrame.value?.full_resolution_uri ?? ''
  if (viewMode.value === 'frame') return selectedFrame.value?.uri ?? ''
  return (
    selectedSegment.value?.contact_sheet_uri ??
    selectedSegment.value?.frames[0]?.uri ??
    ''
  )
})
const selectedImage = computed(() => (selectedUri.value ? assets.value[selectedUri.value] ?? '' : ''))
const selectedImageError = computed(() =>
  selectedUri.value ? assetErrors.value[selectedUri.value] ?? '' : '',
)
const range = computed(() => timelineRange(segments.value))
const blocks = computed(() => timelineBlocks(segments.value))
const rangeLabel = computed(() =>
  range.value.end > range.value.start
    ? `${formatTimecode(range.value.start)} → ${formatTimecode(range.value.end)}`
    : '等待第一段',
)
const latestSegmentId = computed(() => segments.value[segments.value.length - 1]?.segment_id ?? '')
const inputEvents = computed(() => streamInputEvents(props.frames, 120))
const liveEvents = computed(() => {
  if (selectedKind.value !== 'watch') return []
  const list = inputEvents.value
  if (selectedId.value) return list.filter((event) => event.watchId === selectedId.value).slice(0, 16)
  return list.slice(0, 16)
})
const sourceEvents = computed(() => [...(watchStatus.value?.events ?? [])].reverse().slice(0, 8))
const pipeline = computed(() => {
  const watch = watchStatus.value
  const state = watch?.state ?? (selectedKind.value === 'result' ? 'ended' : 'idle')
  const asr = watch?.asr_status ?? (segments.value.length ? 'done' : 'idle')
  return [
    {
      id: 'source',
      label: 'SOURCE',
      state:
        state === 'running' ? 'active' : state === 'starting' ? 'waiting' : state === 'failed' ? 'error' : 'done',
      detail: watch?.source || String(manifest.value.source ?? '') || '—',
    },
    {
      id: 'decode',
      label: 'DECODE',
      state: segments.value.length ? 'done' : state === 'running' ? 'active' : 'idle',
      detail: `${segments.value.length} 段已发布`,
    },
    {
      id: 'asr',
      label: 'ASR',
      state:
        asr === 'running' ? 'active' : asr === 'partial' ? 'waiting' : asr === 'failed' ? 'error' : asr === 'done' ? 'done' : 'idle',
      detail: asr,
    },
    {
      id: 'notify',
      label: 'NOTIFY',
      state: deliveryCount(watch?.delivery) > 0 ? 'active' : 'idle',
      detail: `${deliveryCount(watch?.delivery)} 次`,
    },
  ]
})
const acousticMetrics = computed(() => {
  const acoustics = selectedSegment.value?.acoustics ?? {}
  return [
    ['speech', acoustics.speech_ratio as number | undefined, 'ratio'],
    ['silence', acoustics.silence_ratio as number | undefined, 'ratio'],
    ['rms', acoustics.rms_dbfs as number | undefined, 'db'],
    ['peak', acoustics.peak_dbfs as number | undefined, 'db'],
    ['onsets', acoustics.onset_count as number | undefined, 'count'],
  ].filter(([, value]) => value !== undefined && value !== null)
})
const summaryBlocks = computed<{ kind: string; text: string; level?: number }[]>(() => {
  const text = detail.value?.summary ?? ''
  return text.split(/\r?\n/).map((line) => {
    const trimmed = line.trim()
    if (!trimmed) return { kind: 'blank', text: '' }
    if (trimmed.startsWith('#')) {
      return {
        kind: 'heading',
        level: Math.min(3, trimmed.match(/^#+/)?.[0].length ?? 1),
        text: trimmed.replace(/^#+\s*/, ''),
      }
    }
    if (trimmed.startsWith('- ')) return { kind: 'bullet', text: trimmed.slice(2) }
    return { kind: 'paragraph', text: trimmed }
  })
})
const visibleSummaryBlocks = computed(() =>
  summaryExpanded.value ? summaryBlocks.value : summaryBlocks.value.slice(0, 80),
)
const hasMoreSummary = computed(() => summaryBlocks.value.length > 80)
const configJson = computed(() =>
  detail.value?.config ? JSON.stringify(detail.value.config, null, 2) : '',
)
const segmentConfigJson = computed(() =>
  selectedSegment.value?.config ? JSON.stringify(selectedSegment.value.config, null, 2) : '',
)

function clearAssets(): void {
  assets.value = {}
  assetErrors.value = {}
}

function resetSegmentState(): void {
  detailToken += 1
  segmentToken += 1
  detailLoading.value = false
  detailError.value = ''
  segmentDetail.value = null
  segmentLoading.value = false
  selectedSegmentId.value = ''
  selectedFrameIndex.value = 0
  viewMode.value = 'contact'
  summaryExpanded.value = false
  clearAssets()
}

function syncSelection(): void {
  const list = segments.value
  if (list.length === 0) {
    if (selectedSegmentId.value || segmentDetail.value) resetSegmentState()
    previousLatest = ''
    return
  }
  const latest = list[list.length - 1]?.segment_id ?? ''
  if (followLive.value && latest && latest !== previousLatest) {
    selectedSegmentId.value = latest
    selectedFrameIndex.value = 0
    viewMode.value = 'contact'
  }
  if (!list.some((segment) => segment.segment_id === selectedSegmentId.value)) {
    selectedSegmentId.value = latest
    selectedFrameIndex.value = 0
    viewMode.value = 'contact'
  }
  previousLatest = latest
  const index = selectedIndex.value
  if (!index) return
  const stale = segmentDetail.value?.segment_id !== index.segment_id
  const periodic =
    selectedKind.value === 'watch' && Date.now() - lastSegmentAt > 5_000
  if (stale || periodic) void refreshSegment(stale)
}

async function refreshSegment(showSpinner = false): Promise<void> {
  const kind = selectedKind.value
  const ownerId = selectedId.value
  const index = selectedIndex.value
  if (!kind || !ownerId || !index) return
  const token = ++segmentToken
  if (showSpinner || !segmentDetail.value) segmentLoading.value = true
  detailError.value = ''
  try {
    const payload = await props.rpc<{ segment: StreamSegment }>('stream.segment', {
      kind,
      id: ownerId,
      segment_id: index.segment_id,
    })
    if (token !== segmentToken) return
    if (
      selectedKind.value !== kind ||
      selectedId.value !== ownerId ||
      selectedSegmentId.value !== index.segment_id
    ) {
      return
    }
    const changed = segmentDetail.value?.segment_id !== payload.segment.segment_id
    segmentDetail.value = payload.segment
    lastSegmentAt = Date.now()
    const frameCount = payload.segment.frames.length
    selectedFrameIndex.value = Math.min(
      Math.max(0, selectedFrameIndex.value),
      Math.max(0, frameCount - 1),
    )
    if (viewMode.value === 'full' && !selectedFrame.value?.full_resolution_uri) {
      viewMode.value = 'frame'
    }
    const needsAssets = changed || Boolean(selectedUri.value && !assets.value[selectedUri.value])
    if (needsAssets) await loadSegmentAssets()
  } catch (exc) {
    if (token === segmentToken) {
      detailError.value = exc instanceof Error ? exc.message : String(exc)
    }
  } finally {
    if (token === segmentToken) segmentLoading.value = false
  }
}

function ensureSelection(): void {
  if (
    selectedKind.value === 'watch' &&
    watches.value.some((watch) => watch.watch_id === selectedId.value)
  ) {
    return
  }
  if (
    selectedKind.value === 'result' &&
    results.value.some((result) => result.process_id === selectedId.value)
  ) {
    return
  }
  if (selectedKind.value === 'watch' && watches.value.length) {
    selectedId.value = watches.value[0]?.watch_id ?? ''
    return
  }
  if (selectedKind.value === 'result' && results.value.length) {
    selectedId.value = results.value[0]?.process_id ?? ''
    return
  }
  if (selectionTouched.value) {
    selectedId.value = ''
    return
  }
  if (watches.value.length) {
    selectedKind.value = 'watch'
    selectedId.value = watches.value[0]?.watch_id ?? ''
    return
  }
  if (results.value.length) {
    selectedKind.value = 'result'
    selectedId.value = results.value[0]?.process_id ?? ''
    return
  }
  selectedId.value = ''
}

async function switchKind(kind: 'watch' | 'result'): Promise<void> {
  selectionTouched.value = true
  selectedKind.value = kind
  const list = kind === 'watch' ? watches.value : results.value
  const first = kind === 'watch' ? watches.value[0]?.watch_id : results.value[0]?.process_id
  selectedId.value = list.length ? first ?? '' : ''
  detail.value = null
  resetSegmentState()
  if (selectedId.value) await refreshDetail(true)
}

async function refreshOverview(showSpinner = false): Promise<void> {
  if (!props.active || overviewBusy) return
  overviewBusy = true
  if (showSpinner) loading.value = true
  error.value = ''
  try {
    const payload = await props.rpc<StreamOverview>('stream.overview')
    overview.value = payload
    ensureSelection()
    lastUpdated.value = new Date().toLocaleTimeString()
    if (selectedId.value && !detail.value) await refreshDetail(true)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    overviewBusy = false
    loading.value = false
  }
}

async function refreshDetail(showSpinner = false): Promise<void> {
  if (!props.active || !selectedId.value) return
  const kind = selectedKind.value
  const ownerId = selectedId.value
  const token = ++detailToken
  if (showSpinner) detailLoading.value = true
  detailError.value = ''
  try {
    const payload = await props.rpc<StreamDetail>('stream.detail', {
      kind,
      id: ownerId,
      limit: 500,
    })
    if (token !== detailToken) return
    if (kind !== selectedKind.value || ownerId !== selectedId.value) return
    detail.value = payload
    syncSelection()
  } catch (exc) {
    if (token === detailToken) {
      detailError.value = exc instanceof Error ? exc.message : String(exc)
    }
  } finally {
    if (token === detailToken) detailLoading.value = false
  }
}

async function refreshAll(): Promise<void> {
  await refreshOverview(true)
  await refreshDetail(true)
}

async function select(kind: 'watch' | 'result', id: string): Promise<void> {
  selectionTouched.value = true
  selectedKind.value = kind
  selectedId.value = id
  detail.value = null
  resetSegmentState()
  followLive.value = kind === 'watch'
  previousLatest = ''
  await refreshDetail(true)
}

function backToLatest(): void {
  followLive.value = true
  const latest = segments.value[segments.value.length - 1]
  if (!latest) return
  selectedSegmentId.value = latest.segment_id
  selectedFrameIndex.value = 0
  viewMode.value = 'contact'
  void refreshSegment(true)
}

function selectSegment(segment: { segment_id: string }): void {
  followLive.value = false
  selectedSegmentId.value = segment.segment_id
  selectedFrameIndex.value = 0
  viewMode.value = 'contact'
  void refreshSegment(true)
}

function setViewMode(mode: 'contact' | 'frame' | 'full'): void {
  if (mode === 'full' && !hasFullResolution.value) return
  viewMode.value = mode
}

function selectFrame(index: number): void {
  selectedFrameIndex.value = index
  const full = viewMode.value === 'full'
  const hasFull = Boolean(selectedSegment.value?.frames[index]?.full_resolution_uri)
  viewMode.value = full && hasFull ? 'full' : 'frame'
}

function keepAssetUris(): Set<string> {
  const keep = new Set<string>()
  if (selectedUri.value) keep.add(selectedUri.value)
  const segment = selectedSegment.value
  if (!segment) return keep
  for (const frame of segment.frames) {
    if (frame.uri) keep.add(frame.uri)
  }
  if (viewMode.value === 'contact' && segment.contact_sheet_uri) {
    keep.add(segment.contact_sheet_uri)
  }
  return keep
}

function trimAssets(): void {
  const keep = keepAssetUris()
  const nextAssets: Record<string, string> = {}
  for (const [uri, url] of Object.entries(assets.value)) {
    if (keep.has(uri)) nextAssets[uri] = url
  }
  const nextErrors: Record<string, string> = {}
  for (const [uri, message] of Object.entries(assetErrors.value)) {
    if (keep.has(uri)) nextErrors[uri] = message
  }
  assets.value = nextAssets
  assetErrors.value = nextErrors
}

async function loadSegmentAssets(): Promise<void> {
  trimAssets()
  const segment = selectedSegment.value
  if (!segment) return
  const primary = selectedUri.value
  if (primary) await loadAsset(primary)
  if (selectedSegment.value?.segment_id !== segment.segment_id) return
  for (const frame of segment.frames) {
    if (frame.uri) void loadAsset(frame.uri)
  }
}

async function loadAsset(uri: string): Promise<void> {
  if (!props.active) return
  if (!uri || assets.value[uri] || assetErrors.value[uri] || pendingAssets.has(uri)) return
  pendingAssets.add(uri)
  try {
    const payload = await props.rpc<ReadResult>('vfs.read', { path: uri })
    if (!props.active || !keepAssetUris().has(uri)) return
    if (payload.kind === 'image' && 'base64' in payload) {
      assets.value = {
        ...assets.value,
        [uri]: `data:${payload.mime};base64,${payload.base64}`,
      }
    } else if (payload.kind === 'image' && 'too_large' in payload) {
      assetErrors.value = {
        ...assetErrors.value,
        [uri]: `图片 ${payload.size} 字节，超过 monitor 读取上限`,
      }
    } else if (payload.kind !== 'image') {
      assetErrors.value = { ...assetErrors.value, [uri]: '节点不是图片' }
    }
  } catch (exc) {
    assetErrors.value = {
      ...assetErrors.value,
      [uri]: exc instanceof Error ? exc.message : String(exc),
    }
  } finally {
    pendingAssets.delete(uri)
  }
}

function laneStyle(start: number, end: number): Record<string, string> {
  const segment = selectedIndex.value
  const duration = Math.max(1, segment?.duration_ms ?? 1)
  const base = segment?.start_ms ?? 0
  const left = Math.max(0, Math.min(100, ((start - base) / duration) * 100))
  const width = Math.max(0.8, Math.min(100 - left, ((end - start) / duration) * 100))
  return { left: `${left}%`, width: `${width}%` }
}

function frameStyle(timestamp: number): Record<string, string> {
  const segment = selectedIndex.value
  const duration = Math.max(1, segment?.duration_ms ?? 1)
  const base = segment?.start_ms ?? 0
  return { left: `${Math.max(0, Math.min(100, ((timestamp - base) / duration) * 100))}%` }
}

function summarize(value: unknown, limit = 120): string {
  const text = typeof value === 'string' ? value : JSON.stringify(value) ?? String(value)
  return text.length > limit ? `${text.slice(0, limit)}…` : text
}

function metricValue(value: unknown, kind: string): string {
  if (typeof value !== 'number') return '—'
  if (kind === 'ratio') return `${Math.round(value * 100)}%`
  if (kind === 'db') return `${value.toFixed(1)} dB`
  return String(value)
}

onMounted(() => {
  void refreshAll()
  pollTimer = window.setInterval(() => {
    if (!props.active || !autoRefresh.value) return
    void refreshOverview(false)
    // process 结果是静态文件；只轮询活动 watch 的详情。
    if (selectedKind.value === 'watch') void refreshDetail(false)
  }, 1800)
})

onBeforeUnmount(() => {
  window.clearInterval(pollTimer)
  pollTimer = 0
  clearAssets()
})

watch(selectedUri, (uri) => {
  trimAssets()
  if (props.active && uri) void loadAsset(uri)
})

watch(selectedImage, (image) => {
  const uri = selectedUri.value
  if (!props.active || image || !uri) return
  if (assetErrors.value[uri] || pendingAssets.has(uri)) return
  void loadAsset(uri)
})

watch(
  () => props.refreshTick,
  () => void refreshAll(),
)
watch(
  () => props.active,
  (active) => {
    if (active) {
      void refreshAll().then(() => {
        if (selectedIndex.value) void refreshSegment(true)
      })
    } else {
      clearAssets()
    }
  },
)
</script>

<template>
  <div class="stream-shell">
    <aside class="stream-rail">
      <div class="stream-rail-head">
        <div class="stream-tabs">
          <button
            type="button"
            class="stream-tab"
            :class="{ active: selectedKind === 'watch' }"
            @click="void switchKind('watch')"
          >
            Live <span>{{ watches.length }}</span>
          </button>
          <button
            type="button"
            class="stream-tab"
            :class="{ active: selectedKind === 'result' }"
            @click="void switchKind('result')"
          >
            Results <span>{{ results.length }}</span>
          </button>
        </div>
        <span class="stream-rail-note">{{ loading ? '同步中…' : lastUpdated ? `更新 ${lastUpdated}` : '等待 stream' }}</span>
      </div>

      <div class="stream-list">
        <template v-if="selectedKind === 'watch'">
          <button
            v-for="watch in watches"
            :key="watch.watch_id"
            type="button"
            class="stream-item"
            :class="{ active: watch.watch_id === selectedId }"
            @click="void select('watch', watch.watch_id)"
          >
            <span class="stream-item-top">
              <StatusBadge :state="watch.state" />
              <span class="mono stream-item-id">{{ watch.watch_id }}</span>
            </span>
            <span class="stream-item-source">{{ watch.source || '未命名源' }}</span>
            <span class="stream-item-meta">
              {{ watch.segment_count }} 段 · ASR {{ watch.asr_status }} · {{ formatTime(watch.updated_at) }}
            </span>
          </button>
          <EmptyState
            v-if="watches.length === 0"
            :title="overview?.available === false ? '没有 stream realm' : '还没有 watch'"
            :hint="overview?.available === false ? '在 Agent 的 realm 列表里装配 StreamRealm 后，这里会出现实时流。' : '让 Agent 调用 stream.watch 后，实时状态会出现在这里。'"
          />
        </template>
        <template v-else>
          <button
            v-for="result in results"
            :key="result.process_id"
            type="button"
            class="stream-item"
            :class="{ active: result.process_id === selectedId }"
            @click="void select('result', result.process_id)"
          >
            <span class="stream-item-top">
              <span class="stream-result-mark">MP4</span>
              <span class="mono stream-item-id">{{ result.process_id }}</span>
            </span>
            <span class="stream-item-source">{{ result.source || '未命名文件' }}</span>
            <span class="stream-item-meta">
              {{ result.segment_count }} 段 · {{ formatTime(result.created_at) }}
            </span>
          </button>
          <EmptyState
            v-if="results.length === 0"
            title="还没有处理结果"
            hint="让 Agent 调用 stream.process 处理本地视频后，manifest 与章节会出现在这里。"
          />
        </template>
      </div>

      <div class="stream-rail-foot">
        <label class="check"><input v-model="autoRefresh" type="checkbox" /> 自动刷新</label>
        <span class="stream-rail-note">只读 · VFS 投影</span>
      </div>
    </aside>

    <section class="stream-work">
      <div v-if="error" class="banner error">{{ error }}</div>
      <div v-if="detailError" class="banner error">{{ detailError }}</div>

      <EmptyState
        v-if="overview && !overview.available"
        title="StreamRealm 未挂载"
        hint="当前 Agent 没有 /stream 挂载。装配 liorium.video:StreamRealm 后刷新页面。"
      />
      <EmptyState
        v-else-if="!selectedId"
        title="选择一个 stream"
        hint="左侧选择活动 watch 或离线 process 结果；选中后这里显示画面、时间轴与处理细节。"
      />
      <template v-else>
        <section class="stream-deck">
          <div class="stream-deck-head">
            <div class="stream-deck-title">
              <span class="stream-eyebrow">{{ selectedKind === 'watch' ? 'LIVE WATCH' : 'PROCESS RESULT' }}</span>
              <strong class="mono">{{ selectedId }}</strong>
              <StatusBadge :state="deckState" />
            </div>
            <div class="row">
              <button
                v-if="selectedKind === 'watch'"
                type="button"
                class="btn btn-ghost btn-sm"
                :class="{ 'btn-secondary': followLive }"
                @click="backToLatest"
              >
                回到最新
              </button>
              <button type="button" class="btn btn-ghost btn-sm" :disabled="detailLoading" @click="void refreshDetail(true)">
                {{ detailLoading ? '读取中…' : '刷新' }}
              </button>
            </div>
          </div>
          <div class="stream-deck-sub">
            <span>{{ watchStatus?.source || String(manifest.source ?? '') || '—' }}</span>
            <span>{{ watchStatus?.profile || String(manifest.profile ?? '') || '—' }}</span>
            <span>{{ segments.length }} / {{ detail?.segment_total ?? 0 }} 段</span>
            <span v-if="watchStatus">更新 {{ formatTime(watchStatus.updated_at) }}</span>
            <span v-else-if="manifest.created_at">生成 {{ formatDateTime(String(manifest.created_at)) }}</span>
          </div>
        </section>

        <div class="stream-stage-grid">
          <section class="stream-visual">
            <div class="stream-monitor">
              <div class="stream-monitor-rail" aria-hidden="true">
                <i /><i /><i /><i /><i />
              </div>
              <div class="stream-monitor-media">
                <img
                  v-if="selectedImage"
                  :src="selectedImage"
                  :alt="viewMode === 'full' ? '未处理原图' : viewMode === 'frame' ? '视频代表帧' : '片段拼图'"
                />
                <div v-else class="stream-monitor-empty">
                  <strong>{{ selectedImageError || (segmentLoading || detailLoading ? '读取画面…' : '等待画面') }}</strong>
                  <span v-if="!selectedImageError">{{ selectedSegment ? '该片段没有可读的拼图或代表帧' : '收到第一段视频后自动显示拼图' }}</span>
                </div>
                <div class="stream-monitor-hud stream-monitor-hud-top">
                  <span class="stream-live-dot" :class="{ on: watchStatus?.state === 'running' }" />
                  <span>{{ viewMode === 'full' ? 'FULL' : viewMode === 'frame' ? 'FRAME' : 'CONTACT' }}</span>
                  <span v-if="selectedIndex" class="mono">{{ formatTimecode(selectedIndex.start_ms) }}</span>
                </div>
                <div class="stream-monitor-hud stream-monitor-hud-bottom">
                  <span class="mono">{{ selectedIndex?.segment_id || '—' }}</span>
                  <span v-if="selectedFrame" class="mono">
                    {{ selectedFrame.width || '?' }}×{{ selectedFrame.height || '?' }}
                    <template v-if="viewMode === 'full'"> · ORIGINAL</template>
                  </span>
                  <span v-if="selectedIndex" class="mono">{{ formatDuration(selectedIndex.duration_ms) }}</span>
                </div>
              </div>
            </div>

            <div class="stream-view-switch">
              <button type="button" :class="{ active: viewMode === 'contact' }" @click="setViewMode('contact')">拼图</button>
              <button type="button" :class="{ active: viewMode === 'frame' }" @click="setViewMode('frame')">代表帧</button>
              <button
                type="button"
                :class="{ active: viewMode === 'full' }"
                :disabled="!hasFullResolution"
                :title="hasFullResolution ? '查看未处理原图（PNG）' : '该片段没有 full_resolution 原图'"
                @click="setViewMode('full')"
              >原图</button>
              <span v-if="segmentLoading" class="small muted">读取片段…</span>
              <span v-else-if="hasFullResolution" class="small muted">原图 {{ fullResolutionCount }} 张</span>
            </div>

            <div v-if="selectedSegment?.frames.length" class="stream-frames">
              <button
                v-for="(frame, index) in selectedSegment.frames"
                :key="`${selectedSegment.segment_id}-${frame.file}`"
                type="button"
                class="stream-frame"
                :class="{ active: viewMode === 'frame' && selectedFrameIndex === index }"
                :title="`${formatTimecode(frame.timestamp_ms)} · ${frame.file}`"
                @click="selectFrame(index)"
              >
                <img v-if="frame.uri && assets[frame.uri]" :src="assets[frame.uri]" alt="" />
                <span v-else class="stream-frame-placeholder">▧</span>
                <span v-if="frame.full_resolution_uri" class="stream-frame-full">FULL</span>
                <span class="stream-frame-time mono">{{ formatTimecode(frame.timestamp_ms, false) }}</span>
              </button>
            </div>

            <div class="stream-timeline">
              <div class="stream-timeline-head">
                <span>SEGMENT TIMELINE</span>
                <span class="mono">{{ rangeLabel }}</span>
              </div>
              <div class="stream-timeline-track">
                <button
                  v-for="block in blocks"
                  :key="block.segment.segment_id"
                  type="button"
                  class="stream-block"
                  :class="{
                    active: block.segment.segment_id === selectedIndex?.segment_id,
                    degraded: block.segment.degraded.length > 0,
                  }"
                  :style="{ left: `${block.left}%`, width: `${block.width}%` }"
                  :title="`${block.segment.segment_id} · ${formatTimecode(block.segment.start_ms)} - ${formatTimecode(block.segment.end_ms)}`"
                  @click="selectSegment(block.segment)"
                >
                  <span class="mono">{{ block.index + 1 }}</span>
                </button>
                <div v-if="blocks.length === 0" class="stream-timeline-empty">等待 segment</div>
              </div>
            </div>

            <div v-if="selectedKind === 'result'" class="stream-summary-card">
              <div class="stream-section-head">
                <h3>处理摘要</h3>
                <div class="row">
                  <span class="small muted">{{ detail?.summary ? 'summary.md' : '尚未生成' }}</span>
                  <button
                    v-if="hasMoreSummary"
                    type="button"
                    class="stream-summary-more"
                    @click="summaryExpanded = !summaryExpanded"
                  >{{ summaryExpanded ? '收起' : `展开全部（${summaryBlocks.length} 行）` }}</button>
                </div>
              </div>
              <div v-if="summaryBlocks.length" class="stream-summary">
                <template v-for="(line, index) in visibleSummaryBlocks" :key="index">
                  <h4 v-if="line.kind === 'heading'" :class="`stream-summary-h${line.level ?? 1}`">{{ line.text }}</h4>
                  <p v-else-if="line.kind === 'bullet'" class="stream-summary-bullet">{{ line.text }}</p>
                  <p v-else-if="line.kind === 'paragraph'">{{ line.text }}</p>
                  <span v-else class="stream-summary-space" />
                </template>
              </div>
              <EmptyState v-else title="没有摘要" hint="process 完成时会写 summary.md。" />
            </div>
          </section>

          <aside class="stream-inspector">
            <section class="stream-panel">
              <div class="stream-section-head"><h3>处理链</h3><span class="small muted">pipeline</span></div>
              <div class="stream-pipeline">
                <div v-for="stage in pipeline" :key="stage.id" class="stream-stage" :class="`stage-${stage.state}`">
                  <span class="stream-stage-led" />
                  <span class="stream-stage-label">{{ stage.label }}</span>
                  <span class="stream-stage-detail">{{ stage.detail }}</span>
                </div>
              </div>
            </section>

            <section class="stream-panel">
              <div class="stream-section-head">
                <h3>{{ selectedKind === 'watch' ? '实时指标' : '结果指标' }}</h3>
                <span class="small muted">{{ selectedKind === 'watch' ? 'watch status' : 'manifest' }}</span>
              </div>
              <div class="stream-facts">
                <div><span>state</span><b>{{ deckState }}</b></div>
                <div><span>segments</span><b>{{ detail?.segment_total ?? segments.length }}</b></div>
                <div><span>asr</span><b>{{ selectedKind === 'watch' ? watchStatus?.asr_status || '—' : 'done' }}</b></div>
                <div><span>queue</span><b>{{ selectedKind === 'watch' ? watchStatus?.queue_depth ?? 0 : '—' }}</b></div>
                <div><span>delivery</span><b>{{ selectedKind === 'watch' ? deliveryCount(watchStatus?.delivery) : '—' }}</b></div>
                <div><span>profile</span><b class="mono">{{ watchStatus?.profile || String(manifest.profile ?? '—') }}</b></div>
              </div>
              <div v-if="watchStatus?.degraded_reasons.length || watchStatus?.missing.length" class="stream-alerts">
                <span v-for="reason in watchStatus?.degraded_reasons" :key="`d-${reason}`" class="badge badge-warn">降级 {{ reason }}</span>
                <span v-for="item in watchStatus?.missing" :key="`m-${item}`" class="badge badge-error">缺失 {{ item }}</span>
              </div>
              <div v-if="watchStatus?.error" class="banner error">{{ watchStatus.error }}</div>
            </section>

            <section class="stream-panel">
              <div class="stream-section-head"><h3>事件带</h3><span class="small muted">input lifecycle</span></div>
              <div v-if="liveEvents.length" class="stream-event-list">
                <div v-for="event in liveEvents" :key="event.seq" class="stream-event">
                  <span class="mono stream-event-time">{{ formatTime(new Date(event.ts).toISOString()) }}</span>
                  <span class="stream-event-state" :class="`event-${event.state}`">{{ event.state }}</span>
                  <span class="mono stream-event-id">{{ event.inputId.split(':').slice(-1)[0] }}</span>
                </div>
              </div>
              <EmptyState
                v-else
                :title="selectedKind === 'result' ? '离线结果没有实时通知' : '还没有 stream 通知'"
                :hint="selectedKind === 'result' ? 'process 只返回 manifest / summary，不触发 Agent 入站事件。' : 'watch 发布片段后会收到 MAJOR / AUTO 入站事件。'"
              />
            </section>
          </aside>
        </div>

        <div class="stream-detail-grid">
          <section class="stream-panel">
            <div class="stream-section-head">
              <h3>片段细节</h3>
              <span class="mono small">{{ selectedIndex?.segment_id || '—' }}</span>
            </div>
            <template v-if="selectedSegment">
              <div class="stream-segment-facts">
                <div><span>窗口</span><b class="mono">{{ formatTimecode(selectedIndex?.start_ms ?? 0) }} → {{ formatTimecode(selectedIndex?.end_ms ?? 0) }}</b></div>
                <div><span>时长</span><b class="mono">{{ formatDuration(selectedIndex?.duration_ms ?? 0) }}</b></div>
                <div><span>帧</span><b>{{ selectedSegment.frames.length }}</b></div>
                <div><span>原图</span><b>{{ selectedIndex?.full_resolution_count ?? 0 }} 张</b></div>
                <div><span>创建</span><b>{{ formatDateTime(String(selectedSegment.created_at ?? '')) }}</b></div>
              </div>

              <div class="stream-lane-head"><span>ASR / 声学</span><span class="small muted">{{ selectedSegment.asr.length }} 槽 · {{ selectedSegment.asr_text || '无文本' }}</span></div>
              <div class="stream-lane">
                <div
                  v-for="slot in selectedSegment.asr"
                  :key="slot.index"
                  class="stream-asr-slot"
                  :class="`asr-${slot.status}`"
                  :style="laneStyle(slot.start_ms, slot.end_ms)"
                  :title="`${formatTimecode(slot.start_ms)} - ${formatTimecode(slot.end_ms)} · ${slot.status} · ${slot.text || slot.error || ''}`"
                />
                <span
                  v-for="frame in selectedSegment.frames"
                  :key="`tick-${frame.file}`"
                  class="stream-frame-tick"
                  :style="frameStyle(frame.timestamp_ms)"
                  :title="`帧 ${formatTimecode(frame.timestamp_ms)}`"
                />
              </div>
              <div v-if="selectedSegment.asr.length" class="stream-asr-lines">
                <div v-for="slot in selectedSegment.asr" :key="`asr-${slot.index}`" class="stream-asr-line">
                  <span class="mono">{{ formatTimecode(slot.start_ms, false) }}</span>
                  <span>{{ slot.text || (slot.status === 'failed' ? slot.error : `[${slot.status}]`) || '—' }}</span>
                  <span class="stream-asr-status" :class="`asr-${slot.status}`">{{ slot.status }}</span>
                </div>
              </div>

              <div v-if="acousticMetrics.length" class="stream-metrics">
                <div v-for="[key, value, kind] in acousticMetrics" :key="String(key)" class="stream-metric">
                  <span>{{ key }}</span>
                  <b class="mono">{{ metricValue(value, String(kind)) }}</b>
                </div>
              </div>

              <div v-if="selectedSegment.degraded.length || selectedSegment.missing.length" class="stream-alerts">
                <span v-for="reason in selectedSegment.degraded" :key="`sd-${reason}`" class="badge badge-warn">降级 {{ reason }}</span>
                <span v-for="item in selectedSegment.missing" :key="`sm-${item}`" class="badge badge-error">缺失 {{ item }}</span>
              </div>
            </template>
            <EmptyState
              v-else
              :title="segmentLoading ? '读取片段…' : '没有可读片段'"
              :hint="segmentLoading ? '正在按需读取 metadata.json，不加载其它片段图片。' : 'active watch 还没有发布 segment。'"
            />
          </section>

          <section class="stream-panel">
            <div class="stream-section-head"><h3>配置与源</h3><span class="small muted">latest segment</span></div>
            <div class="stream-code-block">
              <span class="stream-code-label">effective config</span>
              <pre>{{ configJson || '等待 segment metadata' }}</pre>
            </div>
            <div class="stream-code-block">
              <span class="stream-code-label">source info</span>
              <pre>{{ JSON.stringify(watchStatus?.source_info || {}, null, 2) }}</pre>
            </div>
            <div v-if="selectedSegment" class="stream-code-block">
              <span class="stream-code-label">segment config</span>
              <pre>{{ segmentConfigJson || '—' }}</pre>
            </div>
          </section>
        </div>

        <section v-if="selectedKind === 'watch' && sourceEvents.length" class="stream-panel">
          <div class="stream-section-head"><h3>源事件</h3><span class="small muted">source feed</span></div>
          <div class="stream-source-events">
            <div v-for="(event, index) in sourceEvents" :key="`${event.at}-${index}`" class="stream-source-event">
              <span class="mono">{{ event.at || '—' }}</span>
              <b>{{ event.name || 'event' }}</b>
              <span>{{ summarize(event.data) }}</span>
            </div>
          </div>
        </section>
      </template>
    </section>
  </div>
</template>
