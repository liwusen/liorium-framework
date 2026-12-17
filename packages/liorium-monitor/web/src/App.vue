<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import AppShell from './components/shell/AppShell.vue'
import type { NavItem } from './components/shell/nav'
import EventsPanel from './panels/EventsPanel.vue'
import FrontendsPanel from './panels/FrontendsPanel.vue'
import OverviewPanel from './panels/OverviewPanel.vue'
import PromptsPanel from './panels/PromptsPanel.vue'
import QueuesPanel from './panels/QueuesPanel.vue'
import RealmsPanel from './panels/RealmsPanel.vue'
import StreamPanel from './panels/StreamPanel.vue'
import ToolsPanel from './panels/ToolsPanel.vue'
import UsagePanel from './panels/UsagePanel.vue'
import VfsPanel from './panels/VfsPanel.vue'
import { createRpc } from './rpc'
import { resolveRuntime, stripTokenFromUrl } from './runtime'
import { EventBuffer } from './events/buffer'
import type { EventFrame } from './types'

const NAV: NavItem[] = [
  { id: 'overview', label: 'Overview', hint: 'Agent / 上下文 / CacheEpoch', icon: '◉' },
  { id: 'queues', label: 'Inbox', hint: 'bucket · 输入队列', icon: '⇥' },
  { id: 'prompts', label: 'System Prompt', hint: '来源色带 · 全文', icon: '¶' },
  { id: 'events', label: 'Events', hint: '14 类帧 · 回合 / 原始视图', icon: '≡' },
  { id: 'stream', label: 'Stream', hint: 'watch · 拼图 · 时间轴 · 结果', icon: '▶' },
  { id: 'tools', label: 'Tools', hint: 'schema · 调用结果', icon: '⚙' },
  { id: 'vfs', label: 'VFS', hint: '浏览 / 编辑 / 删除 / 查找', icon: '▤' },
  { id: 'realms', label: 'Realms', hint: '状态 · 工具 · 挂载', icon: '◇' },
  { id: 'frontends', label: 'Frontends', hint: '状态 · 配置 · 二级详情', icon: '▣' },
  { id: 'usage', label: 'Usage', hint: '累计用量 · 上下文占用', icon: '∑' },
]

const runtime = resolveRuntime(window.location.href)
stripTokenFromUrl(window.location.href)
const rpc = createRpc(runtime)
const buffer = new EventBuffer(2000, 64 * 1024 * 1024)

const active = ref('overview')
const connected = ref(false)
const agentId = ref('')
const conversation = ref('')
const frames = ref<EventFrame[]>([])
const streamEpoch = ref(0)
const refreshTick = ref(0)
const jobPollMs = ref(500)
let socket: WebSocket | null = null
let reconnectTimer = 0
let stopped = false
let serverStopped = false
let lastSeq = 0

const activeNav = computed(() => NAV.find((item) => item.id === active.value) ?? NAV[0]!)
const subtitle = computed(() => {
  const bits: string[] = []
  if (conversation.value) bits.push(`conversation ${conversation.value}`)
  if (frames.value.length) bits.push(`${frames.value.length} 帧缓冲`)
  return bits.join(' · ')
})

function connect(): void {
  if (stopped || socket) return
  const ws = new WebSocket(runtime.ws('ws'))
  socket = ws
  ws.onopen = () => {
    connected.value = true
    serverStopped = false
  }
  ws.onmessage = (event) => {
    let payload: Record<string, unknown>
    try {
      payload = JSON.parse(String(event.data)) as Record<string, unknown>
    } catch {
      return
    }
    const type = String(payload.type ?? '')
    if (type === 'hello') {
      agentId.value = String(payload.agent_id ?? '')
      conversation.value = String(payload.conversation ?? '')
      jobPollMs.value = Number(payload.job_poll_ms) || 500
      const events = Array.isArray(payload.events) ? (payload.events as EventFrame[]) : []
      buffer.replace(events)
      frames.value = buffer.snapshot()
      lastSeq = events[events.length - 1]?.seq ?? 0
      streamEpoch.value += 1
      return
    }
    if (type === 'event') {
      const seq = Number(payload.seq)
      if (!Number.isFinite(seq) || seq <= lastSeq) return
      const frame: EventFrame = {
        seq,
        ts: Number(payload.ts) || Date.now(),
        event: (payload.event && typeof payload.event === 'object' ? payload.event : {}) as Record<string, unknown>,
      }
      buffer.append(frame)
      frames.value = buffer.snapshot()
      lastSeq = seq
      return
    }
    if (type === 'closed') {
      serverStopped = true
      connected.value = false
    }
  }
  ws.onerror = () => {
    connected.value = false
  }
  ws.onclose = () => {
    connected.value = false
    socket = null
    if (!stopped && !serverStopped) {
      window.clearTimeout(reconnectTimer)
      reconnectTimer = window.setTimeout(connect, 1500)
    }
  }
}

function refresh(): void {
  refreshTick.value += 1
}

onMounted(connect)
onBeforeUnmount(() => {
  stopped = true
  window.clearTimeout(reconnectTimer)
  socket?.close()
  socket = null
})
</script>

<template>
  <AppShell
    :items="NAV"
    :active="active"
    :title="activeNav.label"
    :subtitle="subtitle"
    :agent-id="agentId"
    :connected="connected"
    @navigate="active = $event"
    @refresh="refresh"
  >
    <div v-show="active === 'overview'" class="panel-host">
      <OverviewPanel :rpc="rpc" :refresh-tick="refreshTick" />
    </div>
    <div v-show="active === 'events'" class="panel-host">
      <EventsPanel :frames="frames" :connected="connected" :stream-epoch="streamEpoch" />
    </div>
    <div v-show="active === 'stream'" class="panel-host">
      <StreamPanel
        :rpc="rpc"
        :refresh-tick="refreshTick"
        :frames="frames"
        :active="active === 'stream'"
      />
    </div>
    <div v-show="active === 'queues'" class="panel-host">
      <QueuesPanel :rpc="rpc" :refresh-tick="refreshTick" />
    </div>
    <div v-show="active === 'prompts'" class="panel-host">
      <PromptsPanel :rpc="rpc" :refresh-tick="refreshTick" />
    </div>
    <div v-show="active === 'tools'" class="panel-host">
      <ToolsPanel :rpc="rpc" :refresh-tick="refreshTick" :poll-ms="jobPollMs" />
    </div>
    <div v-show="active === 'vfs'" class="panel-host">
      <VfsPanel :rpc="rpc" :refresh-tick="refreshTick" />
    </div>
    <div v-show="active === 'realms'" class="panel-host">
      <RealmsPanel :rpc="rpc" :refresh-tick="refreshTick" />
    </div>
    <div v-show="active === 'frontends'" class="panel-host">
      <FrontendsPanel :rpc="rpc" :refresh-tick="refreshTick" />
    </div>
    <div v-show="active === 'usage'" class="panel-host">
      <UsagePanel :rpc="rpc" :refresh-tick="refreshTick" />
    </div>
  </AppShell>
</template>
