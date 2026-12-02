<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import { App } from 'ant-design-vue'
import { api, type AnalysisDeadLetter, type NegotiationThread, type QuarantinedInbound, type QuarantineState } from '../api'
import { accountScopeKey } from '../lib/scope'
import { shanghaiStamp } from '../lib/format'
import { confirmAction } from '../lib/uiGuards'
import {
  QUARANTINE_LABELS, SKIP_REASON_MAX, deadLetterRange, deadLetterThreads, quarantineActionable, quarantineConfirm,
  reviewErrorText, skipAnalysisConfirm, skipReasonError,
} from '../lib/manualReview'

const props = defineProps<{ open: boolean }>()
const emit = defineEmits<{ close: []; resolved: [] }>()
const { message, modal } = App.useApp()
type DeadThread = NegotiationThread & { analysis_dead_letter: AnalysisDeadLetter }
const dead = ref<DeadThread[]>([]), held = ref<QuarantinedInbound[]>([])
const nextHeld = ref<string | null>(null)
const heldState = ref<QuarantineState | ''>('QUARANTINED')
const selected = ref<DeadThread | null>(null), reason = ref('')
const loading = ref(false), busy = ref(false), loadError = ref(''), actionError = ref('')
let generation = 0, dialogEpoch = 0, controller: AbortController | undefined

async function reload(more = false) {
  if (busy.value) return
  const current = ++generation, scope = accountScopeKey()
  controller?.abort(); const run = new AbortController(); controller = run
  loading.value = true; loadError.value = ''
  try {
    const [state, quarantine] = await Promise.all([api.negotiationState(run.signal), api.quarantine(heldState.value || undefined, 100, run.signal, more ? nextHeld.value || undefined : undefined)])
    if (current !== generation || scope !== accountScopeKey() || run.signal.aborted) return
    if (!state.ok || !quarantine.ok) throw Error(state.hint || quarantine.hint || '读取失败')
    dead.value = deadLetterThreads(state.data?.threads)
    const page = Array.isArray(quarantine.data) ? quarantine.data : []
    held.value = more ? [...held.value,...page] : page
    nextHeld.value = quarantine.next || null
    const still = dead.value.find(t => t.thread_id === selected.value?.thread_id && t.analysis_dead_letter.analysis_id === selected.value?.analysis_dead_letter.analysis_id)
    if (!still) { selected.value = null; reason.value = '' } else selected.value = still
  } catch (e) {
    if (current === generation && !run.signal.aborted) loadError.value = reviewErrorText(e, '读取失败')
  } finally { if (current === generation) loading.value = false }
}
function choose(thread: DeadThread) { if (!busy.value) { selected.value = thread; reason.value = ''; actionError.value = '' } }
async function skip() {
  const thread = selected.value
  if (!thread || busy.value) return
  const invalid = skipReasonError(reason.value)
  if (invalid) { actionError.value = invalid; return }
  const scope = accountScopeKey(), epoch = dialogEpoch, letter = thread.analysis_dead_letter
  if (!await confirmAction(modal, skipAnalysisConfirm(thread.peer_uid, letter))) return
  if (epoch !== dialogEpoch || !props.open || busy.value || scope !== accountScopeKey() || selected.value?.analysis_dead_letter.analysis_id !== letter.analysis_id) return
  busy.value = true; actionError.value = ''
  try {
    const r = await api.skipFailedAnalysis(thread.thread_id, { analysis_id: letter.analysis_id, through_revision: letter.through_revision, reason: reason.value.trim() })
    if (epoch !== dialogEpoch || scope !== accountScopeKey()) return
    if (!r.ok) throw Error(r.hint || '跳过未确认')
    message.success('已跳过此批解析；未生成报价事实，后续消息继续解析')
    selected.value = null; reason.value = ''
    emit('resolved')
  } catch (e) { if (epoch === dialogEpoch && scope === accountScopeKey()) actionError.value = reviewErrorText(e, '跳过未确认，请刷新后核对') }
  finally { if (epoch === dialogEpoch) { busy.value = false; if (props.open) void reload() } }
}
async function resolve(item: QuarantinedInbound, action: 'replay' | 'discard') {
  if (busy.value || !quarantineActionable(item)) return
  const scope = accountScopeKey(), epoch = dialogEpoch
  if (!await confirmAction(modal, quarantineConfirm(action, item))) return
  if (epoch !== dialogEpoch || !props.open || busy.value || scope !== accountScopeKey() || !held.value.some(row => row.quarantine_id === item.quarantine_id && quarantineActionable(row))) return
  busy.value = true; actionError.value = ''
  try {
    const r = await api.resolveQuarantine(item.quarantine_id, action)
    if (epoch !== dialogEpoch || scope !== accountScopeKey()) return
    if (!r.ok) throw Error(r.hint || '处理未确认')
    message.success(action === 'replay' ? '已重放该条入站' : '已丢弃该条入站，记录保留')
    emit('resolved')
  } catch (e) { if (epoch === dialogEpoch && scope === accountScopeKey()) actionError.value = reviewErrorText(e, '处理未确认，请刷新后核对') }
  finally { if (epoch === dialogEpoch) { busy.value = false; if (props.open) void reload() } }
}
watch(heldState, () => { if (props.open) void reload() })
watch([() => props.open, () => accountScopeKey()], () => {
  dialogEpoch++; generation++; controller?.abort()
  dead.value = []; held.value = []; nextHeld.value = null; selected.value = null; reason.value = ''
  loading.value = false; busy.value = false; loadError.value = ''; actionError.value = ''
  if (props.open) void reload()
}, { immediate: true, flush: 'sync' })
onBeforeUnmount(() => { dialogEpoch++; generation++; controller?.abort() })
</script>

<template>
  <a-modal :open="open" title="人工处理：解析失败与隔离入站" :footer="null" width="820px" @cancel="emit('close')">
    <p>这里处理自动流程无法继续的情况。跳过或丢弃只影响解析与入库，不会向对手发送消息，原文与审计记录保留。</p>
    <button class="btn-ghost" type="button" :disabled="busy || loading" @click="reload()">刷新</button>
    <p v-if="loading" role="status">正在读取…</p>
    <p v-else-if="loadError" role="alert" class="error">读取失败：{{ loadError }}</p>
    <p v-if="actionError" role="alert" class="error">{{ actionError }}</p>

    <section aria-label="解析失败待人工" data-testid="analysis-dead-letters">
      <h4>解析失败待人工（{{ dead.length }}）</h4>
      <p v-if="!loading && !dead.length" class="muted">当前没有解析失败的线程。</p>
      <div class="list">
        <button v-for="t in dead" :key="t.thread_id" type="button" :disabled="busy" :class="{ chosen: selected?.thread_id === t.thread_id }" @click="choose(t)">
          <b>{{ t.peer_uid }}</b> · {{ deadLetterRange(t.analysis_dead_letter) }} · 已重试 {{ t.analysis_dead_letter.attempts }} 次
          <small>失败原因：{{ t.analysis_dead_letter.failure || '未提供' }}</small>
          <small>批次 {{ t.analysis_dead_letter.analysis_id }}</small>
        </button>
      </div>
      <form v-if="selected" @submit.prevent="skip">
        <p>跳过后这批原文按已读处理，不生成报价或价量事实；请先在聊天中核对原文，必要时人工回复。</p>
        <label>跳过原因<textarea v-model="reason" required :maxlength="SKIP_REASON_MAX" placeholder="例如：已人工核对，内容与询价无关" data-testid="analysis-skip-reason" /></label>
        <button class="btn-primary" type="submit" data-testid="analysis-skip" :disabled="busy || !!skipReasonError(reason)">跳过此批解析</button>
      </form>
    </section>

    <section aria-label="隔离与暂存入站" data-testid="inbound-quarantine">
      <h4>隔离与暂存入站</h4>
      <label class="inline">状态
        <select v-model="heldState" :disabled="busy || loading">
          <option value="QUARANTINED">已隔离</option><option value="WAITING_TARGET">暂存待原消息</option>
          <option value="REPLAYED">已重放</option><option value="DISCARDED">已丢弃</option><option value="">全部</option>
        </select>
      </label>
      <p v-if="!loading && !held.length" class="muted">没有符合条件的入站记录。</p>
      <div v-for="item in held" :key="item.quarantine_id" class="held">
        <div><b>{{ item.peer_uid || '对手未识别' }}</b> · {{ QUARANTINE_LABELS[item.state] || item.state }} · 尝试 {{ item.attempts }} 次</div>
        <small>原因：{{ item.reason || '未提供' }} · 首次 {{ shanghaiStamp(item.created_at) }} · 更新 {{ shanghaiStamp(item.updated_at) }}</small>
        <p v-if="item.text_preview">{{ item.text_preview }}{{ item.preview_truncated ? '…' : '' }}</p>
        <small>原账号 {{ item.account_uid || '未提供' }} · 原工作台 {{ item.workbench_id || '未提供' }} · {{ item.quarantine_id }}</small>
        <div v-if="quarantineActionable(item)" class="actions">
          <button class="btn-ghost" type="button" :disabled="busy" @click="resolve(item, 'replay')">重放</button>
          <button class="btn-ghost danger" type="button" :disabled="busy" @click="resolve(item, 'discard')">丢弃</button>
        </div>
      </div>
      <button v-if="nextHeld" type="button" :disabled="busy || loading" @click="reload(true)">加载更多</button>
    </section>
  </a-modal>
</template>

<style scoped>
section{border-top:1px solid #eee;margin-top:14px;padding-top:10px}h4{margin:0 0 8px}
.list{max-height:220px;overflow:auto}.list button{display:block;width:100%;text-align:left;padding:10px;margin-bottom:8px;border:1px solid #ddd;background:#faf8f5;border-radius:6px;cursor:pointer}
.list .chosen{border-color:#b01c24}small{display:block;color:#777;overflow-wrap:anywhere}
label{display:block;margin:10px 0}label.inline{display:flex;gap:8px;align-items:center}
textarea{display:block;width:100%;min-height:64px;margin-top:6px;padding:8px;border:1px solid #ddd;border-radius:5px}
.held{padding:10px;margin-bottom:8px;border:1px solid #eee;border-radius:6px;background:#fcfbf9}.actions{display:flex;gap:8px;margin-top:6px}
.error{color:#a02e2e}.muted{color:#8a7f76}.danger{color:#a02e2e}
</style>
