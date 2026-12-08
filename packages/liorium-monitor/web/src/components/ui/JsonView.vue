<script setup lang="ts">
import { computed } from 'vue'

const props = defineProps<{ value: unknown; maxHeight?: string }>()
const pretty = computed(() => {
  try {
    return JSON.stringify(props.value, null, 2)
  } catch {
    return String(props.value)
  }
})
const style = computed(() => (props.maxHeight ? { maxHeight: props.maxHeight } : undefined))

async function copy(): Promise<void> {
  try {
    await navigator.clipboard.writeText(pretty.value)
  } catch {
    // clipboard 权限不可用时静默；用户仍可手动选中。
  }
}
</script>

<template>
  <div class="row" style="margin-bottom: 6px">
    <button type="button" class="btn btn-ghost btn-sm" @click="copy">复制 JSON</button>
  </div>
  <pre class="json-view" :style="style">{{ pretty }}</pre>
</template>
