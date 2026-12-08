<script setup lang="ts">
import type { NavItem } from './nav'

defineProps<{ items: NavItem[]; active: string }>()
defineEmits<{ navigate: [id: string] }>()
</script>

<template>
  <nav class="module-nav">
    <button
      v-for="item in items"
      :key="item.id"
      type="button"
      class="nav-btn"
      :class="{ active: active === item.id }"
      @click="$emit('navigate', item.id)"
    >
      <span>{{ item.icon }} {{ item.label }}</span>
      <small>{{ item.hint }}</small>
    </button>
  </nav>
</template>
