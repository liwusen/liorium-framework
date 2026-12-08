<script setup lang="ts">
import { computed, onMounted, watch } from 'vue'
import EmptyState from '../components/ui/EmptyState.vue'
import type { RpcCaller } from '../rpc'
import { useHarness } from '../stores/harness'

const props = defineProps<{ rpc: RpcCaller; refreshTick: number }>()
const harness = useHarness(props.rpc)

const usage = computed(() => harness.usage.value)
const totals = computed(() => {
  const raw = usage.value?.totals
  return raw && typeof raw === 'object' ? Object.entries(raw) : []
})
const context = computed(() => {
  const data = usage.value
  const reported = data?.context_reported === true
  const tokens = data?.context_tokens ?? 0
  const window = data?.context_window ?? 0
  const stale = data?.context_stale === true
  return {
    reported,
    stale,
    tokens,
    window,
    threshold: data?.compact_threshold ?? 0,
    ratio: window > 0 && reported && !stale ? Math.min(100, (tokens / window) * 100) : 0,
  }
})

onMounted(() => void harness.refresh())
watch(() => props.refreshTick, () => void harness.refresh())

function valueOf(value: unknown): string {
  if (value === null || value === undefined) return '—'
  if (typeof value === 'object') {
    try {
      return JSON.stringify(value)
    } catch {
      return String(value)
    }
  }
  return String(value)
}
</script>

<template>
  <div v-if="harness.error.value" class="banner error">{{ harness.error.value }}</div>
  <div class="scroll" style="display: flex; flex-direction: column; gap: 12px">
    <section class="card">
      <div class="card-head"><h3>上下文</h3><span class="mono small">{{ usage?.model ?? '' }}</span></div>
      <div class="row" style="margin-bottom: 8px">
        <strong class="mono">{{ context.reported ? `${context.tokens} / ${context.window || '?'}` : '未上报' }}</strong>
        <span v-if="context.stale" class="badge badge-warn">压缩后待重报</span>
        <span v-if="context.threshold" class="small muted">压缩阈值 {{ context.threshold }}</span>
      </div>
      <div class="progress"><i :style="{ width: `${context.ratio}%` }" /></div>
    </section>

    <section class="card">
      <div class="card-head"><h3>UsageTotals</h3><span class="small muted">持久累计</span></div>
      <EmptyState v-if="totals.length === 0" title="没有用量数据" />
      <table v-else class="table">
        <tbody>
          <tr v-for="[key, value] in totals" :key="key">
            <td class="muted mono">{{ key }}</td><td class="mono">{{ valueOf(value) }}</td>
          </tr>
        </tbody>
      </table>
    </section>
  </div>
</template>
