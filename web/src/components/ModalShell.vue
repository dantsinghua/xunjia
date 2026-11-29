<script setup lang="ts">
defineOptions({ inheritAttrs: false })
defineProps<{ open: boolean; kind: 'bond' | 'rfq' | 'strategy' | 'trace' | 'detail' | 'export' }>()
const emit = defineEmits<{ close: [] }>()
</script>

<template>
  <Teleport to="body">
    <div v-if="open" class="ov" @click="emit('close')">
      <div class="mdl pop-in" :class="kind + '-mdl'" v-bind="$attrs" @click.stop><slot /></div>
    </div>
  </Teleport>
</template>

<style scoped>
.bond-mdl { max-width:1360px; height:min(840px,100%); overflow:hidden; }
.rfq-mdl { width: min(1120px, 100%); max-width: 1120px; }
.strategy-mdl { max-width: 560px; }
.trace-mdl { max-width: 1180px; }
.detail-mdl { max-width: 1600px; }
.export-mdl { max-width: 460px; }
</style>
