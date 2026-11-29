<script setup lang="ts">
import type { Counterparty, CpBond } from '../lib/types'
import { statusColors as st } from '../theme'

defineProps<{ cp: Counterparty; bonds: CpBond[]; selected: boolean }>()
const emit = defineEmits<{ select: [] }>()
</script>

<template>
  <div class="cp-card" :class="{ on: selected }" @click="emit('select')">
    <div class="cp-top">
      <span class="qd">企点</span><b>{{ cp.name }}</b>
      <span v-if="cp.username" class="mono cp-user">{{ cp.username }}</span>
      <span v-if="bonds.length > 1" class="thread-warn" title="同一对手多券共用一个线程/thread">同一线程 ⚠</span>
      <span v-if="bonds[0]" class="dot" :style="{ background: st(bonds[0].stage)[1], boxShadow: '0 0 8px ' + st(bonds[0].stage)[1] }" />
    </div>
    <div class="cp-bonds">
      <span v-if="!bonds.length" class="history-only">今日暂无询价中债券，可查看历史对话</span>
      <div v-for="b in bonds" :key="b.sessionId || b.code" class="cp-bond">
        <span class="cb-name mono">{{ b.name }}</span>
        <span class="stage" :style="{ background: st(b.stage)[0], color: st(b.stage)[1] }">{{ b.stage }}</span>
      </div>
    </div>
  </div>
</template>

<style scoped>
.cp-card { cursor: pointer; flex-shrink: 0; border-radius: 13px; padding: 12px 13px; background: rgba(255,255,255,.75); border: 1px solid rgba(176, 28, 36,.12); transition: all .22s; }
.cp-card:hover { transform: translateY(-1px); }
.cp-card.on { background: rgba(176, 28, 36,.06); border-color: rgba(176, 28, 36,.55); box-shadow: 0 0 18px rgba(176, 28, 36,.25); }
.cp-top { display: flex; align-items: center; gap: 8px; }
.cp-top b { font-size: 14px; }
.thread-warn { font-size: 10px; font-weight: 700; color: #8F6412; background: rgba(249,239,217,.9); border: 1px solid rgba(180,140,50,.35); padding: 1px 6px; border-radius: 5px; }
.cp-top .dot { margin-left: auto; width: 9px; height: 9px; border-radius: 50%; }
.cp-bonds { display: flex; flex-direction: column; gap: 8px; margin-top: 8px; }
.cp-bond { display: flex; align-items: center; gap: 8px; flex-shrink: 0; min-height: 28px; font-size: 12.5px; color: #5C5148; }
.cb-name { font-size: 12.5px; line-height: 1.45; white-space: normal; word-break: break-all; }
.history-only { font-size: 12px; color: var(--muted); line-height: 1.6; }
.qd { padding: 2px 7px; border-radius: 6px; font-size: 10.5px; font-weight: 700; background: rgba(46,125,79,.1); color: #1F6B3E; }
.stage { padding: 1px 7px; border-radius: 5px; font-size: 10.5px; font-weight: 600; white-space: nowrap; }
.mono { font-family: var(--font-ui); }
</style>
