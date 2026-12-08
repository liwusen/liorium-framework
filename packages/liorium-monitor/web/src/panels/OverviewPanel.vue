<script setup lang="ts">
import { computed, onMounted, watch } from 'vue'
import type { RpcCaller } from '../rpc'
import { useHarness } from '../stores/harness'
import EmptyState from '../components/ui/EmptyState.vue'
import StatusBadge from '../components/ui/StatusBadge.vue'

const props = defineProps<{ rpc: RpcCaller; refreshTick: number }>()
const harness = useHarness(props.rpc)

const statusText = computed(() => {
  if (harness.status.value?.running) return 'running'
  if (harness.status.value?.closed) return 'closed'
  if (harness.status.value?.started) return 'idle'
  return 'unknown'
})
const context = computed(() => {
  const usage = harness.usage.value
  const reported = usage?.context_reported === true
  const tokens = usage?.context_tokens ?? 0
  const window = usage?.context_window ?? harness.status.value?.context_window ?? 0
  return {
    reported,
    stale: usage?.context_stale === true,
    tokens,
    window,
    threshold: usage?.compact_threshold ?? harness.status.value?.compact_threshold ?? 0,
    ratio: window > 0 && reported && !usage?.context_stale ? Math.min(100, (tokens / window) * 100) : 0,
  }
})
const epoch = computed(() => harness.status.value?.epoch ?? {})
const buckets = computed(() => harness.status.value?.pending_by_bucket ?? [])

onMounted(() => void harness.refresh())
watch(() => props.refreshTick, () => void harness.refresh())

function show(value: unknown): string {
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
  <div class="scroll" style="display: flex; flex-direction: column; gap: 12px">
    <div v-if="harness.error.value" class="banner error">{{ harness.error.value }}</div>
    <div v-if="!harness.info.value && !harness.loading.value" class="card">
      <EmptyState title="还没有 Agent 信息" hint="点击右上角刷新，或确认 monitor realm 正在运行。" />
    </div>
    <template v-else>
      <section class="grid">
        <div class="stat"><div class="k">Agent</div><div class="v">{{ show(harness.info.value?.agent_id) }}</div></div>
        <div class="stat"><div class="k">状态</div><div class="v"><StatusBadge :state="statusText" /></div></div>
        <div class="stat"><div class="k">模型</div><div class="v">{{ show(harness.info.value?.model) }}</div></div>
        <div class="stat"><div class="k">API 格式</div><div class="v">{{ show(harness.info.value?.api_format) }}</div></div>
        <div class="stat"><div class="k">Thread</div><div class="v">{{ show(harness.info.value?.thread_id) }}</div></div>
        <div class="stat"><div class="k">Turn</div><div class="v">{{ show(harness.info.value?.turn_id || harness.status.value?.turn_id) }}</div></div>
        <div class="stat"><div class="k">消息数</div><div class="v">{{ show(harness.status.value?.messages) }}</div></div>
        <div class="stat"><div class="k">队列 / 待注入</div><div class="v">{{ show(harness.status.value?.queue_depth) }} / {{ show(harness.status.value?.pending_context) }}</div></div>
      </section>

      <section class="card">
        <div class="card-head"><h3>上下文占用</h3><span class="small muted">CacheEpoch #{{ show(epoch.value) }}</span></div>
        <div class="row" style="margin-bottom: 8px">
          <span class="mono small">
            {{ context.reported ? `${context.tokens} / ${context.window || '?'}` : '未上报' }}
          </span>
          <span v-if="context.stale" class="badge badge-warn">压缩后待重报</span>
          <span v-if="context.threshold" class="small muted">阈值 {{ context.threshold }}</span>
        </div>
        <div class="progress"><i :style="{ width: `${context.ratio}%` }" /></div>
      </section>

      <section class="grid">
        <div class="card">
          <div class="card-head"><h3>运行环境</h3></div>
          <table class="table">
            <tbody>
              <tr><td class="muted">workspace</td><td class="path">{{ show(harness.info.value?.workspace_root) }}</td></tr>
              <tr><td class="muted">inbox</td><td class="path">{{ show(harness.info.value?.inbox_dir) }}</td></tr>
              <tr><td class="muted">conversation</td><td class="mono">{{ show(harness.info.value?.conversation) }}</td></tr>
              <tr><td class="muted">spec fp</td><td class="path">{{ show(harness.status.value?.spec_fingerprint) }}</td></tr>
              <tr><td class="muted">started / closed</td><td class="mono">{{ show(harness.status.value?.started) }} / {{ show(harness.status.value?.closed) }}</td></tr>
            </tbody>
          </table>
        </div>
        <div class="card">
          <div class="card-head"><h3>CacheEpoch</h3></div>
          <table class="table">
            <tbody>
              <tr><td class="muted">value</td><td class="mono">{{ show(epoch.value) }}</td></tr>
              <tr><td class="muted">tool_schema_fp</td><td class="path">{{ show(epoch.tool_schema_fp) }}</td></tr>
              <tr><td class="muted">prompt_fp</td><td class="path">{{ show(epoch.prompt_fp) }}</td></tr>
              <tr><td class="muted">reason</td><td>{{ show(epoch.reason) }}</td></tr>
            </tbody>
          </table>
        </div>
        <div class="card">
          <div class="card-head"><h3>积压桶</h3></div>
          <EmptyState v-if="buckets.length === 0" title="没有积压" />
          <table v-else class="table">
            <tbody>
              <tr v-for="bucket in buckets" :key="bucket[0]">
                <td class="mono">{{ bucket[0] }}</td><td class="mono">{{ bucket[1] }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div class="card">
          <div class="card-head"><h3>VFS 挂载</h3><span class="small muted">{{ harness.mounts.value.length }} 个</span></div>
          <EmptyState v-if="harness.mounts.value.length === 0" title="没有挂载" />
          <table v-else class="table">
            <tbody>
              <tr v-for="mount in harness.mounts.value" :key="mount.prefix">
                <td class="mono">{{ mount.prefix }}</td>
                <td><span class="badge" :class="mount.readonly ? 'badge-warn' : 'badge-ok'">{{ mount.readonly ? 'readonly' : 'writable' }}</span></td>
                <td class="path">{{ mount.owner_id }}</td>
              </tr>
            </tbody>
          </table>
        </div>
      </section>
    </template>
  </div>
</template>
