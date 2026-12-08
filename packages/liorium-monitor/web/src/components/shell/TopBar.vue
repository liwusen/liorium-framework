<script setup lang="ts">
defineProps<{
  title: string
  subtitle?: string
  agentId?: string
  connected?: boolean
}>()
defineEmits<{ refresh: [] }>()
</script>

<template>
  <header class="topbar">
    <div class="topbar-left">
      <h2>{{ title }}</h2>
      <span v-if="subtitle" class="sub">{{ subtitle }}</span>
    </div>
    <div class="topbar-actions">
      <span v-if="agentId" class="badge badge-muted mono">agent: {{ agentId }}</span>
      <span class="badge" :class="connected ? 'badge-ok' : 'badge-error'">
        {{ connected ? '事件流已连接' : '事件流断开' }}
      </span>
      <button type="button" class="btn btn-ghost" @click="$emit('refresh')">刷新</button>
    </div>
  </header>
</template>
