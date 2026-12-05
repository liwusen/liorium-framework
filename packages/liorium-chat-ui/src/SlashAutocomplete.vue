<script setup lang="ts">
/**
 * 斜杠命令补全下拉：纯展示 + 键盘选择由 Composer 驱动。
 *
 * 定位：优先在锚点下方；下方放不下且上方放得下就翻到上方；任何情况下都夹在
 * 视口内（先按实际高度测量，再夹取，避免「补全跑到屏幕外」）。
 */
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { AutocompleteItem } from './types'

const props = defineProps<{
  items: AutocompleteItem[]
  activeIndex: number
  anchor: { left: number; right: number; top: number; bottom: number; width: number }
}>()

const emit = defineEmits<{
  select: [index: number]
  hover: [index: number]
}>()

const dropdownEl = ref<HTMLElement | null>(null)
const measuredHeight = ref(0)

const placement = computed(() => {
  const margin = 8
  const viewportHeight = window.innerHeight
  const viewportWidth = window.innerWidth
  const width = Math.min(390, Math.max(280, props.anchor.width || 280))
  const left = Math.round(
    Math.max(margin, Math.min(props.anchor.left, viewportWidth - width - margin)),
  )
  const height =
    measuredHeight.value || Math.min(240, 32 + props.items.length * 32)
  const spaceBelow = viewportHeight - props.anchor.bottom - margin
  const spaceAbove = props.anchor.top - margin
  const rawTop =
    height > spaceBelow && spaceAbove >= height
      ? props.anchor.top - height - 6
      : props.anchor.bottom + 4
  const top = Math.round(
    Math.max(margin, Math.min(rawTop, viewportHeight - height - margin)),
  )
  return { left, top, width }
})

function measure(): void {
  const el = dropdownEl.value
  if (!el) return
  measuredHeight.value = el.offsetHeight
}

watch(
  () => [props.items, props.anchor.top, props.anchor.bottom] as const,
  () => {
    void nextTick(measure)
  },
  { deep: false },
)

watch(
  () => props.activeIndex,
  (index) => {
    const node = dropdownEl.value?.querySelectorAll<HTMLElement>('.ac-item')[index]
    node?.scrollIntoView?.({ block: 'nearest' })
  },
)

onMounted(() => {
  window.addEventListener('resize', measure)
  void nextTick(measure)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', measure)
})
</script>

<template>
  <Teleport to="body">
    <div
      ref="dropdownEl"
      class="autocomplete-dropdown"
      role="listbox"
      aria-label="命令补全"
      :style="{ left: `${placement.left}px`, top: `${placement.top}px`, width: `${placement.width}px` }"
    >
      <div class="ac-title">命令补全</div>
      <div v-if="!items.length" class="ac-empty">无匹配命令</div>
      <div
        v-for="(item, index) in items"
        :key="`${item.kind ?? 'command'}:${item.name}`"
        class="ac-item"
        :class="{ 'is-on': index === activeIndex }"
        role="option"
        :aria-selected="index === activeIndex"
        @mousedown.prevent
        @mouseenter="emit('hover', index)"
        @click="emit('select', index)"
      >
        <span class="ac-key">{{ item.usage || item.name }}</span>
        <span v-if="item.detail" class="ac-desc">{{ item.detail }}</span>
      </div>
    </div>
  </Teleport>
</template>
