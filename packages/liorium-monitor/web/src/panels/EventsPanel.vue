<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import type { MessageEntry } from 'liorium-msg-render'
import EntryList from '../components/ui/EntryList.vue'
import EmptyState from '../components/ui/EmptyState.vue'
import JsonView from '../components/ui/JsonView.vue'
import { frameMatches, frameTitle, isFilterActive, type EventFilter } from '../events/buffer'
import { applyTurnEvent, type TurnCursor } from '../events/reducer'
import type { EventFrame } from '../types'

const props = defineProps<{ frames: EventFrame[]; connected: boolean; streamEpoch: number }>()

const TYPES = [
  'start',
  'delta',
  'reasoning_delta',
  'tool_start',
  'tool_result',
  'compact_start',
  'compact_delta',
  'compact_done',
  'done',
  'round_aborted',
  'interrupted',
  'error',
  'input',
  'realm',
] as const

const view = ref<'turn' | 'raw'>('turn')
const entries = ref<MessageEntry[]>([])
const cursor: TurnCursor = { turnId: null }
let lastSeq = 0
const streamEpochSeen = ref(-1)

const filterTypes = ref<Set<string>>(new Set())
const realmFilter = ref('')
const search = ref('')
const showAll = ref(false)
const follow = ref(true)
const paused = ref(false)
const selected = ref<EventFrame | null>(null)

const scrollRef = ref<HTMLDivElement | null>(null)
const rawScrollRef = ref<HTMLDivElement | null>(null)
const listRef = ref<InstanceType<typeof EntryList> | null>(null)

const filter = computed<EventFilter>(() => ({
  types: filterTypes.value,
  realm: realmFilter.value,
  text: search.value,
}))
const filtered = computed(() => props.frames.filter((frame) => frameMatches(frame, filter.value)))
const rawFrames = computed(() => {
  const items = filtered.value
  if (showAll.value) return items.slice(-2000)
  return items.slice(-500)
})
const filterOn = computed(() => isFilterActive(filter.value))

function resetView(): void {
  entries.value = []
  cursor.turnId = null
  lastSeq = 0
  selected.value = null
}

function consume(frames: EventFrame[]): void {
  if (frames.length === 0) return
  const last = frames[frames.length - 1]?.seq ?? 0
  if (last < lastSeq) resetView()
  let next = entries.value
  for (const frame of frames) {
    if (frame.seq <= lastSeq) continue
    next = applyTurnEvent(next, frame.event, cursor)
    lastSeq = frame.seq
  }
  entries.value = next
}

watch(
  () => props.streamEpoch,
  () => {
    if (streamEpochSeen.value === props.streamEpoch) return
    streamEpochSeen.value = props.streamEpoch
    resetView()
    consume(props.frames)
  },
  { immediate: true },
)
watch(() => props.frames, (frames) => consume(frames))

watch(
  () => entries.value.length,
  () => {
    if (view.value !== 'turn' || !follow.value || paused.value) return
    void nextTick(() => listRef.value?.scrollToBottom())
  },
)
watch(
  () => rawFrames.value.length,
  () => {
    if (view.value !== 'raw' || !follow.value || paused.value) return
    void nextTick(() => {
      const el = rawScrollRef.value
      if (el) el.scrollTop = el.scrollHeight
    })
  },
)

function onScroll(event: Event): void {
  const el = event.currentTarget as HTMLElement | null
  if (!el) return
  const near = el.scrollHeight - el.scrollTop - el.clientHeight <= 24
  if (!near) follow.value = false
}

function toggleType(type: string): void {
  const next = new Set(filterTypes.value)
  if (next.has(type)) next.delete(type)
  else next.add(type)
  filterTypes.value = next
}

function setAllTypes(on: boolean): void {
  filterTypes.value = on ? new Set(TYPES) : new Set()
}

function clearView(): void {
  entries.value = []
  cursor.turnId = null
  selected.value = null
}

function resume(): void {
  paused.value = false
  follow.value = true
  void nextTick(() => {
    if (view.value === 'turn') listRef.value?.scrollToBottom()
    else {
      const el = rawScrollRef.value
      if (el) el.scrollTop = el.scrollHeight
    }
  })
}

function filterTurn(turnId: string): void {
  view.value = 'raw'
  showAll.value = true
  search.value = turnId
}
</script>

<template>
  <div class="events-toolbar">
    <div class="row" style="gap: 4px">
      <button type="button" class="btn btn-ghost btn-sm" :class="{ 'btn-secondary': view === 'turn' }" @click="view = 'turn'">回合</button>
      <button type="button" class="btn btn-ghost btn-sm" :class="{ 'btn-secondary': view === 'raw' }" @click="view = 'raw'">原始帧</button>
    </div>
    <span class="badge" :class="connected ? 'badge-ok' : 'badge-error'">{{ connected ? 'live' : 'closed' }}</span>
    <label class="check"><input v-model="follow" type="checkbox" />跟随</label>
    <button type="button" class="btn btn-ghost btn-sm" @click="paused ? resume() : (paused = true)">{{ paused ? '继续' : '暂停' }}</button>
    <button type="button" class="btn btn-ghost btn-sm" @click="clearView">清空视图</button>
    <span class="spacer" />
    <span class="small muted">{{ frames.length }} 帧</span>
  </div>

  <div class="events-body">
    <section class="events-main">
      <div v-if="view === 'raw'" class="events-toolbar" style="border: 0; border-bottom: 1px solid var(--border); border-radius: 0; background: #fbfdff">
        <div class="types">
          <button v-for="type in TYPES" :key="type" type="button" class="type-chip" :class="{ on: filterTypes.has(type) }" @click="toggleType(type)">{{ type }}</button>
          <button type="button" class="btn btn-ghost btn-sm" @click="setAllTypes(true)">全选</button>
          <button type="button" class="btn btn-ghost btn-sm" @click="setAllTypes(false)">清空</button>
        </div>
        <input v-model="realmFilter" class="input" style="width: 120px" placeholder="realm" />
        <input v-model="search" class="input" style="width: 180px" placeholder="搜索 payload" />
        <label class="check"><input v-model="showAll" type="checkbox" />显示全部</label>
        <span v-if="filterOn" class="small muted">命中 {{ filtered.length }} / {{ frames.length }}</span>
      </div>

      <div v-if="view === 'turn'" ref="scrollRef" class="entry-scroll" @scroll="onScroll">
        <EmptyState v-if="entries.length === 0" title="还没有回合事件" hint="触发一个 Agent 回合后，正文、思考、工具卡会按顺序出现。" />
        <EntryList v-else ref="listRef" :entries="entries" />
      </div>

      <div v-else ref="rawScrollRef" class="entry-scroll" style="padding: 0" @scroll="onScroll">
        <EmptyState v-if="rawFrames.length === 0" title="没有匹配的帧" hint="调整类型 / realm / 文本过滤。" />
        <div v-for="frame in rawFrames" :key="frame.seq" class="raw-frame" :class="{ active: selected?.seq === frame.seq }" @click="selected = frame">
          <div class="raw-line">
            <span class="seq">#{{ frame.seq }}</span>
            <span class="ts">{{ new Date(frame.ts).toLocaleTimeString() }}</span>
            <span class="type">{{ frame.event.type }}</span>
            <span class="title">{{ frameTitle(frame) }}</span>
          </div>
        </div>
      </div>
    </section>

    <aside class="detail-pane">
      <template v-if="selected">
        <div class="card-head">
          <h3>#{{ selected.seq }} {{ selected.event.type }}</h3>
          <button type="button" class="btn btn-ghost btn-sm" @click="selected = null">关闭</button>
        </div>
        <div class="row" style="margin-bottom: 8px">
          <span class="small muted">{{ new Date(selected.ts).toLocaleString() }}</span>
          <button v-if="selected.event.turn_id" type="button" class="btn btn-ghost btn-sm" @click="filterTurn(String(selected.event.turn_id))">按 turn 过滤</button>
        </div>
        <JsonView :value="selected.event" />
      </template>
      <EmptyState v-else title="选中一帧查看 JSON" hint="原始帧视图里点击任意一行。" />
    </aside>
  </div>
</template>
