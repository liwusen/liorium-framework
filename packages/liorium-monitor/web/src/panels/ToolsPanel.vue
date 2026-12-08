<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import CodeEditor from '../components/ui/CodeEditor.vue'
import EmptyState from '../components/ui/EmptyState.vue'
import type { RpcCaller } from '../rpc'
import { useTools } from '../stores/tools'
import type { JobInfo, ToolInfo } from '../types'

const props = defineProps<{ rpc: RpcCaller; refreshTick: number; pollMs?: number }>()
const {
  tools,
  jobs,
  selected,
  argsText,
  loading,
  invoking,
  error,
  refresh,
  select,
  invoke,
  dispose,
} = useTools(props.rpc, { pollMs: props.pollMs ?? 500 })
const query = ref('')

const filteredTools = computed(() => {
  const text = query.value.trim().toLowerCase()
  if (!text) return tools.value
  return tools.value.filter(
    (tool) =>
      tool.name.toLowerCase().includes(text) || tool.description.toLowerCase().includes(text),
  )
})
const schemaText = computed(() =>
  selected.value ? JSON.stringify(selected.value.schema ?? {}, null, 2) : '{}',
)
const selectedJobs = computed(() => {
  const name = selected.value?.name
  return name ? jobs.value.filter((job) => job.name === name) : []
})
const visibleJobs = computed(() =>
  showAllJobs.value ? selectedJobs.value : selectedJobs.value.slice(0, 1),
)
const lastJobId = ref('')
const showAllJobs = ref(false)

onMounted(() => void refresh())
onBeforeUnmount(dispose)
watch(() => props.refreshTick, () => void refresh())

function choose(tool: ToolInfo): void {
  select(tool)
  lastJobId.value = jobs.value.find((job) => job.name === tool.name)?.id ?? ''
}

async function startInvoke(): Promise<void> {
  const jobId = await invoke()
  if (jobId) lastJobId.value = jobId
}

async function copy(value: string): Promise<void> {
  try {
    await navigator.clipboard.writeText(value)
  } catch {
    // 忽略剪贴板权限失败。
  }
}

function stateTone(state: JobInfo['state']): string {
  if (state === 'done') return 'state-ok'
  if (state === 'error' || state === 'cancelled') return 'state-error'
  if (state === 'running') return 'state-running'
  return ''
}

function stateLabel(state: JobInfo['state']): string {
  if (state === 'running') return '运行中'
  if (state === 'done') return '完成'
  if (state === 'error') return '失败'
  if (state === 'cancelled') return '已取消'
  return state
}

function formatTime(job: JobInfo): string {
  const at = job.finished_at ?? job.started_at
  return at ? new Date(at).toLocaleString() : '…'
}

function argsSummary(job: JobInfo): string {
  try {
    return JSON.stringify(job.args ?? {})
  } catch {
    return String(job.args ?? '')
  }
}

function jobText(job: JobInfo): string {
  if (job.error) return job.error
  if (job.result_truncated) return `${String(job.result ?? '')}\n\n[已截断，原始大小 ${job.result_size ?? '?'} 字符]`
  if (job.result === null || job.result === undefined) return job.state === 'running' ? '运行中…' : '无返回内容'
  if (typeof job.result === 'string') return job.result
  try {
    return JSON.stringify(job.result, null, 2)
  } catch {
    return String(job.result)
  }
}
</script>

<template>
  <div v-if="error" class="banner error">{{ error }}</div>
  <div class="tools-layout">
    <aside class="tool-list">
      <input v-model="query" class="input" style="width: 100%; margin-bottom: 6px" placeholder="搜索工具" />
      <EmptyState v-if="filteredTools.length === 0" title="没有工具" :hint="loading ? '加载中…' : '当前 Agent 没有暴露工具。'" />
      <button
        v-for="tool in filteredTools"
        :key="tool.name"
        type="button"
        class="tool-row"
        :class="{ active: selected?.name === tool.name }"
        @click="choose(tool)"
      >
        <span class="name">{{ tool.name }}</span>
      </button>
    </aside>

    <section class="tool-main scroll">
      <EmptyState v-if="!selected" title="选择一个工具" hint="左侧列表来自当前 Agent 的原始工具集。" />
      <template v-else>
        <div class="card-head">
          <div>
            <h3>{{ selected.name }}</h3>
            <p>{{ selected.description || '无描述' }}</p>
          </div>
        </div>
        <div class="tool-grid">
          <div class="card">
            <div class="card-head"><h3>参数模板</h3><button type="button" class="btn btn-ghost btn-sm" @click="argsText = JSON.stringify({}, null, 2)">重置</button></div>
            <div style="height: 260px"><CodeEditor v-model="argsText" language="json" /></div>
            <div class="row" style="margin-top: 8px">
              <button type="button" class="btn btn-primary" :disabled="invoking" @click="startInvoke">
                {{ invoking ? '调用中…' : '调用工具' }}
              </button>
              <span class="small muted">在后台执行，不写入 Agent 事件流</span>
            </div>
          </div>
          <div class="card">
            <div class="card-head"><h3>Schema</h3><button type="button" class="btn btn-ghost btn-sm" @click="copy(schemaText)">复制</button></div>
            <pre class="json-view" style="max-height: 300px">{{ schemaText }}</pre>
          </div>
        </div>

        <div class="card results-card">
          <div class="card-head">
            <div>
              <h3>调用结果</h3>
              <p class="result-sub">
                {{ showAllJobs ? `${selected.name} 的全部调用结果` : `最近一次 ${selected.name} 的返回内容` }}；结果不会写入 Agent 事件流。
              </p>
            </div>
            <div class="row">
              <span v-if="selectedJobs.length > 0" class="small muted">共 {{ selectedJobs.length }} 次调用</span>
              <label v-if="selectedJobs.length > 1" class="check"><input v-model="showAllJobs" type="checkbox" />显示历史</label>
            </div>
          </div>
          <EmptyState v-if="visibleJobs.length === 0" title="还没有调用结果" hint="填写参数并点击“调用工具”，结果显示在这里。" />
          <div v-else class="result-list">
            <article v-for="job in visibleJobs" :key="job.id" class="result-item" :class="{ active: job.id === lastJobId }">
              <div class="result-meta">
                <span class="result-state" :class="stateTone(job.state)">
                  <span class="dot" />{{ stateLabel(job.state) }}
                </span>
                <span class="result-args" :title="argsSummary(job)">{{ argsSummary(job) }}</span>
                <span class="spacer" />
                <span v-if="job.result_truncated" class="result-note">已截断</span>
                <span class="muted small">{{ formatTime(job) }}</span>
                <button type="button" class="btn btn-ghost btn-sm" @click="copy(jobText(job))">复制结果</button>
              </div>
              <pre class="result-output">{{ jobText(job) }}</pre>
              <p v-if="!showAllJobs && selectedJobs.length > 1" class="result-more">
                还有 {{ selectedJobs.length - 1 }} 次历史调用，勾选“显示历史”查看。
              </p>
            </article>
          </div>
        </div>
      </template>
    </section>
  </div>
</template>
