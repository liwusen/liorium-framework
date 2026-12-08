<script setup lang="ts">
defineProps<{
  open: boolean
  title: string
  message: string
  confirmText?: string
  danger?: boolean
}>()
defineEmits<{ confirm: []; cancel: [] }>()
</script>

<template>
  <div v-if="open" class="modal-backdrop" @click.self="$emit('cancel')">
    <div class="modal">
      <h3>{{ title }}</h3>
      <p>{{ message }}</p>
      <slot />
      <div class="row" style="justify-content: flex-end; margin-top: 14px">
        <button type="button" class="btn btn-ghost" @click="$emit('cancel')">取消</button>
        <button
          type="button"
          class="btn"
          :class="danger ? 'btn-danger' : 'btn-primary'"
          @click="$emit('confirm')"
        >
          {{ confirmText ?? '确认' }}
        </button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.modal-backdrop {
  position: fixed;
  inset: 0;
  z-index: 50;
  background: rgba(20, 33, 53, 0.34);
  display: grid;
  place-items: center;
  padding: 20px;
}
.modal {
  width: min(460px, 100%);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  background: var(--panel-strong);
  box-shadow: var(--shadow);
  padding: 16px;
}
.modal h3 { margin: 0 0 6px; font: 650 16px/1.3 var(--font-display); }
.modal p { margin: 0; color: var(--muted); font-size: 12.5px; line-height: 1.55; }
</style>
