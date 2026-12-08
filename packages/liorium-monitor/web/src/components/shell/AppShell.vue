<script setup lang="ts">
import SidebarNav from './SidebarNav.vue'
import type { NavItem } from './nav'
import TopBar from './TopBar.vue'

defineProps<{
  items: NavItem[]
  active: string
  title: string
  subtitle?: string
  agentId?: string
  connected?: boolean
}>()
defineEmits<{ navigate: [id: string]; refresh: [] }>()
</script>

<template>
  <div class="app-shell">
    <aside class="sidebar">
      <div class="brand">
        <span class="brand-eyebrow">Liorium · Agent Monitor</span>
        <h1>Monitor</h1>
        <p>{{ agentId || '等待 Agent 信息' }}</p>
      </div>
      <SidebarNav :items="items" :active="active" @navigate="$emit('navigate', $event)" />
      <div class="small muted" style="margin-top: auto">
        单 Agent 调试控制台<br />
        事件只读 · VFS 可写
      </div>
    </aside>
    <main class="main-panel">
      <TopBar
        :title="title"
        :subtitle="subtitle"
        :agent-id="agentId"
        :connected="connected"
        @refresh="$emit('refresh')"
      />
      <div class="content-area">
        <slot />
      </div>
    </main>
  </div>
</template>
