<script setup lang="ts">
withDefaults(defineProps<{ size?: number; round?: boolean }>(), { size: 14 })
</script>

<template>
  <button class="x" :data-round="round || undefined">
    <svg :width="size" :height="size" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"><path d="M6 6l12 12M18 6 6 18" /></svg>
  </button>
</template>

<style scoped>
[data-round] { cursor: pointer; width: var(--modal-close-size, 32px); height: var(--modal-close-size, 32px); border-radius: 50%; border: 1px solid rgba(176, 28, 36,.25); background: rgba(255,255,255,.7); color: #B01C24; display: grid; place-items: center; }
</style>
