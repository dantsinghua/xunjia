<script setup lang="ts">
import type { ChatMsg } from '../lib/types'

defineProps<{
  m: ChatMsg & { isSys: boolean; dim: boolean; alignRight: boolean; isBot: boolean; isHuman: boolean }
  text: string
  focusedBond: string
}>()
const emit = defineEmits<{ trace: []; focus: [code: string] }>()

</script>

<template>
  <div v-if="m.isSys" class="sys-pill" :style="{ opacity: m.dim ? 0.4 : 1 }">{{ text }} · <span class="mono">{{ m.time }}</span></div>
  <div v-else class="msg" :class="{ right: m.alignRight }" :data-message-id="m.id" :data-revision="m.revision" :style="{ opacity: m.dim ? 0.4 : 1 }">
    <div class="bubble" :class="{ bot: m.isBot, human: m.isHuman, peer: !m.alignRight }" title="点击查看数据链路追踪" @click="emit('trace')">{{ text }}</div>
    <div class="msg-meta" :class="{ right: m.alignRight }">
      <span class="tag">{{ m.tag }}</span>
      <span class="mtime mono">{{ m.time }}</span>
      <span v-if="m.analysisState === 'QUEUED' || ['识别中','解析中'].includes(m.bond_state || '')" class="ctx">原文已接收 · 解析中</span>
      <span v-else-if="m.analysisState === 'FAILED_REVIEW' || m.bond_state === '解析失败待人工'" class="ctx failed" data-testid="analysis-failed-review" title="解析重试已用尽，可在「人工处理」中核对后跳过此批">解析失败待人工</span>
      <span v-else-if="m.analysisState === 'ANALYZED'" class="ctx">已分析</span>
      <span v-if="m.kind === 'retract'" class="ctx">撤回消息 · {{ m.targetId }}</span>
      <span v-else-if="m.kind === 'edit'" class="ctx">修订消息 · {{ m.targetId }}</span>
      <template v-if="m.contexts && m.contexts.length">
        <span v-for="c in m.contexts" :key="c.memberId || c.code" class="ctx" :class="{ active: c.code === focusedBond }" @click.stop="emit('focus', c.code)">{{ c.name || c.code }}</span>
      </template>
    </div>
  </div>
</template>

<style scoped>
.sys-pill { align-self: center; padding: 5px 14px; border-radius: 999px; font-size: 11.5px; color: #8A6B1F; background: rgba(249,239,217,.8); border: 1px solid rgba(180,140,50,.3); transition: opacity .25s; text-align: center; }
.msg { display: flex; flex-direction: column; align-items: flex-start; transition: opacity .25s; }
.msg.right { align-items: flex-end; }
.bubble { cursor: pointer; max-width: 78%; padding: 11px 16px; border-radius: 14px; font-size: 14px; line-height: 1.7; transition: all .2s; }
.bubble.peer { background: rgba(255,255,255,.85); color: #2B2320; border: 1px solid rgba(176, 28, 36,.14); box-shadow: 0 4px 14px rgba(43,35,32,.06); }
.bubble.bot { background: linear-gradient(135deg, #C2333B, #8E1620); color: #fff; box-shadow: 0 0 16px rgba(176, 28, 36,.3); }
.bubble.human { background: linear-gradient(135deg, #C08A2E, #8A6B1F); color: #fff; box-shadow: 0 0 16px rgba(180,140,50,.3); }
.bubble:hover { transform: translateY(-1px); box-shadow: 0 0 18px rgba(176, 28, 36,.35); }
.msg-meta { display: flex; align-items: center; gap: 6px; margin-top: 5px; font-size: 11.5px; flex-wrap: wrap; }
.msg-meta.right { justify-content: flex-end; }
.tag { padding: 1px 7px; border-radius: 5px; font-weight: 600; background: rgba(30,95,180,.1); color: #1E5FB4; }
.mtime { color: #A89C90; }
.ctx { cursor: pointer; white-space: nowrap; padding: 1px 8px; border-radius: 5px; font-size: 11px; font-family: var(--font-ui); background: rgba(255,255,255,.7); color: #8A7F76; border: 1px solid rgba(176, 28, 36,.14); transition: all .2s; }
.ctx:hover { border-color: rgba(176, 28, 36,.5); }
.ctx.failed { cursor: default; color: #A02E2E; border-color: rgba(160,46,46,.35); background: rgba(160,46,46,.06); }
.ctx.active { background: rgba(176, 28, 36,.1); color: #B01C24; border-color: rgba(176, 28, 36,.4); }
.mono { font-family: var(--font-ui); }
</style>
