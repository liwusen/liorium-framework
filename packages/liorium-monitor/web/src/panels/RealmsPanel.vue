<script setup lang="ts">
import { onMounted, ref, watch } from 'vue'
import EmptyState from '../components/ui/EmptyState.vue'
import JsonView from '../components/ui/JsonView.vue'
import StatusBadge from '../components/ui/StatusBadge.vue'
import type { RpcCaller } from '../rpc'
import { useHarness } from '../stores/harness'
import type { RealmDetailInfo } from '../types'

const props = defineProps<{ rpc: RpcCaller; refreshTick: number }>()
const harness = useHarness(props.rpc)
const selectedId = ref('')
const detail = ref<RealmDetailInfo | null>(null)
const detailLoading = ref(false)
const detailError = ref('')

async function refresh(): Promise<void> {
  await harness.refresh()
  if (selectedId.value) await open(selectedId.value, false)
}

async function open(id: string, showSpinner = true): Promise<void> {
  selectedId.value = id
  if (showSpinner) detailLoading.value = true
  detailError.value = ''
  try {
    const result = await props.rpc<{ realm?: RealmDetailInfo }>('harness.realm', { id })
    detail.value = result.realm ?? null
  } catch (exc) {
    detailError.value = exc instanceof Error ? exc.message : String(exc)
  } finally {
    detailLoading.value = false
  }
}

function back(): void {
  selectedId.value = ''
  detail.value = null
  detailError.value = ''
}

onMounted(() => void refresh())
watch(() => props.refreshTick, () => void refresh())
</script>

<template>
  <div v-if="harness.error.value" class="banner error">{{ harness.error.value }}</div>

  <div v-if="!selectedId" class="scroll">
    <section class="card">
      <div class="card-head">
        <div>
          <h3>Realms</h3>
          <p>点击任意 realm 查看配置、工具、挂载与钩子详情。</p>
        </div>
        <span class="small muted">{{ harness.realms.value.length }} 个</span>
      </div>
      <EmptyState v-if="harness.realms.value.length === 0" title="没有 realm" :hint="harness.loading.value ? '加载中…' : 'Agent 状态里没有 realms。'" />
      <table v-else class="table realm-table">
        <thead><tr><th>id</th><th>state</th><th>tools</th><th>mounts</th><th>context</th><th>error</th><th /></tr></thead>
        <tbody>
          <tr v-for="realm in harness.realms.value" :key="realm.id" class="clickable-row" tabindex="0" @click="open(realm.id)" @keydown.enter="open(realm.id)">
            <td class="mono">{{ realm.id }}</td>
            <td><StatusBadge :state="realm.state" /></td>
            <td class="mono small">{{ (realm.tools ?? []).join(', ') || '—' }}</td>
            <td class="mono small">{{ (realm.mounts ?? []).join(', ') || '—' }}</td>
            <td class="mono small">
              due {{ realm.context_due ?? 0 }} · injected {{ realm.context_injections ?? 0 }}
              <span v-if="realm.shared" class="badge badge-muted" style="margin-left: 6px">tree</span>
            </td>
            <td class="path">{{ realm.error || '—' }}</td>
            <td class="muted">→</td>
          </tr>
        </tbody>
      </table>
    </section>
  </div>

  <div v-else class="scroll realm-detail">
    <div class="detail-nav">
      <button type="button" class="btn btn-ghost btn-sm" @click="back">← 返回 Realms</button>
      <span class="small muted">realm / {{ selectedId }}</span>
    </div>
    <div v-if="detailError" class="banner error">{{ detailError }}</div>
    <EmptyState v-if="!detail && detailLoading" title="加载详情…" />
    <template v-else-if="detail">
      <section class="card">
        <div class="card-head">
          <div>
            <h3>{{ detail.id }}</h3>
            <p class="mono small">{{ detail.class }}</p>
          </div>
          <div class="row">
            <span v-if="detail.shared" class="badge badge-muted">tree</span>
            <StatusBadge :state="detail.state" />
          </div>
        </div>
        <div class="realm-facts">
          <div><span class="muted">scope</span><b class="mono">{{ detail.instance_scope || '—' }} / {{ detail.state_scope || '—' }}</b></div>
          <div><span class="muted">context</span><b class="mono">every {{ detail.context_every }} · due {{ detail.context_due }} · injected {{ detail.context_injections }}</b></div>
          <div><span class="muted">requires</span><b class="mono">{{ detail.requires.join(', ') || '—' }}</b></div>
          <div><span class="muted">error</span><b class="path">{{ detail.error || '—' }}</b></div>
        </div>
      </section>

      <div class="realm-detail-grid">
        <section class="card">
          <div class="card-head"><h3>配置</h3><span class="small muted">敏感字段已遮罩</span></div>
          <JsonView :value="detail.config" max-height="420px" />
        </section>
        <section class="card">
          <div class="card-head"><h3>工具</h3><span class="small muted">{{ detail.tools.length }} 个</span></div>
          <EmptyState v-if="detail.tools.length === 0" title="没有工具" />
          <table v-else class="table">
            <thead><tr><th>name</th><th>description</th></tr></thead>
            <tbody>
              <tr v-for="tool in detail.tools" :key="tool.name">
                <td class="mono">{{ tool.name }}</td><td class="small">{{ tool.description || '—' }}</td>
              </tr>
            </tbody>
          </table>
        </section>
      </div>

      <div class="realm-detail-grid">
        <section class="card">
          <div class="card-head"><h3>挂载</h3><span class="small muted">{{ detail.mounts.length }} 个</span></div>
          <EmptyState v-if="detail.mounts.length === 0" title="没有挂载" />
          <div v-else class="row">
            <span v-for="mount in detail.mounts" :key="mount" class="badge badge-muted mono">{{ mount }}</span>
          </div>
        </section>
        <section class="card">
          <div class="card-head"><h3>钩子</h3><span class="small muted">{{ detail.hooks.length }} 个</span></div>
          <EmptyState v-if="detail.hooks.length === 0" title="使用基类默认实现" />
          <div v-else class="row">
            <span v-for="hook in detail.hooks" :key="hook" class="badge badge-muted mono">{{ hook }}</span>
          </div>
        </section>
      </div>

      <section class="card">
        <div class="card-head"><h3>Prompt fragment</h3><span class="small muted">{{ detail.prompt_fragment.length }} 字符</span></div>
        <pre v-if="detail.prompt_fragment" class="realm-prompt">{{ detail.prompt_fragment }}</pre>
        <EmptyState v-else title="没有 prompt fragment" />
      </section>
    </template>
  </div>
</template>
