import { ref } from 'vue'
import type { RpcCaller } from '../rpc'
import type { AgentStatusInfo, HarnessInfo, MountInfo, RealmInfo, UsageInfo } from '../types'

export function useHarness(rpc: RpcCaller) {
  const info = ref<HarnessInfo | null>(null)
  const status = ref<AgentStatusInfo | null>(null)
  const usage = ref<UsageInfo | null>(null)
  const realms = ref<RealmInfo[]>([])
  const mounts = ref<MountInfo[]>([])
  const loading = ref(false)
  const error = ref('')

  async function refresh(): Promise<void> {
    loading.value = true
    error.value = ''
    try {
      const [nextInfo, nextStatus, nextUsage, nextRealms, nextMounts] = await Promise.all([
        rpc<HarnessInfo>('harness.info'),
        rpc<AgentStatusInfo>('harness.status'),
        rpc<UsageInfo>('harness.usage'),
        rpc<{ realms?: RealmInfo[] }>('harness.realms'),
        rpc<{ mounts?: MountInfo[] }>('vfs.mounts'),
      ])
      info.value = nextInfo
      status.value = nextStatus
      usage.value = nextUsage
      realms.value = Array.isArray(nextRealms.realms) ? nextRealms.realms : []
      mounts.value = Array.isArray(nextMounts.mounts) ? nextMounts.mounts : []
    } catch (exc) {
      error.value = exc instanceof Error ? exc.message : String(exc)
    } finally {
      loading.value = false
    }
  }

  return { info, status, usage, realms, mounts, loading, error, refresh }
}
