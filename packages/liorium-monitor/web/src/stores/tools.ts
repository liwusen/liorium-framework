import { ref } from 'vue'
import type { RpcCaller } from '../rpc'
import type { JobInfo, ToolInfo } from '../types'

export interface ToolStoreOptions {
  pollMs?: number
}

export function useTools(rpc: RpcCaller, options: ToolStoreOptions = {}) {
  const pollMs = options.pollMs ?? 500
  const tools = ref<ToolInfo[]>([])
  const jobs = ref<JobInfo[]>([])
  const selected = ref<ToolInfo | null>(null)
  const argsText = ref('{}')
  const loading = ref(false)
  const invoking = ref(false)
  const error = ref('')
  const timers = new Set<number>()

  async function refresh(): Promise<void> {
    loading.value = true
    error.value = ''
    try {
      const [listing, recent] = await Promise.all([
        rpc<{ tools?: ToolInfo[] }>('tools.list'),
        rpc<{ jobs?: JobInfo[] }>('tools.jobs', { limit: 50 }),
      ])
      tools.value = Array.isArray(listing.tools) ? listing.tools : []
      jobs.value = Array.isArray(recent.jobs) ? recent.jobs : []
      if (!selected.value) select(tools.value[0] ?? null)
    } catch (exc) {
      error.value = exc instanceof Error ? exc.message : String(exc)
    } finally {
      loading.value = false
    }
  }

  function select(tool: ToolInfo | null): void {
    selected.value = tool
    argsText.value = tool ? JSON.stringify(templateFor(tool.schema), null, 2) : '{}'
  }

  function upsertJob(job: JobInfo): void {
    const index = jobs.value.findIndex((item) => item.id === job.id)
    if (index < 0) jobs.value = [job, ...jobs.value]
    else {
      const next = jobs.value.slice()
      next[index] = job
      jobs.value = next
    }
  }

  async function poll(jobId: string): Promise<void> {
    while (true) {
      await new Promise((resolve) => {
        const timer = window.setTimeout(resolve, pollMs)
        timers.add(timer)
      })
      try {
        const payload = await rpc<{ job: JobInfo }>('tools.job', { id: jobId })
        upsertJob(payload.job)
        if (payload.job.state !== 'running') return
      } catch (exc) {
        error.value = exc instanceof Error ? exc.message : String(exc)
        return
      }
    }
  }

  async function invoke(): Promise<string | null> {
    const tool = selected.value
    if (!tool || !tool.invokable) return null
    invoking.value = true
    error.value = ''
    try {
      const args = JSON.parse(argsText.value || '{}') as Record<string, unknown>
      if (!args || typeof args !== 'object' || Array.isArray(args)) {
        throw new Error('args 必须是 JSON 对象')
      }
      const result = await rpc<{ job_id: string }>('tools.invoke', { name: tool.name, args })
      const now = Date.now()
      upsertJob({
        id: result.job_id,
        name: tool.name,
        args,
        state: 'running',
        started_at: now,
        finished_at: null,
        result: null,
        error: null,
      })
      void poll(result.job_id)
      return result.job_id
    } catch (exc) {
      error.value = exc instanceof Error ? exc.message : String(exc)
      return null
    } finally {
      invoking.value = false
    }
  }

  function dispose(): void {
    for (const timer of timers) window.clearTimeout(timer)
    timers.clear()
  }

  return { tools, jobs, selected, argsText, loading, invoking, error, refresh, select, invoke, dispose }
}

function templateFor(schema: Record<string, unknown>): Record<string, unknown> {
  const properties = schema.properties
  if (!properties || typeof properties !== 'object' || Array.isArray(properties)) return {}
  const out: Record<string, unknown> = {}
  for (const [key, raw] of Object.entries(properties as Record<string, unknown>)) {
    const spec = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
    if ('default' in spec) out[key] = spec.default
    else {
      const type = spec.type
      out[key] = type === 'number' || type === 'integer' ? 0 : type === 'boolean' ? false : type === 'array' ? [] : type === 'object' ? {} : ''
    }
  }
  return out
}
