/** 轮询与重试节流:后台标签暂停、实时推送在线时降频、失败指数退避加抖动。 */
import { getCurrentScope, onScopeDispose } from 'vue'
import { HttpError } from './http'

export interface BackoffOptions { baseMs?: number; maxMs?: number; jitter?: number; random?: () => number }
/** attempt 从 0 起;抖动按比例上下浮动,避免多标签同时重连。 */
export function backoffDelay(attempt: number, options: BackoffOptions = {}): number {
  const { baseMs = 1000, maxMs = 30000, jitter = 0.2, random = Math.random } = options
  const raw = Math.min(maxMs, baseMs * 2 ** Math.max(0, Math.min(attempt, 30)))
  const spread = raw * jitter * (random() * 2 - 1)
  return Math.max(0, Math.round(Math.min(maxMs, raw + spread)))
}

/** 服务端明确拒绝(认证、权限、协议不符)时重试也不会成功。 */
export class DeterministicError extends Error {}
export function isDeterministicFailure(error: unknown): boolean {
  if (error instanceof DeterministicError) return true
  if (error && typeof error === 'object' && 'ok' in error && error.ok === false && 'retryable' in error && error.retryable === false) return true
  return error instanceof HttpError && [400, 401, 403, 404, 405, 410, 413, 414, 415, 422].includes(error.status)
}

export function pageHidden(): boolean {
  return typeof document !== 'undefined' && document.hidden === true
}

export interface PollCadence { visibleMs: number; hiddenMs?: number | null; liveMs?: number }
/** null 表示暂停。 */
export function pollDelay(cadence: PollCadence, state: { hidden: boolean; live?: boolean; active?: boolean }): number | null {
  if (state.active === false) return null
  if (state.hidden) return cadence.hiddenMs ?? null
  return state.live && cadence.liveMs ? cadence.liveMs : cadence.visibleMs
}

/**
 * 递归 setTimeout 轮询:每轮结束后按当时状态计算下一次间隔;
 * 标签从后台回到前台、或门控重新打开时立即补一次。
 */
export function useVisiblePoll(task: () => unknown, delay: () => number | null) {
  let timer: ReturnType<typeof setTimeout> | null = null
  let running = false, stopped = true, failures = 0
  function clear() { if (timer) { clearTimeout(timer); timer = null } }
  function schedule() {
    clear()
    if (stopped) return
    const wait = delay()
    if (wait == null) return
    // A single disconnect keeps the normal recovery interval. Repeated failures back off.
    const interval = failures > 1 ? backoffDelay(failures - 1, { baseMs: wait, maxMs: Math.max(wait, 30000) }) : wait
    timer = setTimeout(() => { timer = null; void run() }, interval)
  }
  async function run() {
    if (stopped || running || delay() == null) return
    running = true
    try { failures = (await task()) === false ? Math.min(failures + 1, 6) : 0 }
    catch { failures = Math.min(failures + 1, 6) }
    finally { running = false; schedule() }
  }
  function onVisibility() { if (pageHidden()) clear(); else if (delay() != null) void now() }
  /** 立即执行一次,并按新状态重新排期。 */
  function now() { if (stopped) return Promise.resolve(); clear(); return run() }
  function start(immediate = false) {
    if (!stopped) return
    stopped = false
    if (typeof document !== 'undefined') document.addEventListener?.('visibilitychange', onVisibility)
    if (immediate && delay() != null) void run(); else schedule()
  }
  function stop() {
    stopped = true; clear()
    if (typeof document !== 'undefined') document.removeEventListener?.('visibilitychange', onVisibility)
  }
  if (getCurrentScope()) onScopeDispose(stop)
  return { start, stop, now, reschedule: schedule }
}
