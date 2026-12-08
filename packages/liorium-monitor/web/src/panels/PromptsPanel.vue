<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import EmptyState from '../components/ui/EmptyState.vue'
import type { RpcCaller } from '../rpc'
import type { PromptPartInfo, PromptsInfo } from '../types'

const props = defineProps<{ rpc: RpcCaller; refreshTick: number }>()
const data = ref<PromptsInfo | null>(null)
const loading = ref(false)
const error = ref('')

const COLORS = ['#d63a3e', '#3a63d8', '#237a4b', '#96631a', '#7350c8', '#0f7c8a']

const parts = computed(() => data.value?.parts ?? [])
const totalChars = computed(() => parts.value.reduce((sum, part) => sum + part.text.length, 0))
const sources = computed(() => {
  const seen = new Map<string, { source: string; label: string; color: string }>()
  for (const part of parts.value) {
    if (!seen.has(part.source)) {
      seen.set(part.source, { source: part.source, label: part.label || part.source, color: colorFor(part.source) })
    }
  }
  return [...seen.values()]
})

async function refresh(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    data.value = await props.rpc<PromptsInfo>('harness.prompts')
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    loading.value = false
  }
}

onMounted(() => void refresh())
watch(() => props.refreshTick, () => void refresh())

function colorFor(source: string): string {
  let hash = 0
  for (let index = 0; index < source.length; index += 1) {
    hash = (hash * 31 + source.charCodeAt(index)) >>> 0
  }
  return COLORS[hash % COLORS.length] as string
}

function kindLabel(kind: string): string {
  if (kind === 'prompt_file') return 'prompt 文件'
  if (kind === 'realm') return 'realm 片段'
  if (kind === 'override') return '覆盖'
  if (kind === 'builtin') return '内置'
  return kind || '片段'
}

function partTitle(part: PromptPartInfo): string {
  return part.label || part.source
}

async function copyAll(): Promise<void> {
  try {
    await navigator.clipboard.writeText(data.value?.text ?? '')
  } catch {
    // 剪贴板权限不可用；不阻断浏览。
  }
}
</script>

<template>
  <div v-if="error" class="banner error">{{ error }}</div>
  <div class="scroll prompts-scroll">
    <section class="card">
      <div class="card-head">
        <div>
          <h3>System Prompt</h3>
          <p>当前回合发给模型的完整 system prompt，按来源拆成侧色带片段。</p>
        </div>
        <div class="row">
          <span class="small muted">{{ parts.length }} 段 · {{ totalChars.toLocaleString() }} 字符</span>
          <button type="button" class="btn btn-ghost btn-sm" @click="copyAll">复制全文</button>
        </div>
      </div>
      <div v-if="sources.length" class="prompt-legend">
        <span v-for="item in sources" :key="item.source" class="legend-item">
          <i :style="{ background: item.color }" />{{ item.label }}
        </span>
      </div>
      <EmptyState v-if="!loading && parts.length === 0" title="没有 system prompt" hint="harness 没有返回可展示的片段。" />
    </section>

    <article v-for="(part, index) in parts" :key="`${part.source}:${index}`" class="prompt-block" :style="{ borderLeftColor: colorFor(part.source) }">
      <div class="prompt-band" :style="{ background: colorFor(part.source) }" />
      <div class="prompt-body">
        <div class="prompt-head">
          <div>
            <strong>{{ partTitle(part) }}</strong>
            <span class="mono small muted">{{ part.source }}</span>
          </div>
          <div class="row">
            <span class="badge badge-muted">{{ kindLabel(part.kind) }}</span>
            <span class="small muted">{{ part.text.length.toLocaleString() }} 字符</span>
          </div>
        </div>
        <pre class="prompt-text">{{ part.text }}</pre>
      </div>
    </article>
  </div>
</template>
