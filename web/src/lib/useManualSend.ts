import { computed, reactive, ref, watch, type ComputedRef, type Ref } from 'vue'
import { api } from '../api'
import { newRequestId } from './requestId'
import { commandReasonText, reviewErrorText } from './manualReview'
import type { Counterparty } from './types'

interface PeerDraft { text: string; revision: number; busy: boolean; attempt: { fingerprint: string; id: string } | null }
interface SendOrigin { cp:string; bond:string; account:string; draft:string; revision:number; requestId:string; status?:string }
interface Notifier { warning(text: string): unknown; error(text: string): unknown }

/** 监控页人工发送:草稿与幂等请求归属当前账号的对手,回执未知时不自动重发。 */
export function useManualSend(options: {
  selCp: ComputedRef<Counterparty | undefined>
  activeBond: Ref<string>
  accountScope: () => string
  disposed: () => boolean
  catalogStale: () => boolean
  loadChat: () => Promise<unknown>
  message: Notifier
}) {
  const { selCp, activeBond, accountScope, disposed, loadChat, message } = options
  const sendPhase = ref<'' | 'submitted' | 'unknown' | 'delivered' | 'failed'>('')
  const sendFail = ref('')
  // 草稿和幂等请求归属当前账号的对手；切换卡片只切换编辑对象。
  const drafts = reactive(new Map<string, PeerDraft>())
  const currentDraft = computed(() => drafts.get(selCp.value?.id || ''))
  const chatInput = computed({
    get: () => currentDraft.value?.text || '',
    set(text: string) {
      const cp = selCp.value?.id
      if (!cp) return
      const draft = currentDraft.value
      if (draft) { draft.text = text; draft.revision++ }
      else if (text) drafts.set(cp, { text, revision: 1, busy: false, attempt: null })
    },
  })
  const sendBusy = computed(() => !!currentDraft.value?.busy)
  watch(accountScope, () => drafts.clear(), {flush: 'sync'})
  watch(chatInput, (val) => {
    if (!val) return
    if (sendPhase.value === 'delivered' || sendPhase.value === 'failed') {
      sendPhase.value = ''
      sendFail.value = ''
    }
  })

  const pendingReceipts = reactive(new Map<string, SendOrigin>())
  const latestRequests = reactive(new Map<string, string>())
  watch(accountScope, () => { latestRequests.clear(); pendingReceipts.clear() }, {flush: 'sync'})
  // 结果未知不拦截发送：后端允许独立人工消息接在 UNKNOWN 之后，
  // 已受理的消息清空输入框；请求响应丢失时复用原请求号，不重发旧指令。
  const sendLabel = computed(() => sendBusy.value ? '发送中' : '发 送')
  let receiptBusy = false
  async function pollReceipts() {
    if (receiptBusy || disposed()) return
    receiptBusy = true
    try {
      for (const [cmdId, origin] of pendingReceipts) {
        if (origin.account !== accountScope()) { pendingReceipts.delete(cmdId); continue }
        const draft = drafts.get(origin.cp)
        const ownsAttempt = () => origin.account === accountScope() && latestRequests.get(origin.cp) === origin.requestId
        const current = () => !disposed() && ownsAttempt() && origin.cp === selCp.value?.id
        try {
          const rec = await api.imReceipt(cmdId)
          if (disposed() || origin.account !== accountScope()) return
          if (!rec.ok || (rec.data.cmd_id && rec.data.cmd_id !== cmdId)) {
            if (current()) { sendPhase.value = 'submitted'; sendFail.value = rec.hint || '回执暂不可读，等待确认' }
            continue
          }
          origin.status=rec.data.status
          if (rec.data.status === 'delivered' || rec.data.status === 'sent') {
            pendingReceipts.delete(cmdId)
            const visible = current()
            if (draft?.attempt?.id === origin.requestId) draft.attempt = null
            if (visible) { sendPhase.value = 'delivered'; sendFail.value = ''; await loadChat() }
          } else if (['failed','cancelled','expired'].includes(rec.data.status)) {
            pendingReceipts.delete(cmdId)
            if (current()) { sendPhase.value = 'failed'; sendFail.value = commandReasonText(rec.data.reason) || '发送被拒绝、取消或过期' }
            if (draft?.attempt?.id === origin.requestId) draft.attempt = null
          } else if(rec.data.status==='unknown') {
            if(current()){sendPhase.value='unknown';sendFail.value=''}
          } else if (current()) { sendPhase.value = 'submitted'; sendFail.value = '' }
        } catch (e) {
          if (current()) { sendPhase.value = 'submitted'; sendFail.value = e instanceof Error ? e.message : '回执读取失败，等待确认' }
        }
      }
    } finally { receiptBusy = false }
  }
  async function sendChat() {
    const draft = currentDraft.value, cp = selCp.value?.id
    const t = draft?.text.trim()
    if (!draft || !cp || !t || draft.busy || options.catalogStale()) return
    const origin = { cp, bond:activeBond.value, account:accountScope(), draft:draft.text, revision:draft.revision, requestId:'' }
    const stillCurrent = () => !disposed() && origin.account === accountScope() && draft === currentDraft.value
    const fingerprint = JSON.stringify([origin.cp, origin.bond, origin.account, t])
    draft.busy = true
    sendFail.value = ''
    try {
      if (draft.attempt?.fingerprint !== fingerprint) draft.attempt = { fingerprint, id:newRequestId() }
      const requestId = draft.attempt.id
      origin.requestId=requestId
      const r = await api.monitorSend(origin.cp, origin.bond, t, requestId)
      if (!disposed() && origin.account === accountScope() && drafts.get(cp) === draft && r.ok && r.data?.cmd_id) {
        pendingReceipts.set(r.data.cmd_id, origin)
        latestRequests.set(cp, requestId)
        // A server-accepted click is one message. Only an unacknowledged HTTP
        // retry reuses its ID; entering another message is a new explicit click.
        if (draft.revision === origin.revision && draft.text === origin.draft) { draft.text = ''; draft.revision++ }
        if (draft.attempt?.id === requestId) draft.attempt = null
      }
      if (!stillCurrent()) return
      const blocked = !!r.blocked || !!r.data?.blocked
      const localHit = /成交|按这个价做|我们要了|\bdone\b/i.test(t)
      if (blocked || (localHit && r.ok && !r.data?.cmd_id)) {
        message.warning('触发成交词 · 红线闸拦截,消息未发送(本系统仅询价，不支持成交)')
        sendPhase.value = ''
        return
      }
      if (!r.ok) {
        message.error(r.hint || '未发送')
        return
      }
      if (r.data?.cmd_id) {
        sendPhase.value = 'submitted'
        await pollReceipts()
        return
      }
      message.error('没有发出去')
      sendPhase.value = 'failed'
      sendFail.value = '没有发出去'
    } catch (e) {
      if (!stillCurrent()) return
      sendPhase.value = 'failed'
      sendFail.value = reviewErrorText(e, '失败')
    } finally {
      draft.busy = false
    }
  }
  return { sendPhase, sendFail, drafts, currentDraft, chatInput, sendBusy, pendingReceipts, sendLabel, pollReceipts, sendChat }
}
