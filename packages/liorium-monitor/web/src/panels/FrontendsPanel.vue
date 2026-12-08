<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import EmptyState from '../components/ui/EmptyState.vue'
import JsonView from '../components/ui/JsonView.vue'
import StatusBadge from '../components/ui/StatusBadge.vue'
import type { RpcCaller } from '../rpc'
import type { FrontendInfo } from '../types'

const props = defineProps<{ rpc: RpcCaller; refreshTick: number }>()
const frontends = ref<FrontendInfo[]>([])
const selectedId = ref('')
const detail = ref<FrontendInfo | null>(null)
const loading = ref(false)
const detailLoading = ref(false)
const error = ref('')

async function refresh(): Promise<void> {
  loading.value = true
  error.value = ''
  try {
    const result = await props.rpc<{ frontends?: FrontendInfo[] }>('harness.frontends')
    frontends.value = Array.isArray(result.frontends) ? result.frontends : []
    if (selectedId.value) await open(selectedId.value, false)
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    loading.value = false
  }
}

async function open(id: string, showSpinner = true): Promise<void> {
  selectedId.value = id
  if (showSpinner) detailLoading.value = true
  error.value = ''
  try {
    const result = await props.rpc<{ frontend?: FrontendInfo }>('harness.frontend', { id })
    detail.value = result.frontend ?? null
  } catch (exc) {
    error.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    detailLoading.value = false
  }
}

function back(): void {
  selectedId.value = ''
  detail.value = null
}

onMounted(() => void refresh())
watch(() => props.refreshTick, () => void refresh())
</script>

<template>
  <div v-if="error" class="banner error">{{ error }}</div>

  <div v-if="!selectedId" class="scroll">
    <section class="card">
      <div class="card-head">
        <div>
          <h3>Frontends</h3>
          <p>当前会话注册的前端；点击任意一行进入详情页。</p>
        </div>
        <span class="small muted">{{ frontends.length }} 个</span>
      </div>
      <EmptyState v-if="frontends.length === 0" title="没有前端" :hint="loading ? '加载中…' : '前端目录里没有当前会话的实例。'" />
      <table v-else class="table frontend-table">
        <thead><tr><th>id</th><th>state</th><th>类型</th><th>HTTP</th><th>error</th><th /></tr></thead>
        <tbody>
          <tr v-for="item in frontends" :key="item.id" class="clickable-row" tabindex="0" @click="open(item.id)" @keydown.enter="open(item.id)">
            <td class="mono">{{ item.id }}</td>
            <td><StatusBadge :state="item.state" /></td>
            <td class="mono small">{{ item.type || item.source || '—' }}</td>
            <td class="mono small">{{ item.http.map((mount) => mount.url_path).join(', ') || '—' }}</td>
            <td class="path">{{ item.error || '—' }}</td>
            <td class="muted">→</td>
          </tr>
        </tbody>
      </table>
    </section>
  </div>

  <div v-else class="scroll frontend-detail">
    <div class="detail-nav">
      <button type="button" class="btn btn-ghost btn-sm" @click="back">← 返回 Frontends</button>
      <span class="small muted">frontend / {{ selectedId }}</span>
    </div>
    <EmptyState v-if="!detail && detailLoading" title="加载详情…" />
    <template v-else-if="detail">
      <section class="card">
        <div class="card-head">
          <div>
            <h3>{{ detail.id }}</h3>
            <p class="mono small">{{ detail.type || detail.source }}</p>
          </div>
          <StatusBadge :state="detail.state" />
        </div>
        <div class="frontend-facts">
          <div><span class="muted">conversation</span><b class="mono">{{ detail.conversation }}</b></div>
          <div><span class="muted">state</span><b>{{ detail.state }}</b></div>
          <div><span class="muted">requires</span><b class="mono">{{ detail.requires.join(', ') || '—' }}</b></div>
          <div><span class="muted">error</span><b class="path">{{ detail.error || '—' }}</b></div>
        </div>
      </section>

      <div class="frontend-detail-grid">
        <section class="card">
          <div class="card-head"><h3>配置</h3><span class="small muted">敏感字段已遮罩</span></div>
          <JsonView :value="detail.config" max-height="420px" />
        </section>
        <section class="card">
          <div class="card-head"><h3>运行时详情</h3><span class="small muted">describe()</span></div>
          <JsonView :value="detail.details" max-height="420px" />
        </section>
      </div>

      <section class="card">
        <div class="card-head"><h3>HTTP 挂载</h3><span class="small muted">{{ detail.http.length }} 个</span></div>
        <EmptyState v-if="detail.http.length === 0" title="没有 HTTP 挂载" hint="该前端可能只消费事件，或还没有挂载路由。" />
        <table v-else class="table">
          <thead><tr><th>prefix</th><th>URL</th><th>inflight</th><th>状态</th></tr></thead>
          <tbody>
            <tr v-for="mount in detail.http" :key="mount.prefix">
              <td class="mono">{{ mount.prefix }}</td>
              <td class="mono small">{{ mount.url_path }}</td>
              <td class="mono">{{ mount.inflight }}</td>
              <td>{{ mount.retired ? 'retired' : 'active' }}</td>
            </tr>
          </tbody>
        </table>
      </section>
    </template>
  </div>
</template>
