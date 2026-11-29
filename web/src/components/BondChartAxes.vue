<script setup lang="ts">
defineProps<{
  axis: { max: string; min: string; d0?: string; d1?: string; d2?: string }
  endX: number
}>()
</script>

<template>
  <g stroke="rgba(176, 28, 36,.1)" stroke-width="1"><line x1="40" y1="20" x2="550" y2="20" /><line x1="40" y1="60" x2="550" y2="60" /><line x1="40" y1="100" x2="550" y2="100" /><line x1="40" y1="140" x2="550" y2="140" /></g>
  <g font-family="var(--font-ui)" font-size="10" fill="#A89C90"><text x="4" y="24">{{ axis.max }}</text><text x="4" y="144">{{ axis.min }}</text><text x="40" y="164">{{ axis.d0 }}</text><text x="285" y="164">{{ axis.d1 }}</text><text :x="endX" y="164">{{ axis.d2 }}</text></g>
</template>
