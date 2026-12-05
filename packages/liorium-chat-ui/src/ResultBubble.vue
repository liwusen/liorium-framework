<script setup lang="ts">
/**
 * 单浮动结果气泡（Faust `#asrBubble`）。
 *
 * entries 由宿主整轮替换；这里用 `liorium-msg-render` 的 key/hash/补丁函数做
 * 增量更新（保留 `<details>` 展开状态），并在贴底时平滑跟随滚动。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import {
  entryHash,
  entryKey,
  hydrateMermaid,
  patchEntryNode,
  renderEntriesHtml,
  renderEntryHtml,
  type MermaidRenderer,
  type MessageEntry,
} from 'liorium-msg-render'
import { attachDrag } from './drag'
import type { ChatSource, Point } from './types'

const PIN_THRESHOLD = 24
const EASE = 0.25
const MIN_STEP = 1
const EPSILON = 0.5
const AUTO_SCROLL_GRACE_MS = 120

const props = withDefaults(
  defineProps<{
    source?: ChatSource
    entries?: MessageEntry[]
    visible?: boolean
    position?: Point
    renderMermaid?: MermaidRenderer
  }>(),
  {
    source: 'ai',
    entries: () => [],
    visible: false,
    position: () => ({ x: 0, y: 0 }),
    renderMermaid: undefined,
  },
)

const emit = defineEmits<{
  hide: []
  'drag-end': [point: Point]
  'reset-position': []
}>()

const rootEl = ref<HTMLElement | null>(null)
const scrollEl = ref<HTMLElement | null>(null)
const localPosition = ref<Point>({ ...props.position })
const pinned = ref(true)
let detach: (() => void) | null = null
let raf: number | null = null
let lastAutoScrollAt = 0
let pendingToggle: { details: HTMLElement; top: number } | null = null

const style = computed(() => ({
  left: `${Math.round(localPosition.value.x)}px`,
  top: `${Math.round(localPosition.value.y)}px`,
}))

watch(
  () => props.position,
  (value) => {
    localPosition.value = { ...value }
  },
  { deep: true },
)

function maxScrollTop(): number {
  const el = scrollEl.value
  if (!el) return 0
  return Math.max(0, el.scrollHeight - el.clientHeight)
}

function writeScroll(value: number): void {
  const el = scrollEl.value
  if (!el) return
  el.scrollTop = value
  lastAutoScrollAt = performance.now()
}

function cancelFollow(): void {
  if (raf === null) return
  cancelAnimationFrame(raf)
  raf = null
}

function follow(): void {
  if (raf !== null || !pinned.value) return
  const step = (): void => {
    raf = null
    const el = scrollEl.value
    if (!el || !pinned.value) return
    const delta = maxScrollTop() - el.scrollTop
    if (delta <= EPSILON) {
      writeScroll(maxScrollTop())
      return
    }
    writeScroll(el.scrollTop + Math.min(delta, Math.max(MIN_STEP, delta * EASE)))
    raf = requestAnimationFrame(step)
  }
  raf = requestAnimationFrame(step)
}

/** 用户主动滚动输入：立即停掉骑近动画，并让随后的 scroll 事件重新判定贴底。 */
function onUserScrollInput(): void {
  cancelFollow()
  lastAutoScrollAt = 0
}

/**
 * 程序化滚动自己触发的 scroll 事件不代表用户意图（Faust 的 120ms grace）。
 * 没有这道保护时，骑近动画每走一帧都会被自己的 scroll 事件判成「用户上滚」而中止。
 */
function onScroll(): void {
  if (performance.now() - lastAutoScrollAt < AUTO_SCROLL_GRACE_MS) return
  const el = scrollEl.value
  if (!el) return
  pinned.value = maxScrollTop() - el.scrollTop <= PIN_THRESHOLD
  cancelFollow()
}

function rememberToggleAnchor(event: Event): void {
  const target = event.target as Element | null
  const details = target?.closest?.('details.thinking-details') as HTMLElement | null
  if (!details) return
  pendingToggle = { details, top: details.getBoundingClientRect().top }
}

/** 展开/折叠会改变气泡高度：抵消布局位移，让被点的卡片留在原位（Faust 同款）。 */
function restoreToggleAnchor(event: Event): void {
  const details = event.target as HTMLElement | null
  const anchor = pendingToggle
  pendingToggle = null
  if (!details || !anchor || anchor.details !== details) return
  const el = scrollEl.value
  if (!el) return
  const delta = details.getBoundingClientRect().top - anchor.top
  if (Math.abs(delta) < 1) return
  writeScroll(el.scrollTop + delta)
}

function hydrateNode(node: HTMLElement): void {
  if (!props.renderMermaid) return
  const isMdBlock = node.classList.contains('md-block')
  if (!isMdBlock && !node.querySelector('.md-block')) return
  void hydrateMermaid(node, props.renderMermaid).catch(() => {
    // 水合失败只影响 mermaid，不影响正文。
  })
}

function applyEntries(): void {
  const el = scrollEl.value
  if (!el) return
  const source = props.source
  const entries = props.entries ?? []
  const html = renderEntriesHtml(source, entries)
  if (!html) {
    el.innerHTML = ''
    pinned.value = true
    return
  }
  const children = Array.from(el.children) as HTMLElement[]
  let reasoningIndex = 0
  let compactIndex = 0
  for (let index = 0; index < entries.length; index += 1) {
    const entry = entries[index] as MessageEntry
    const key = entryKey(source, entry, index)
    const hash = entryHash(entry, source)
    const isReasoning = entry?.type === 'reasoning'
    const entryReasoningIndex = isReasoning ? reasoningIndex++ : reasoningIndex
    const isCompact = entry?.type === 'compact'
    const entryCompactIndex = isCompact ? compactIndex++ : compactIndex

    let node = children[index]
    if (node && node.dataset.entryKey !== key) {
      for (let j = index; j < children.length; j += 1) children[j]?.remove()
      children.length = index
      node = undefined
    }
    if (!node) {
      const created = document.createElement('div')
      created.dataset.entryKey = key
      created.dataset.entryHash = hash
      created.innerHTML = renderEntryHtml(
        source,
        entry,
        index,
        entryReasoningIndex,
        entryCompactIndex,
      )
      el.appendChild(created)
      children.push(created)
      hydrateNode(created)
      continue
    }
    if (node.dataset.entryHash === hash) continue
    if (
      !patchEntryNode(
        node,
        source,
        entry,
        index,
        entryReasoningIndex,
        entryCompactIndex,
      )
    ) {
      const replacement = document.createElement('div')
      replacement.dataset.entryKey = key
      replacement.dataset.entryHash = hash
      replacement.innerHTML = renderEntryHtml(
        source,
        entry,
        index,
        entryReasoningIndex,
        entryCompactIndex,
      )
      node.replaceWith(replacement)
      node = replacement
      children[index] = replacement
    }
    node.dataset.entryHash = hash
    hydrateNode(node)
  }
  for (let index = entries.length; index < children.length; index += 1) {
    children[index]?.remove()
  }
}

watch(
  () => [props.entries, props.source] as const,
  () => {
    void nextTick(() => {
      applyEntries()
      if (props.visible) follow()
    })
  },
  { flush: 'post' },
)

watch(
  () => props.visible,
  (visible) => {
    if (!visible) {
      cancelFollow()
      return
    }
    pinned.value = true
    void nextTick(() => {
      applyEntries()
      writeScroll(maxScrollTop())
    })
  },
)

onMounted(() => {
  applyEntries()
  const el = rootEl.value
  if (!el) return
  const scroller = scrollEl.value
  if (scroller) {
    scroller.addEventListener('scroll', onScroll, { passive: true })
    for (const type of ['wheel', 'pointerdown', 'touchstart', 'keydown']) {
      scroller.addEventListener(type, onUserScrollInput, { passive: true })
    }
  }
  el.addEventListener('click', rememberToggleAnchor, true)
  el.addEventListener('toggle', restoreToggleAnchor, true)
  detach = attachDrag(el, {
    shouldStart: (target) =>
      !target.closest('button') && !target.closest('#asrText'),
    onMove: (delta) => {
      localPosition.value = {
        x: localPosition.value.x + delta.x,
        y: localPosition.value.y + delta.y,
      }
    },
    onEnd: () => emit('drag-end', { ...localPosition.value }),
  })
})

onBeforeUnmount(() => {
  const el = rootEl.value
  const scroller = scrollEl.value
  if (scroller) {
    scroller.removeEventListener('scroll', onScroll)
    for (const type of ['wheel', 'pointerdown', 'touchstart', 'keydown']) {
      scroller.removeEventListener(type, onUserScrollInput)
    }
  }
  el?.removeEventListener('click', rememberToggleAnchor, true)
  el?.removeEventListener('toggle', restoreToggleAnchor, true)
  detach?.()
  detach = null
  cancelFollow()
})
</script>

<template>
  <div
    ref="rootEl"
    id="asrBubble"
    :class="{ 'is-visible': visible }"
    :data-source="source"
    data-testid="result-bubble"
    :style="style"
    @dblclick.self="emit('reset-position')"
  >
    <button
      id="hideAsrBubbleBtn"
      type="button"
      title="隐藏返回结果"
      aria-label="隐藏返回结果"
      data-testid="hide-bubble"
      @click="emit('hide')"
    >
      ×
    </button>
    <div ref="scrollEl" id="asrText" data-testid="bubble-body" @scroll="onScroll" />
  </div>
</template>
