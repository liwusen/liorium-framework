<script setup lang="ts">
/**
 * Chat-Composer（Faust `#textChatBar`）。
 *
 * 纯展示 + 事件：附件由宿主上传并回填 `attachments`，命令补全由宿主查询后回填
 * `autocomplete`。组件自己负责 autogrow、键盘语义、提示三态与发送键状态。
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { formatUsage } from './format'
import { ICONS } from './icons'
import SlashAutocomplete from './SlashAutocomplete.vue'
import type { AttachmentChip, AutocompleteItem, Point, UsageInfo } from './types'

const MAX_LINES = 6
const LINE_HEIGHT = 24
const CHROME_HEIGHT = 8
const ERROR_HINT_TTL_MS = 4000

const props = withDefaults(
  defineProps<{
    placeholder?: string
    hint?: string
    tone?: 'normal' | 'busy' | 'error'
    sending?: boolean
    /** 附件仍在上传时禁用发送（避免 HTTP 与 WS 时序错位）。 */
    blocked?: boolean
    usage?: UsageInfo | null
    maxAttachments?: number
    attachments?: AttachmentChip[]
    autocomplete?: AutocompleteItem[]
    /** 模型锚点（`translate(-50%,-50%)` 后的中心）；null = 默认底部居中。 */
    position?: Point | null
    /** 随模型缩放（Faust 的 widget.scale）。 */
    scale?: number
  }>(),
  {
    placeholder: '输入内容，/ 调用指令',
    hint: 'Enter 发送 · Shift+Enter 换行',
    tone: 'normal',
    sending: false,
    blocked: false,
    usage: null,
    maxAttachments: 10,
    attachments: () => [],
    autocomplete: () => [],
    position: null,
    scale: 1,
  },
)

const emit = defineEmits<{
  submit: [payload: { text: string; attachments: AttachmentChip[] }]
  'pick-files': []
  'add-files': [files: File[]]
  'remove-attachment': [id: string]
  'query-commands': [query: string]
  'clear-hint': []
}>()

const rootEl = ref<HTMLElement | null>(null)
const textareaEl = ref<HTMLTextAreaElement | null>(null)
const text = ref('')
const activeIndex = ref(-1)
const dropdownSuppressed = ref(false)
const chipPopId = ref('')

let errorTimer: ReturnType<typeof setTimeout> | null = null
let chipTimer: ReturnType<typeof setTimeout> | null = null
let blurTimer: ReturnType<typeof setTimeout> | null = null

const usageLabel = computed(() => formatUsage(props.usage))
const showUsage = computed(() => usageLabel.value !== '')
const inputTone = computed(() => props.tone)
const anchored = computed(() => props.position !== null)
const anchoredStyle = computed(() => {
  const point = props.position
  if (!point) return undefined
  return {
    left: `${Math.round(point.x)}px`,
    top: `${Math.round(point.y)}px`,
    transform: `translate(-50%, -50%) scale(${props.scale || 1})`,
  }
})
const canSend = computed(
  () => !props.sending && !props.blocked && text.value.trim() !== '',
)

const dropdownOpen = computed(
  () =>
    !dropdownSuppressed.value &&
    text.value.startsWith('/') &&
    props.autocomplete.length > 0,
)

watch(
  () => props.autocomplete,
  (items) => {
    if (text.value.startsWith('/') && items.length) {
      activeIndex.value = Math.min(Math.max(activeIndex.value, 0), items.length - 1)
    }
  },
)

const anchor = computed(() => {
  // Faust autocomplete 以 textarea 的矩形定位（.autocomplete-dropdown 挂在 body）。
  const el = textareaEl.value ?? rootEl.value
  const fallback = { left: 8, right: 8, top: 0, bottom: 0, width: 320 }
  if (!el) return fallback
  const rect = el.getBoundingClientRect()
  return {
    left: rect.left,
    right: rect.right,
    top: rect.top,
    bottom: rect.bottom,
    width: rect.width,
  }
})

function autogrow(): void {
  const el = textareaEl.value
  if (!el) return
  el.style.height = 'auto'
  const maxHeight = MAX_LINES * LINE_HEIGHT + CHROME_HEIGHT
  const next = Math.min(el.scrollHeight, maxHeight)
  el.style.height = `${next}px`
  el.style.overflowY = el.scrollHeight > maxHeight ? 'auto' : 'hidden'
}

watch(text, () => {
  void nextTick(autogrow)
})

watch(
  () => props.tone,
  (tone) => {
    if (errorTimer !== null) {
      clearTimeout(errorTimer)
      errorTimer = null
    }
    if (tone !== 'error') return
    errorTimer = setTimeout(() => {
      errorTimer = null
      emit('clear-hint')
    }, ERROR_HINT_TTL_MS)
  },
  { immediate: true },
)

watch(
  () => props.attachments.length,
  (length, previous) => {
    if (length <= (previous ?? 0)) return
    const newest = props.attachments[length - 1]
    if (!newest) return
    chipPopId.value = newest.id
    if (chipTimer !== null) clearTimeout(chipTimer)
    chipTimer = setTimeout(() => {
      chipTimer = null
      chipPopId.value = ''
    }, 600)
  },
)

function queryCommands(): void {
  const value = text.value
  emit('query-commands', value.startsWith('/') ? value : '')
}

function accept(index: number): void {
  const item = props.autocomplete[index]
  if (!item) return
  text.value = item.insert_text ?? item.usage ?? item.name
  activeIndex.value = -1
  dropdownSuppressed.value = true
  void nextTick(() => {
    const el = textareaEl.value
    if (!el) return
    el.focus()
    el.setSelectionRange(text.value.length, text.value.length)
    autogrow()
  })
}

function submit(): void {
  const trimmed = text.value.trim()
  if (!trimmed || props.sending || props.blocked) return
  emit('submit', { text: trimmed, attachments: props.attachments.slice() })
  text.value = ''
  dropdownSuppressed.value = false
  activeIndex.value = -1
  void nextTick(() => {
    autogrow()
    textareaEl.value?.focus()
  })
}

function onInput(): void {
  dropdownSuppressed.value = false
  activeIndex.value = text.value.startsWith('/') && props.autocomplete.length ? 0 : -1
  queryCommands()
}

/** Faust：失焦 200ms 后收起补全（点选候选用 mousedown.prevent 保持焦点）。 */
function onBlur(): void {
  if (blurTimer !== null) clearTimeout(blurTimer)
  blurTimer = setTimeout(() => {
    blurTimer = null
    dropdownSuppressed.value = true
    activeIndex.value = -1
  }, 200)
}

function onKeydown(event: KeyboardEvent): void {
  if (event.isComposing) return
  if (dropdownOpen.value) {
    if (event.key === 'ArrowDown') {
      event.preventDefault()
      activeIndex.value = Math.min(activeIndex.value + 1, props.autocomplete.length - 1)
      return
    }
    if (event.key === 'ArrowUp') {
      event.preventDefault()
      activeIndex.value = Math.max(activeIndex.value - 1, 0)
      return
    }
    if (event.key === 'Tab') {
      event.preventDefault()
      accept(activeIndex.value >= 0 ? activeIndex.value : 0)
      return
    }
    if (event.key === 'Enter' && !event.shiftKey) {
      if (activeIndex.value >= 0 && activeIndex.value < props.autocomplete.length) {
        const item = props.autocomplete[activeIndex.value]
        const insertion = item?.insert_text ?? item?.usage ?? item?.name ?? ''
        // 输入已经是这条无参命令本身时，Enter 直接发送（不再要求按两次）。
        if (item && insertion === text.value.trim() && !insertion.endsWith(' ')) {
          event.preventDefault()
          submit()
          return
        }
        event.preventDefault()
        accept(activeIndex.value)
        return
      }
    }
    if (event.key === 'Escape') {
      event.preventDefault()
      dropdownSuppressed.value = true
      activeIndex.value = -1
      return
    }
  }
  if (event.key === 'Tab' && text.value.startsWith('/')) {
    event.preventDefault()
    queryCommands()
    return
  }
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault()
    submit()
  }
}

function onPaste(event: ClipboardEvent): void {
  const files = Array.from(event.clipboardData?.files ?? [])
  if (!files.length) return
  event.preventDefault()
  emit('add-files', files)
}

function onDrop(event: DragEvent): void {
  event.preventDefault()
  const files = Array.from(event.dataTransfer?.files ?? [])
  if (files.length) emit('add-files', files)
}

function onDragover(event: DragEvent): void {
  event.preventDefault()
}

function removeChip(id: string): void {
  emit('remove-attachment', id)
}

function pickChipIcon(kind: AttachmentChip['kind']): string {
  return kind === 'image' ? ICONS.image ?? '' : ICONS.doc ?? ''
}

defineExpose({
  focus: () => textareaEl.value?.focus(),
  addText(value: string): void {
    text.value = value
    dropdownSuppressed.value = false
    void nextTick(() => {
      autogrow()
      queryCommands()
    })
  },
})

onBeforeUnmount(() => {
  if (errorTimer !== null) clearTimeout(errorTimer)
  if (chipTimer !== null) clearTimeout(chipTimer)
  if (blurTimer !== null) clearTimeout(blurTimer)
})
</script>

<template>
  <div
    ref="rootEl"
    id="textChatBar"
    :class="{
      'is-sending': sending,
      'is-error': inputTone === 'error',
      'is-anchored': anchored,
    }"
    :style="anchoredStyle"
    data-testid="composer"
    @dragover="onDragover"
    @drop="onDrop"
  >
    <div id="textChatAttachments" :hidden="!attachments.length">
      <span
        v-for="chip in attachments"
        :key="chip.id"
        class="composer-chip"
        :class="{
          'is-image': chip.kind === 'image',
          'is-uploading': chip.status === 'uploading',
          'is-failed': chip.status === 'failed',
          'just-added': chipPopId === chip.id,
        }"
        :title="chip.name"
        data-testid="attachment-chip"
      >
        <span class="composer-chip-icon" v-html="pickChipIcon(chip.kind)" />
        <span class="composer-chip-label">{{ chip.name }}</span>
        <button
          class="composer-chip-x"
          type="button"
          :aria-label="`移除 ${chip.name}`"
          @click="removeChip(chip.id)"
          v-html="ICONS.close"
        />
      </span>
    </div>

    <textarea
      ref="textareaEl"
      id="textChatInput"
      v-model="text"
      rows="1"
      :placeholder="placeholder"
      data-testid="chat-input"
      @input="onInput"
      @keydown="onKeydown"
      @paste="onPaste"
      @blur="onBlur"
    />

    <div id="textChatBarFooter">
      <button
        id="textChatAttachBtn"
        type="button"
        title="添加附件"
        aria-label="添加附件"
        data-testid="attach"
        @click="emit('pick-files')"
        v-html="ICONS.plus"
      />
      <span id="textChatHint" data-testid="composer-hint">
        {{ sending ? '发送中…' : hint }}
      </span>
      <span
        v-if="showUsage"
        id="contextMeter"
        data-testid="context-meter"
        :title="usageLabel"
      >
        {{ usageLabel }}
      </span>
      <button
        id="textChatSendBtn"
        type="button"
        title="发送"
        :disabled="!canSend"
        aria-label="发送"
        data-testid="send"
        @click="submit"
        v-html="ICONS.send"
      />
    </div>

    <SlashAutocomplete
      v-if="dropdownOpen"
      :items="autocomplete"
      :active-index="activeIndex"
      :anchor="anchor"
      @select="accept"
      @hover="(index) => (activeIndex = index)"
    />
  </div>
</template>
