<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{ state?: string | null; label?: string }>()
const text = computed(() => props.label ?? props.state ?? 'unknown')
const cls = computed(() => {
  const state = String(props.state ?? '').toLowerCase()
  if (['running', 'done', 'live', 'ok', 'connected'].includes(state)) return 'badge-ok'
  if (['error', 'failed', 'cancelled', 'closed', 'disconnected'].includes(state)) return 'badge-error'
  if (['starting', 'stopping', 'connecting', 'pending'].includes(state)) return 'badge-warn'
  return 'badge-muted'
})
</script>

<template>
  <span class="badge" :class="cls">{{ text }}</span>
</template>
