<script setup lang="ts">
/**
 * 快捷控制栏（Faust `#modelQuickController`）。
 *
 * 默认三键（语音识别 / 停止 / 随机动作）+ 条件键（PTT、模型）。整栏可拖，
 * 双击空白复位；位置由宿主持久化。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { attachDrag } from './drag'
import { iconSvg } from './icons'
import type { Point, QuickItem } from './types'

const props = withDefaults(
  defineProps<{
    items?: QuickItem[]
    active?: Record<string, boolean>
    position?: Point
    models?: string[]
    currentModel?: string
    /** 随模型缩放（Faust 的 --qc-scale），以左上角为原点。 */
    scale?: number
    /** Faust 行为：有模型时只在 hover/拖动时显示。 */
    visible?: boolean
  }>(),
  {
    items: () => [],
    active: () => ({}),
    position: () => ({ x: 0, y: 0 }),
    models: () => [],
    currentModel: '',
    scale: 1,
    visible: true,
  },
)

const emit = defineEmits<{
  activate: [name: string]
  'hold-start': [name: string]
  'hold-end': [name: string]
  'drag-end': [point: Point]
  'reset-position': []
  'select-model': [name: string]
}>()

const rootEl = ref<HTMLElement | null>(null)
const localPosition = ref<Point>({ ...props.position })
const modelOpen = ref(false)
let detach: (() => void) | null = null

watch(
  () => props.position,
  (value) => {
    localPosition.value = { ...value }
  },
  { deep: true },
)

const style = computed(() => ({
  left: `${Math.round(localPosition.value.x)}px`,
  top: `${Math.round(localPosition.value.y)}px`,
  // Faust：中心锚点；隐藏时左移 10px 并淡出。
  transform:
    `translate(calc(-50% + ${props.visible ? 0 : -10}px), -50%) ` +
    `scale(${props.scale || 1})`,
  transformOrigin: 'center center',
}))

function isActive(item: QuickItem): boolean {
  return props.active[item.name] ?? item.active ?? false
}

function onItemPointerDown(item: QuickItem, event: PointerEvent): void {
  if (!item.holdable || item.disabled) return
  event.preventDefault()
  emit('hold-start', item.name)
  const release = (): void => {
    window.removeEventListener('pointerup', release)
    window.removeEventListener('pointercancel', release)
    emit('hold-end', item.name)
  }
  window.addEventListener('pointerup', release)
  window.addEventListener('pointercancel', release)
}

function onItemClick(item: QuickItem): void {
  if (item.disabled) return
  if (item.name === 'model.set' && props.models.length) {
    modelOpen.value = !modelOpen.value
    return
  }
  emit('activate', item.name)
}

function selectModel(name: string): void {
  modelOpen.value = false
  emit('select-model', name)
}

onMounted(() => {
  const el = rootEl.value
  if (!el) return
  detach = attachDrag(el, {
    shouldStart: (target) => !target.closest('button'),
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
  detach?.()
  detach = null
})
</script>

<template>
  <div
    ref="rootEl"
    id="modelQuickController"
    aria-label="模型快捷控制器"
    :class="{ visible: visible }"
    data-testid="quick-bar"
    :style="style"
    @dblclick.self="emit('reset-position')"
  >
    <button
      v-for="item in items"
      :key="item.name"
      type="button"
      :class="{ active: isActive(item) }"
      :disabled="item.disabled"
      :title="item.title || item.label"
      :data-action="item.name"
      @pointerdown="onItemPointerDown(item, $event)"
      @click="onItemClick(item)"
    >
      <span class="qc-icon" v-html="iconSvg(item.icon)" />
      <span class="qc-label">{{ item.label }}</span>
    </button>

    <div v-if="modelOpen" class="qc-models" data-testid="quick-models">
      <button
        v-for="model in models"
        :key="model"
        type="button"
        :class="{ 'is-current': model === currentModel }"
        @click="selectModel(model)"
      >
        {{ model === currentModel ? `✓ ${model}` : model }}
      </button>
    </div>
  </div>
</template>
