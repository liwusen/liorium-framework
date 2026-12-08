<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import EmptyState from '../components/ui/EmptyState.vue'
import type { RpcCaller } from '../rpc'
import type { QueueItemInfo, QueuesInfo } from '../types'

const props = defineProps<{ rpc: RpcCaller; refreshTick: number }>()
const data = ref<QueuesInfo | null>(null)
const loading = ref(false)
const error = ref('')
const selectedId = ref('')

const selected = computed(() =>
  data.value?.items.find((item) => item.id === selectedId.value) ?? null,
)

async function refresh(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    data.value = await props.rpc<QueuesInfo>('harness.queues')
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    loading.value = false
  }
}

onMounted(() => void refresh())
watch(() => props.refreshTick, () => void refresh())

function bucketOf(id: string): string {
  return data.value?.buckets.find((bucket) => bucket.id === id)?.label ?? id
}

function ageText(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return '—'
  if (seconds < 1) return '<1s'
  if (seconds < 60) return `${seconds.toFixed(1)}s`
  return `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`
}

function deadlineText(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return '—'
  if (seconds <= 0) return '已到期'
  return `${seconds.toFixed(1)}s`
}

function textOf(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'string') return value
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}
</script>

<template>
  <div v-if="error" class="banner error">{{ error }}</div>
  <div class="scroll" style="display: flex; flex-direction: column; gap: 12px">
    <section class="card">
      <div class="card-head">
        <div>
          <h3>输入事件队列</h3>
          <p>当前 pending 条目按 bucket 分组；这里是只读快照。</p>
        </div>
        <div class="row">
          <span class="small muted">depth {{ data?.queue_depth ?? 0 }}</span>
          <span class="small muted">context {{ data?.pending_context ?? 0 }}</span>
        </div>
      </div>
      <div class="queue-summary">
        <div><span class="muted">队列深度</span><strong>{{ data?.queue_depth ?? 0 }}</strong></div>
        <div><span class="muted">Context pending</span><strong>{{ data?.pending_context ?? 0 }}</strong></div>
        <div><span class="muted">QUEUE_MAX</span><strong>{{ data?.queue_max ?? '—' }}</strong></div>
        <div><span class="muted">环境节流</span><strong>{{ data?.env_remaining ? `${data.env_remaining.toFixed(1)}s` : '就绪' }}</strong></div>
      </div>
    </section>

    <div class="bucket-grid">
      <article v-for="bucket in data?.buckets ?? []" :key="bucket.id" class="bucket-card" :class="{ zero: bucket.count === 0 }">
        <div class="bucket-top"><span class="bucket-id">{{ bucket.label }}</span><span class="small muted">{{ bucket.opens_turn ? '开回合' : '不开回合' }}</span></div>
        <strong class="bucket-count">{{ bucket.count }}</strong>
        <p>{{ bucket.description }}</p>
      </article>
    </div>

    <section class="card">
      <div class="card-head">
        <div>
          <h3>Pending 条目</h3>
          <p v-if="data?.batch_window">
            合批 {{ data.batch_window.quiet_gap }}s 静默 / {{ data.batch_window.max_age }}s 上限 / {{ data.batch_window.max_size }} 条
          </p>
        </div>
        <span class="small muted">{{ data?.items.length ?? 0 }} 条</span>
      </div>
      <EmptyState v-if="!data || data.items.length === 0" title="队列为空" :hint="loading ? '加载中…' : '当前没有待处理入站条目。'" />
      <table v-else class="table queue-table">
        <thead><tr><th>bucket</th><th>state</th><th>source</th><th>origin</th><th>内容</th><th>排队</th><th>deadline</th></tr></thead>
        <tbody>
          <tr v-for="item in data.items" :key="`${item.source}:${item.id}`" class="clickable-row" :class="{ active: item.id === selectedId }" @click="selectedId = item.id">
            <td><span class="bucket-chip">{{ bucketOf(item.bucket) }}</span></td>
            <td><span class="badge badge-muted">{{ item.state }}</span></td>
            <td class="mono">{{ item.source }}</td>
            <td class="mono">{{ item.origin || '—' }}</td>
            <td class="queue-text" :title="item.text">{{ item.text || '—' }}</td>
            <td class="mono">{{ ageText(item.age_seconds) }}</td>
            <td class="mono">{{ deadlineText(item.deadline_in_seconds) }}</td>
          </tr>
        </tbody>
      </table>
    </section>

    <section v-if="selected" class="card queue-detail">
      <div class="card-head">
        <div>
          <h3>{{ selected.id }}</h3>
          <p>{{ bucketOf(selected.bucket) }} · {{ selected.source }} · {{ selected.origin || '无 origin' }}</p>
        </div>
        <button type="button" class="btn btn-ghost btn-sm" @click="selectedId = ''">关闭</button>
      </div>
      <div class="queue-detail-meta">
        <span>state <b class="mono">{{ selected.state }}</b></span>
        <span>排队 <b class="mono">{{ ageText(selected.age_seconds) }}</b></span>
        <span>deadline <b class="mono">{{ deadlineText(selected.deadline_in_seconds) }}</b></span>
      </div>
      <pre class="queue-detail-text">{{ selected.text || '（无文本）' }}</pre>
      <details>
        <summary class="small muted">extra / 原始字段</summary>
        <pre class="json-view" style="margin-top: 8px">{{ textOf({ ...selected, text: undefined }) }}</pre>
      </details>
    </section>
  </div>
</template>
