<script setup lang="ts">
import type { QaSession } from '../api'

defineProps<{
  sessions: QaSession[]
  activeId?: string
  sessionBusy: boolean
  listBusy: boolean
  historyReady: boolean
  historyError: string
  nextSessionCursor: string | null
}>()
const emit = defineEmits<{ create: []; refresh: []; open: [id: string]; more: [] }>()
</script>

<template>
  <aside class="side glass">
    <div class="side-top">
      <button class="new-chat" type="button" :disabled="sessionBusy || listBusy" @click="emit('create')">
        <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round"><path d="M12 5v14M5 12h14" /></svg>
        新会话
      </button>
      <p class="hint">会话与问答结果保存在服务端，仅本人可读取。</p>
      <button class="history-refresh" type="button" :disabled="listBusy || sessionBusy" @click="emit('refresh')">{{ listBusy ? '正在读取…' : '刷新会话列表' }}</button>
      <p v-if="historyError" class="inquiry-error" role="alert">{{ historyError }}</p>
      <p v-if="sessionBusy" class="hint" role="status">正在读取会话，成功后切换…</p>
    </div>
    <div class="conv-list">
      <button v-for="session in sessions" :key="session.id" class="conv" type="button"
        :class="{ active: activeId === session.id }" :aria-current="activeId === session.id ? 'page' : undefined"
        :disabled="sessionBusy" :title="session.title || '新会话'" @click="emit('open', session.id)">{{ session.title || '新会话' }}</button>
      <p v-if="historyReady && !sessions.length" class="hint">暂无已保存的会话。</p>
      <button v-if="nextSessionCursor" type="button" class="history-refresh" :disabled="listBusy||sessionBusy" @click="emit('more')">加载更早会话</button>
    </div>
  </aside>
</template>

<style scoped>
.side { border-radius: 18px; display: flex; flex-direction: column; overflow: hidden; box-shadow: 0 8px 30px rgba(43,35,32,.06); }
.side-top { padding: 16px 16px 12px; }
.new-chat { cursor: pointer; width: 100%; display: flex; align-items: center; justify-content: center; gap: 8px; border: 1px dashed rgba(176, 28, 36,.4); background: rgba(176, 28, 36,.05); color: #B01C24; padding: 11px; border-radius: 12px; font-family: inherit; font-size: 13.5px; font-weight: 600; letter-spacing: 1px; transition: all .2s; }
.new-chat:hover { background: rgba(176, 28, 36,.1); box-shadow: 0 0 14px rgba(176, 28, 36,.2); }
.hint { margin: 10px 2px 0; font-size: 11.5px; color: #A89C90; line-height: 1.5; }
.conv-list { flex: 1; overflow-y: auto; padding: 0 10px 14px; display: flex; flex-direction: column; gap: 3px; }
.conv { cursor: pointer; text-align: left; border: none; background: transparent; padding: 9px 12px; border-radius: 10px; font-family: inherit; font-size: 12.8px; color: #5C5148; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; transition: all .18s; }
.conv:hover { background: rgba(176, 28, 36,.07); color: #B01C24; }
.conv.active { background:rgba(176,28,36,.1);color:#B01C24;font-weight:600; }
.history-refresh{font:inherit;font-size:12px;padding:6px 10px;border:1px solid #dacfc6;border-radius:7px;background:#fff;color:#5c5148;cursor:pointer}
.history-refresh{margin-top:10px}
.new-chat:disabled,.conv:disabled,.history-refresh:disabled{opacity:.5;cursor:not-allowed}
.inquiry-error{color:#a02e2e;font-size:12px}

@media (max-width: 760px) {
  /* 列表与操作共用滚动区，历史记录再多也不会挤掉下方正文。 */
  .side { display: block; max-height: min(32vh, 15rem); overflow-y: auto; }
  .side-top { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; padding: 10px; }
  .side-top .history-refresh { grid-row: 1; grid-column: 2; margin-top: 0; }
  .side-top p { grid-column: 1 / -1; margin: 0; }
  .conv-list { overflow: visible; padding-bottom: 8px; }
}
</style>
