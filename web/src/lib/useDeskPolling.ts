import { computed, onScopeDispose, ref, watch } from 'vue'
import { api } from '../api'
import { backoffDelay, isDeterministicFailure, pageHidden, pollDelay, useVisiblePoll } from './polling'

const LIVE = '实时连接'
const DROPPED = '连接中断，正在补拉'
/** 增量通知在线时看板与原文只做兜底补拉;后台标签全部暂停,回到前台立即补一次。 */
export const DESK_CADENCE = { visibleMs: 3000, liveMs: 20000 }
export const CHAT_CADENCE = { visibleMs: 1000, liveMs: 5000 }

export function useDeskPolling(options: {
  reloadDesk: () => Promise<unknown>
  loadChat: () => Promise<unknown>
  accountScope: () => string
  disposed: () => boolean
  /** 已读水位由页面持有,账号切换时页面清零。 */
  revision: { get: () => number; set: (value: number) => void }
}) {
  const { reloadDesk, loadChat, accountScope, disposed, revision: watermark } = options
  const updatesState = ref('连接中')
  const live = computed(() => updatesState.value === LIVE)
  const state = () => ({ hidden: pageHidden(), live: live.value })
  const desk = useVisiblePoll(reloadDesk, () => pollDelay(DESK_CADENCE, state()))
  const chat = useVisiblePoll(loadChat, () => pollDelay(CHAT_CADENCE, state()))
  watch(live, () => { desk.reschedule(); chat.reschedule() })

  let attempts = 0
  let updatesController: AbortController | null = null
  let updatesTimer: ReturnType<typeof setTimeout> | null = null
  function stopUpdates() {
    updatesController?.abort(); updatesController = null
    if (updatesTimer) clearTimeout(updatesTimer)
    updatesTimer = null
  }
  async function connectUpdates() {
    stopUpdates()
    if (disposed() || pageHidden()) return
    const controller = new AbortController(); updatesController = controller
    const account = accountScope()
    let retry = true
    try {
      await api.negotiationUpdates(watermark.get(), controller.signal, revision => {
        if (account !== accountScope() || disposed() || pageHidden()) return
        watermark.set(revision); void reloadDesk()
      }, () => { if (!controller.signal.aborted && !pageHidden()) { attempts = 0; updatesState.value = LIVE; void reloadDesk() } })
    } catch (error) {
      if (!controller.signal.aborted) { updatesState.value = DROPPED; retry = !isDeterministicFailure(error) }
    } finally {
      if (!disposed() && !controller.signal.aborted && account === accountScope()) {
        updatesState.value = DROPPED
        // 认证失效、权限不足或服务端不提供事件流时不再重连,定时补拉照常。
        if (retry) updatesTimer = setTimeout(() => void connectUpdates(), backoffDelay(attempts++, { baseMs: 1500, maxMs: 30000 }))
      }
    }
  }
  /** 账号切换:旧水位与重试计数作废。 */
  function resetUpdates() { watermark.set(0); attempts = 0; stopUpdates() }
  function visibilityChanged() {
    if (pageHidden()) { stopUpdates(); updatesState.value = DROPPED }
    else void connectUpdates()
  }
  function startPolling() {
    desk.start(); chat.start()
    if (typeof document !== 'undefined') document.addEventListener?.('visibilitychange', visibilityChanged)
  }
  function stopPolling() {
    desk.stop(); chat.stop(); stopUpdates()
    if (typeof document !== 'undefined') document.removeEventListener?.('visibilitychange', visibilityChanged)
  }
  onScopeDispose(stopPolling)
  return { updatesState, live, connectUpdates, stopUpdates, resetUpdates, startPolling, stopPolling }
}
