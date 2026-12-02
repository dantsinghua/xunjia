import { channelContext } from './channelContext'
import { appPath } from './appBase'
/** 询价应用独立登录态；所有业务 HTTP 共用认证与错误语义。 */
let currentUserId = '', checkedToken = ''
export function authUserId(): string { return currentUserId }
export function setAuthUserId(value: string, token: string = authToken()): void { currentUserId = value; checkedToken = value ? token : '' }
export const AUTH_TOKEN_KEY = 'xj_auth_token'
export const AUTH_CHANGE_KEY = 'xj_auth_change'
export const LOGIN_PENDING_KEY = 'xj_auth_pending_login'
export function authChangeId(): string { return typeof localStorage === 'undefined' ? '' : localStorage.getItem(AUTH_CHANGE_KEY) || '' }
export function authToken(): string { return typeof localStorage === 'undefined' ? '' : localStorage.getItem(AUTH_TOKEN_KEY) || '' }
export function setAuthToken(token: string): void { if (token) localStorage.setItem(AUTH_TOKEN_KEY, token); else localStorage.removeItem(AUTH_TOKEN_KEY) }
/** Compare and replace only the session that this operation observed. Both login pages
 * use the same origin lock, including on HTTP sites without the Web Locks API. */
export async function replaceAuthToken(expected: string, next: string, current = () => true, change?: { epoch: string; allowExpired?: boolean }): Promise<boolean> {
  const replace = () => {
    const stored = authToken()
    if (!current() || (change && authChangeId() !== change.epoch)) return false
    if (stored !== expected && !(change?.allowExpired && !stored)) return false
    if (stored !== next) setAuthToken(next)
    if (change) localStorage.setItem(AUTH_CHANGE_KEY, crypto.getRandomValues(new Uint32Array(4)).join('-'))
    return true
  }
  if (typeof navigator !== 'undefined' && navigator.locks) return navigator.locks.request(AUTH_TOKEN_KEY, replace)
  if (typeof window === 'undefined') return replace()
  return new Promise((resolve, reject) => {
    let failed = false
    const fail = () => { failed = true; reject(new Error('无法同步浏览器登录状态，请刷新后重试')) }
    const open = indexedDB.open(AUTH_TOKEN_KEY, 1)
    open.onupgradeneeded = () => open.result.createObjectStore('session')
    open.onerror = open.onblocked = fail
    open.onsuccess = () => {
      const db = open.result
      if (failed) { db.close(); return }
      const tx = db.transaction('session', 'readwrite')
      let changed = false
      tx.objectStore('session').get(0).onsuccess = () => { changed = replace() }
      tx.oncomplete = () => { db.close(); resolve(changed) }
      tx.onabort = () => { db.close(); fail() }
    }
  })
}
/** 限流与超限不是登录失效;服务端未给 hint 时的兜底文案。 */
const STATUS_HINTS: Record<number, string> = { 413: '请求内容过大，请缩小范围后重试', 429: '请求过于频繁，请稍后重试' }
export class HttpError extends Error {
  readonly status: number
  readonly data: Record<string, unknown>
  readonly code?: string
  readonly hint?: string
  readonly submitted?: boolean
  readonly field?: string
  readonly bond_code?: string
  constructor(status: number, body: unknown) {
    const data = body && typeof body === 'object' && !Array.isArray(body) ? body as Record<string, unknown> : {}
    super(typeof data.hint === 'string' ? data.hint : typeof data.detail === 'string' ? data.detail : STATUS_HINTS[status] ?? `HTTP ${status}`)
    this.name = 'HttpError'
    this.status = status
    this.data = data
    this.code = typeof data.code === 'string' ? data.code : undefined
    this.hint = typeof data.hint === 'string' ? data.hint : undefined
    this.submitted = typeof data.submitted === 'boolean' ? data.submitted : undefined
    this.field = typeof data.field === 'string' ? data.field : undefined
    this.bond_code = typeof data.bond_code === 'string' ? data.bond_code : undefined
  }
}
export function isSubmitRejected(value: unknown): value is { submitted: false; hint?: string } {
  return !!value && typeof value === 'object' && 'submitted' in value && value.submitted === false
}
export async function expireAuth(expected: string = authToken()): Promise<void> {
  if (!expected || !await replaceAuthToken(expected, '') || authToken()) return
  setAuthUserId('')
  if (typeof window !== 'undefined') window.dispatchEvent(new Event('xj-auth-expired'))
}
/** 尽力通知服务端注销当前令牌;失败不阻塞本地登出。 */
export async function revokeAuthToken(token: string): Promise<boolean> {
  if (!token) return true
  const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 5000)
  try {
    const response = await fetch(appPath('/api/auth/logout'), { method: 'POST', headers: { Authorization: `Bearer ${token}` }, signal: controller.signal, keepalive: true })
    return response.ok || response.status === 401
  } catch { return false }
  finally { clearTimeout(timer) }
}
export async function authFetch(url: string, init: RequestInit = {}, pendingLoginToken?: string): Promise<Response> {
  const headers = new Headers(init.headers)
  const storedToken = authToken()
  if (pendingLoginToken === undefined && currentUserId && checkedToken !== storedToken) {
    throw new Error('登录身份已变化，请重新读取')
  }
  const token = pendingLoginToken ?? storedToken
  const context = channelContext()
  if (context) headers.set('X-Xunjia-Context', context)
  if (token) headers.set('Authorization', `Bearer ${token}`)
  const r = await fetch(appPath(url), { ...init, headers })
  if (pendingLoginToken === undefined && storedToken !== authToken()) throw new Error('登录身份已变化，请重新读取')
  if (!r.ok) {
    if (r.status === 401 && pendingLoginToken === undefined && typeof window !== 'undefined') await expireAuth(storedToken)
    const data = await r.clone().json().catch(() => ({}))
    throw new HttpError(r.status, data)
  }
  return r
}
export async function requestJson<T>(url: string, init: RequestInit = {}, pendingLoginToken?: string): Promise<T> {
  const before = authToken()
  const data = await (await authFetch(url, init, pendingLoginToken)).json()
  if (pendingLoginToken === undefined && authToken() !== before) throw new Error('登录身份已变化，请重新读取')
  return data
}
