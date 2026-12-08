<script setup lang="ts">
import { nextTick, onMounted, ref, watch } from 'vue'
import {
  entryHash,
  entryKey,
  patchEntryNode,
  renderEntryHtml,
  type BubbleSource,
  type MessageEntry,
} from 'liorium-msg-render'

const props = withDefaults(defineProps<{ entries: MessageEntry[]; source?: BubbleSource }>(), {
  source: 'ai',
})
const root = ref<HTMLDivElement | null>(null)
let order: string[] = []
const nodes = new Map<string, { el: HTMLElement; hash: string }>()

interface Item {
  entry: MessageEntry
  index: number
  reasoningIndex: number
  compactIndex: number
  key: string
}

function items(): Item[] {
  let reasoningIndex = 0
  let compactIndex = 0
  return props.entries.map((entry, index) => {
    const reasoning = entry.type === 'reasoning' ? reasoningIndex++ : reasoningIndex
    const compact = entry.type === 'compact' ? compactIndex++ : compactIndex
    return {
      entry,
      index,
      reasoningIndex: reasoning,
      compactIndex: compact,
      key: entryKey(props.source, entry, index),
    }
  })
}

function makeNode(item: Item): HTMLElement {
  const el = document.createElement('div')
  el.dataset.entryKey = item.key
  el.innerHTML = renderEntryHtml(
    props.source,
    item.entry,
    item.index,
    item.reasoningIndex,
    item.compactIndex,
  )
  return el
}

function rebuild(itemsToRender: Item[]): void {
  if (!root.value) return
  root.value.innerHTML = ''
  nodes.clear()
  order = []
  for (const item of itemsToRender) {
    const el = makeNode(item)
    root.value.append(el)
    nodes.set(item.key, { el, hash: entryHash(item.entry, props.source) })
    order.push(item.key)
  }
}

function sync(): void {
  if (!root.value) return
  const next = items()
  const nextKeys = next.map((item) => item.key)
  const extendsOrder =
    nextKeys.length >= order.length && order.every((key, index) => nextKeys[index] === key)
  if (!extendsOrder) {
    rebuild(next)
    return
  }
  if (next.length > order.length) {
    for (const item of next.slice(order.length)) {
      const el = makeNode(item)
      root.value.append(el)
      nodes.set(item.key, { el, hash: entryHash(item.entry, props.source) })
      order.push(item.key)
    }
  }
  for (const item of next) {
    const current = nodes.get(item.key)
    if (!current) continue
    const hash = entryHash(item.entry, props.source)
    if (hash === current.hash) continue
    const ok = patchEntryNode(
      current.el,
      props.source,
      item.entry,
      item.index,
      item.reasoningIndex,
      item.compactIndex,
    )
    if (!ok) {
      const replacement = makeNode(item)
      current.el.replaceWith(replacement)
      current.el = replacement
    }
    current.hash = hash
  }
}

onMounted(() => rebuild(items()))
watch(
  () => props.entries,
  () => nextTick(sync),
)
watch(
  () => props.source,
  () => nextTick(() => rebuild(items())),
)

function scrollToBottom(): void {
  const el = root.value?.parentElement
  if (el) el.scrollTop = el.scrollHeight
}

function isNearBottom(threshold = 24): boolean {
  const el = root.value?.parentElement
  if (!el) return true
  return el.scrollHeight - el.scrollTop - el.clientHeight <= threshold
}

defineExpose({ scrollToBottom, isNearBottom })
</script>

<template>
  <div ref="root" class="entry-list" />
</template>
