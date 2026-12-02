/** 2026-11-30 前端评审整改:二次确认、轮询节流、退避、IME、格式化、隔离键、调试门控与认证边角。 */
import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { createRenderer, effectScope, nextTick, reactive } from 'vue'
import { api } from '../../src/api'
import { AUTH_TOKEN_KEY, authFetch, setAuthUserId } from '../../src/lib/http'
import { createSsoProof } from '../../src/lib/sso'
import { formatBp, formatNumber, formatSignedBp, formatVolume, formatYield, shanghaiDate, shanghaiDateTime, shanghaiTimeOfDay } from '../../src/lib/format'
import { backoffDelay, DeterministicError, isDeterministicFailure, pollDelay, useVisiblePoll } from '../../src/lib/polling'
import {
  applyFloorConfirm, confirmAction, isDebugLocation, isImeComposing, isNearBottom, sameJsonList, shouldFollowChat,
  stableRowKeys, stopRfqConfirm,
} from '../../src/lib/uiGuards'
import { accountScopeKey, saveBlob } from '../../src/lib/scope'
import { sanitizeChart } from '../../src/lib/chartSpec'
import { QuoteCore } from '../../src/lib/quoteCore'
import { HttpError } from '../../src/lib/http'
import { imBinding, imLinks, clearImState } from '../../src/lib/imLink'
import { useQuoteSelection } from '../../src/lib/useQuoteSelection'
import { useFloorEditor } from '../../src/lib/useFloorEditor'
import { DESK_CADENCE, CHAT_CADENCE } from '../../src/lib/useDeskPolling'
import Quote from '../../src/pages/Quote.vue'
import Monitor from '../../src/pages/Monitor.vue'
import Link from '../../src/pages/Link.vue'
import App from '../../src/App.vue'
import Chart from '../../src/components/Chart.vue'
import ImLinkBar from '../../src/components/ImLinkBar.vue'
import QTradeSettings from '../../src/components/QTradeSettings.vue'
import InnodealingSettings from '../../src/components/InnodealingSettings.vue'
import MqSettings from '../../src/components/MqSettings.vue'
import { buildBonds } from './fixtures'

const response = (data: unknown, init?: ResponseInit) => new Response(JSON.stringify(data), init)
const tick = () => new Promise(resolve => setTimeout(resolve, 0))
const scopes: { stop(): void }[] = []
const globalsBefore = new Map(['fetch', 'localStorage', 'sessionStorage', 'document', 'window', 'location', 'history', 'URL'].map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]))
afterEach(() => {
  for (const scope of scopes.splice(0)) scope.stop()
  for (const [name, descriptor] of globalsBefore) {
    if (descriptor) Object.defineProperty(globalThis, name, descriptor)
    else Reflect.deleteProperty(globalThis, name)
  }
  delete (globalThis as any).__xjConfirm
  clearImState(); setAuthUserId('')
})
function setup(component: any, props: any = {}) {
  const scope = effectScope()
  scopes.push(scope)
  const vm: any = scope.run(() => component.setup(props, { expose() {}, emit() {} }))
  return vm
}
function define(name: string, value: unknown) { Object.defineProperty(globalThis, name, { value, configurable: true, writable: true }) }
function storage(entries: Record<string, string> = {}) {
  const values = new Map(Object.entries(entries))
  return { getItem: (k: string) => values.get(k) ?? null, setItem: (k: string, v: string) => { values.set(k, v) }, removeItem: (k: string) => { values.delete(k) }, clear: () => values.clear() }
}
/** 记录确认框;decide 决定点确定还是取消。 */
function confirmations(decide: boolean) {
  const seen: any[] = []
  ;(globalThis as any).__xjConfirm = (options: any) => { seen.push(options); decide ? options.onOk() : options.onCancel() }
  return seen
}
function recordFetch(handler: (url: string, init?: RequestInit) => Response | Promise<Response> = () => response({ ok: true, data: {} })) {
  const calls: { url: string; init?: RequestInit }[] = []
  globalThis.fetch = (async (url: RequestInfo | URL, init?: RequestInit) => { calls.push({ url: String(url), init }); return handler(String(url), init) }) as typeof fetch
  return calls
}

/* ---------------- 格式化与时区 ---------------- */
test('收益率 4 位、BP 1 位，数值字符串同样补齐，非数值原样', () => {
  assert.equal(formatYield(2.1), '2.1000'); assert.equal(formatYield('2.05'), '2.0500'); assert.equal(formatYield('待估值'), '待估值')
  assert.equal(formatYield(null), '—'); assert.equal(formatYield(Number.NaN), 'NaN')
  assert.equal(formatBp(2), '2.0'); assert.equal(formatBp(-0.25), '-0.3'); assert.equal(formatSignedBp(-3), '−3.0'); assert.equal(formatSignedBp(2), '+2.0')
  assert.equal(formatNumber(0.1 + 0.2), '0.3'); assert.equal(formatNumber(5000), '5000'); assert.equal(formatNumber(null), '—')
  assert.equal(formatVolume(12000), '12,000 万'); assert.equal(formatVolume('abc'), 'abc')
})
test('时间一律按北京时间显示，与运行环境时区无关', () => {
  const instant = new Date(Date.UTC(2026, 10, 30, 16, 30, 5))
  assert.equal(shanghaiDate(instant), '2026-12-01')
  assert.equal(shanghaiDateTime(instant), '2026-12-01 00:30:05')
  assert.equal(shanghaiTimeOfDay(instant.getTime() / 1000), '00:30:05')
  assert.equal(shanghaiTimeOfDay(null), '—')
})
test('REST 行情收益率字符串与推送行统一 4 位，浮点尾差不外露', async () => {
  recordFetch(() => response({source:'public', ok: true, data: [{ ...buildBonds()[0], code: 'A.IB', ob: '2.1', oo: 2.25, dur: 0.1 + 0.2 }], total: 1, hasMore: false }))
  const page = await api.bonds(0, 50)
  assert.equal(page.data[0].ob, '2.1000'); assert.equal(page.data[0].oo, '2.2500'); assert.equal(page.data[0].dur, '0.3')
})
test('底价参考:绝对收益 4 位、BP 带符号 1 位', () => {
  const scope = effectScope(); scopes.push(scope)
  const floors = scope.run(() => useFloorEditor())!
  assert.deepEqual(floors.replaceFloors([{ code: 'A', kind: 'yield', value: '2.4012' }, { code: 'B', kind: 'bp', value: 5 }, { code: 'C', kind: 'bp', value: -3 }, { code: 'D', kind: 'bp', value: 'x' }]), ['D'])
  assert.deepEqual(floors.floorLabels.value, { A: '绝对收益 2.4012', B: '估值+5.0BP', C: '估值-3.0BP' })
})

/* ---------------- 退避、确定性错误与可见性门控 ---------------- */
test('指数退避带抖动并有上限', () => {
  const mid = () => 0.5
  assert.deepEqual([0, 1, 2, 3, 10].map(n => backoffDelay(n, { baseMs: 1000, maxMs: 15000, random: mid })), [1000, 2000, 4000, 8000, 15000])
  assert.equal(backoffDelay(0, { baseMs: 1000, jitter: 0.2, random: () => 0 }), 800)
  assert.equal(backoffDelay(0, { baseMs: 1000, jitter: 0.2, random: () => 1 }), 1200)
  assert.ok(backoffDelay(30, { baseMs: 1000, maxMs: 30000, random: () => 1 }) <= 30000)
})
test('认证、权限与非事件流是确定性错误，5xx/429/网络错误可重试', () => {
  for (const status of [400, 401, 403, 404]) assert.equal(isDeterministicFailure(new HttpError(status, {})), true)
  for (const status of [408, 429, 500, 503]) assert.equal(isDeterministicFailure(new HttpError(status, {})), false)
  assert.equal(isDeterministicFailure(new DeterministicError('x')), true)
  assert.equal(isDeterministicFailure(new TypeError('network')), false)
})
test('轮询间隔:后台暂停、实时在线降频、面板未激活暂停', () => {
  assert.equal(pollDelay(DESK_CADENCE, { hidden: false }), 3000)
  assert.equal(pollDelay(DESK_CADENCE, { hidden: false, live: true }), 20000)
  assert.ok(DESK_CADENCE.liveMs >= 15000 && DESK_CADENCE.liveMs <= 30000)
  assert.equal(pollDelay(CHAT_CADENCE, { hidden: false, live: true }), 5000)
  assert.equal(pollDelay(DESK_CADENCE, { hidden: true }), null)
  assert.equal(pollDelay({ visibleMs: 3000 }, { hidden: false, active: false }), null)
})
test('可见性门控轮询:后台不再执行，回到前台立即补一次', async () => {
  const listeners = new Map<string, () => void>()
  const doc = { hidden: false, addEventListener: (n: string, f: () => void) => listeners.set(n, f), removeEventListener: (n: string) => listeners.delete(n) }
  define('document', doc)
  let runs = 0
  const scope = effectScope(); scopes.push(scope)
  const poll = scope.run(() => useVisiblePoll(() => { runs++ }, () => pollDelay({ visibleMs: 5 }, { hidden: doc.hidden })))!
  poll.start(true); await tick()
  assert.equal(runs, 1)
  doc.hidden = true; listeners.get('visibilitychange')!()
  await new Promise(r => setTimeout(r, 30))
  assert.equal(runs, 1, 'hidden tab must not poll')
  doc.hidden = false; listeners.get('visibilitychange')!(); await tick()
  assert.equal(runs, 2, 'becoming visible refreshes immediately')
  scope.stop(); assert.equal(listeners.size, 0)
})

/* ---------------- IME / 确认 / 聊天滚动 / 调试开关 ---------------- */
test('输入法选词回车不视为发送', () => {
  assert.equal(isImeComposing({ isComposing: true, keyCode: 13 }), true)
  assert.equal(isImeComposing({ isComposing: false, keyCode: 229 }), true)
  assert.equal(isImeComposing({ isComposing: false, keyCode: 13 }), false)
})
test('确认框取消或无弹窗能力时不执行，确定才执行', async () => {
  assert.equal(await confirmAction(undefined, stopRfqConfirm(false, 1)), false)
  const modal = (ok: boolean) => ({ confirm: (o: any) => ok ? o.onOk() : o.onCancel() })
  assert.equal(await confirmAction(modal(true), stopRfqConfirm(false, 1)), true)
  assert.equal(await confirmAction(modal(false), stopRfqConfirm(false, 1)), false)
  assert.match(stopRfqConfirm(true, 1234).content, /以服务端命中为准共 1234 只债券/)
  assert.match(stopRfqConfirm(false, 3).content, /已勾选的 3 只债券/)
  assert.match(applyFloorConfirm(88, '估值+2.0BP').content, /以服务端命中为准共 88 只债券保存底价 估值\+2\.0BP/)
})
test('聊天只在贴底且最后一条变化时跟随，翻看旧页不打扰', () => {
  const base = { cpChanged: false, browsingOlder: false, nearBottom: true, previousLastId: 'a', nextLastId: 'a' }
  assert.equal(shouldFollowChat(base), false, 'unchanged poll does not scroll')
  assert.equal(shouldFollowChat({ ...base, nextLastId: 'b' }), true)
  assert.equal(shouldFollowChat({ ...base, nextLastId: 'b', nearBottom: false }), false, 'reader scrolled up')
  assert.equal(shouldFollowChat({ ...base, nextLastId: 'b', browsingOlder: true }), false)
  assert.equal(shouldFollowChat({ ...base, cpChanged: true, nearBottom: false }), true)
  assert.equal(isNearBottom({ scrollTop: 552, clientHeight: 400, scrollHeight: 1000 }), true)
  assert.equal(isNearBottom({ scrollTop: 100, clientHeight: 400, scrollHeight: 1000 }), false)
  assert.equal(sameJsonList([{ id: 1 }], [{ id: 1 }]), true); assert.equal(sameJsonList([{ id: 1 }], [{ id: 2 }]), false); assert.equal(sameJsonList(undefined, []), false)
  assert.deepEqual(stableRowKeys(['a', 'b', 'a']), ['a', 'b', 'a#2'])
})
test('调试埋点只在 ?debug 开启，哈希路由参数同样识别', () => {
  assert.equal(isDebugLocation('', '#/quote'), false)
  assert.equal(isDebugLocation('?debug=1', ''), true)
  assert.equal(isDebugLocation('', '#/quote?debug=1'), true)
  assert.equal(isDebugLocation('', '#/quote?debug=0'), false)
})

/* ---------------- 隔离键与下载 ---------------- */
test('统一隔离键包含登录用户与完整绑定字段', () => {
  const binding = { context_id: 'ctx', workbench_id: 'wb', account_uid: 'uid', version: 2 }
  const key = accountScopeKey(binding, 'user-a')
  assert.notEqual(key, accountScopeKey(binding, 'user-b'))
  for (const field of ['context_id', 'workbench_id', 'account_uid', 'version'] as const)
    assert.notEqual(key, accountScopeKey({ ...binding, [field]: field === 'version' ? 3 : 'other' }, 'user-a'))
  assert.equal(accountScopeKey(null, 'u'), accountScopeKey({ account_uid: undefined as any, workbench_id: undefined as any }, 'u'))
})
test('Blob 下载延迟释放 URL', async () => {
  const revoked: string[] = [], clicked: string[] = []
  define('URL', Object.assign(Object.create(URL), { createObjectURL: () => 'blob:x', revokeObjectURL: (u: string) => revoked.push(u) }))
  const link: any = { click() { clicked.push(link.download) }, remove() {} }
  define('document', { createElement: () => link, body: { appendChild() {} } })
  saveBlob(new Blob(['a']), 'a.xlsx', 5)
  assert.deepEqual(clicked, ['a.xlsx']); assert.deepEqual(revoked, [], 'revocation must wait for the browser download')
  await new Promise(r => setTimeout(r, 10)); assert.deepEqual(revoked, ['blob:x'])
})

/* ---------------- 图表防御 ---------------- */
test('图表规格过滤非有限值、按类目对齐，空数据给空态', () => {
  assert.equal(sanitizeChart({ type: 'bar', categories: [], series: [{ name: 'a', data: [] }] }), null)
  assert.equal(sanitizeChart({ type: 'line', categories: ['a'], series: [{ name: 'x', data: [Number.NaN] }] }), null)
  assert.equal(sanitizeChart({ type: 'scatter', points: [{ x: Infinity, y: 1 }] }), null)
  const safe = sanitizeChart({ type: 'bar', categories: ['a', 'b', 'c'], series: [{ name: 's', data: [1, Number.NaN] }] })!
  assert.deepEqual(safe.series[0].data, [1, null, null])
  const vm = setup(Chart, reactive({ spec: { type: 'line', categories: ['a', 'b'], series: [{ name: 's', data: [2] }] } }))
  const coords = vm.line.value.lines[0].dots.flatMap((d: any) => [d.x, d.y])
  assert.ok(coords.length === 2 && coords.every(Number.isFinite), 'short series must not produce NaN coordinates')
  assert.equal(setup(Chart, reactive({ spec: { type: 'bar', categories: [], series: [] } })).safe.value, null)
})

/* ---------------- 认证与令牌 ---------------- */
test('业务请求只发 Authorization，不再重复 X-Auth-Token', async () => {
  define('localStorage', storage({ xj_auth_token: 'tok' }))
  const calls = recordFetch(() => response({ ok: true }))
  await authFetch('/api/auth/me')
  const headers = new Headers(calls[0].init?.headers)
  assert.equal(headers.get('Authorization'), 'Bearer tok'); assert.equal(headers.get('X-Auth-Token'), null)
})
function sessionPage(token: string) {
  const local = storage({ [AUTH_TOKEN_KEY]: token })
  const page = new URL('http://localhost/#/quote')
  const events = Object.assign(new EventTarget(), { setInterval: () => 0 })
  define('window', events)
  define('document', Object.assign(new EventTarget(), { hidden: false }))
  define('localStorage', local)
  define('sessionStorage', storage())
  define('location', page)
  define('history', { replaceState(_state: unknown, _title: string, path: string) { page.href = new URL(path, page).href } })
  // Mount the real auth lifecycle and browser listeners without rendering unrelated screens.
  let vm: any
  const app = createRenderer<object, object>({
    insert() {}, remove() {}, patchProp() {}, setText() {}, setElementText() {},
    createElement: () => ({}), createText: () => ({}), createComment: () => ({}),
    parentNode: () => null, nextSibling: () => null,
  }).createApp({ setup(props, ctx) { vm = (App as any).setup(props, ctx); return () => null } })
  app.mount({})
  scopes.push({ stop: () => app.unmount() })
  return { local, page, events, vm }
}
const bearer = (init?: RequestInit) => new Headers(init?.headers).get('Authorization')
const me = (user_id: string) => response({ ok: true, data: { user_id, display_name: user_id, account_uid: null, binding: null } })

test('登出只注销当前显示身份；迟到的 401 不清除另一标签的新登录，网络失败仍可退出', async t => {
  const oldLogout = Promise.withResolvers<Response>()
  const calls = recordFetch((url, init) => {
    if (url === '/api/auth/me' && bearer(init) === 'Bearer old') return me('A')
    if (url === '/api/auth/me' && bearer(init) === 'Bearer new') return me('B')
    if (url === '/api/auth/logout' && bearer(init) === 'Bearer old') return oldLogout.promise
    throw new TypeError('offline')
  })
  const { local, vm } = sessionPage('old')
  await t.waitFor(() => assert.equal(vm.identity.value?.user_id, 'A'))
  // The other tab stored B, but this tab still displays A when the user clicks logout.
  local.setItem(AUTH_TOKEN_KEY, 'new')
  const leavingA = vm.logout()
  await t.waitFor(() => assert.equal(vm.identity.value?.user_id, 'B'))
  assert.equal(local.getItem(AUTH_TOKEN_KEY), 'new')
  oldLogout.resolve(response({}, { status: 401 }))
  await leavingA
  await tick()
  assert.equal(local.getItem(AUTH_TOKEN_KEY), 'new')
  assert.equal(vm.identity.value?.user_id, 'B')
  await vm.logout()
  assert.equal(local.getItem(AUTH_TOKEN_KEY), null)
  assert.equal(vm.authReady.value, false)
  assert.deepEqual(calls.filter(call => call.url === '/api/auth/logout').map(({ init }) => [init?.method, bearer(init)]),
    [['POST', 'Bearer old'], ['POST', 'Bearer new']])
})
test('身份核验途中到达的有效门户登录可用；旧核验迟到和跨标签清空都不能复活旧身份', async t => {
  const oldMe = Promise.withResolvers<Response>()
  const proof = createSsoProof('B', '门户用户', 'test-only')
  const calls = recordFetch((url, init) => {
    if (url === '/api/auth/me' && bearer(init) === 'Bearer old') return oldMe.promise
    if (url === '/api/auth/me' && bearer(init) === 'Bearer new') return me('B')
    if (url === '/api/auth/business-sso') return response({ ok: true, token: 'new' })
    if (url === '/api/auth/logout') return response({ ok: true })
    throw new Error('Unexpected request')
  })
  const { local, page, events, vm } = sessionPage('old')
  await t.waitFor(() => assert.ok(calls.some(({ url, init }) => url === '/api/auth/me' && bearer(init) === 'Bearer old')))
  page.hash = '/quote?' + new URLSearchParams({ ...proof }).toString()
  events.dispatchEvent(new Event('hashchange'))
  await t.waitFor(() => assert.equal(vm.identity.value?.user_id, 'B'))
  const exchanges = calls.filter(call => call.url === '/api/auth/business-sso')
  assert.equal(exchanges.length, 1)
  assert.deepEqual(JSON.parse(String(exchanges[0].init?.body)), proof)
  assert.equal(bearer(exchanges[0].init), 'Bearer old', 'the exchange replaces the captured prior session')
  assert.equal(page.hash, '#/quote')
  oldMe.resolve(response({}, { status: 401 }))
  await tick()
  assert.equal(local.getItem(AUTH_TOKEN_KEY), 'new')
  assert.equal(vm.identity.value?.user_id, 'B')
  local.clear()
  events.dispatchEvent(Object.assign(new Event('storage'), { key: null }))
  await tick()
  assert.equal(vm.authReady.value, false)
  assert.equal(vm.identity.value, null)
  assert.equal(local.getItem(AUTH_TOKEN_KEY), null)
})
test('网关以 4401 拒绝令牌时广播 AUTH_FAILED 且不再带同一令牌重连；换令牌后恢复', async () => {
  class Socket {
    static OPEN = 1; static instances: Socket[] = []
    readyState = 1; sent: any[] = []; onopen: any; onmessage: any; onerror: any; onclose: any
    constructor(readonly url: string) { Socket.instances.push(this) }
    send(text: string) { this.sent.push(JSON.parse(text)) } close() {}
  }
  Object.defineProperty(globalThis, 'WebSocket', { value: Socket, configurable: true })
  const headers: Headers[] = []
  globalThis.fetch = (async (_u: unknown, init?: RequestInit) => { headers.push(new Headers(init?.headers)); return response({ ok: true, data: [] }) }) as typeof fetch
  const core = new QuoteCore(); const out: any[] = []
  const port = core.connectPort({ postMessage: m => out.push(m) })
  try {
    port.onMessage({ type: 'INIT_CONNECTIONS', identifiers: { clientId: 'c', userScope: 'u', authToken: 'old', wsUrl: 'ws://x/ws/quote' } } as any)
    const ws = Socket.instances.at(-1)!; ws.onopen(); await tick()
    assert.equal(headers[0].get('X-Auth-Token'), null)
    ws.onclose({ code: 4401, reason: '' })
    assert.equal(out.some(m => m.type === 'AUTH_FAILED'), true)
    await new Promise(r => setTimeout(r, 1300))
    assert.equal(Socket.instances.length, 1, 'rejected token is not retried')
    const late = core.connectPort({ postMessage: m => out.push({ late: true, ...m }) })
    late.onMessage({ type: 'INIT_CONNECTIONS', identifiers: { clientId: 'd', userScope: 'u', authToken: 'old' } } as any)
    assert.equal(out.some(m => m.late && m.type === 'AUTH_FAILED'), true, 'a later tab learns about the rejection')
    port.onMessage({ type: 'INIT_CONNECTIONS', identifiers: { clientId: 'c', userScope: 'u', authToken: 'new' } } as any)
    assert.equal(Socket.instances.length, 2, 'fresh token reconnects')
    Socket.instances.at(-1)!.onopen(); Socket.instances.at(-1)!.onmessage({ data: JSON.stringify({ op: 'auth', ok: false }) })
    assert.equal(out.filter(m => m.type === 'AUTH_FAILED').length >= 3, true)
  } finally { core.dispose() }
})

/* ---------------- 意向询价 ---------------- */
test('全选停止询价先确认服务端命中范围，取消不发请求，确定后发送原谓词', async () => {
  imBinding.value = { account_uid: 'acct', workbench_id: 'wb', version: 1 } as any
  const calls = recordFetch(url => response(url.includes('/rfq/stop') ? { ok: true, data: { count: 1500 } } : { ok: true, data: { items: [] } }))
  const vm = setup(Quote)
  vm.takePage({ ok: true, data: buildBonds().slice(0, 3), total: 1500, hasMore: true, nextBefore: 1, nextUni: 0 }, 'replace')
  vm.toggleAll()
  assert.equal(vm.checkedCount.value, 1500)
  let seen = confirmations(false)
  await vm.stopRfq()
  assert.match(seen[0].content, /以服务端命中为准共 1500 只债券/)
  assert.equal(calls.filter(c => c.url.includes('/rfq/stop')).length, 0)
  seen = confirmations(true)
  await vm.stopRfq()
  const stop = calls.find(c => c.url.includes('/rfq/stop'))!
  assert.equal(JSON.parse(String(stop.init?.body)).selectAll, true)
})
test('推送触发的行情补拉防抖 1 秒且距上次补拉至少 3 秒', async () => {
  const delays: number[] = []
  const native = globalThis.setTimeout
  const capture = (body: () => void) => {
    globalThis.setTimeout = ((_fn: any, ms?: number) => { delays.push(ms ?? 0); return native(() => {}, 0) }) as typeof setTimeout
    try { body() } finally { globalThis.setTimeout = native }
  }
  const idle = setup(Quote)
  capture(() => idle.scheduleHeadSync())
  assert.equal(delays.at(-1), 1000, 'first pushed batch waits for the debounce only')
  recordFetch(() => response({source:'public', ok: true, data: [], total: 0, hasMore: false }))
  const busy = setup(Quote)
  await busy.headSync()
  capture(() => busy.scheduleHeadSync())
  assert.ok(delays.at(-1)! > 2500 && delays.at(-1)! <= 3000, 'a sync that just ran defers the next one to the 3 second gap: ' + delays.at(-1))
})
test('实时推送断开、令牌被拒或三级传输层不可用时提示补拉与传输层', () => {
  const vm = setup(Quote)
  assert.equal(vm.liveHint.value, '')
  vm.feedLink.value = { transport: 'shared-worker', connected: false, dropped: false, authFailed: false, unavailable: false }
  assert.equal(vm.liveHint.value, '', 'initial connection is not reported as dropped')
  vm.feedLink.value = { ...vm.feedLink.value, dropped: true }
  assert.match(vm.liveHint.value, /实时推送已断开，按 3 秒补拉（传输层：SharedWorker）/)
  vm.feedLink.value = { ...vm.feedLink.value, authFailed: true }
  assert.match(vm.liveHint.value, /认证失败/)
  vm.feedLink.value = { transport: null, connected: false, dropped: false, authFailed: false, unavailable: true }
  assert.match(vm.liveHint.value, /不可用/)
  vm.feedLink.value = { transport: 'worker', connected: true, dropped: false, authFailed: false, unavailable: false }
  assert.equal(vm.liveHint.value, '')
})
test('生产模式不挂调试埋点；价格形式只有收益率和 BP', () => {
  const vm = setup(Quote)
  assert.equal(vm.debug, false)
  assert.deepEqual(vm.INTENT_MODES.map((m: any) => m[1]), ['yield', 'bp'])
})
test('全选计数以服务端命中为准，取消个别券从命中数中扣除', () => {
  const scope = effectScope(); scopes.push(scope)
  const total = { value: 120 } as any
  const sel = scope.run(() => useQuoteSelection(total))!
  sel.toggleAll(); sel.toggle('A')
  assert.equal(sel.checkedCount.value, 119); assert.equal(sel.isPicked('A'), false); assert.equal(sel.isPicked('B'), true)
})

/* ---------------- 机器人监控 ---------------- */
const peer = { id: 'peer', name: '对手', bonds: [{ code: 'A.IB', name: '甲券', sessionId: 'ma', groupId: 'ga', stage: '询价中' }] }
test('机器人总开关先确认；取消不提交，确定后提交目标状态', async () => {
  const calls = recordFetch(() => response({ ok: true, data: { botStatus: '停止', stats: [] } }))
  const vm = setup(Monitor)
  vm.botOn.value = true
  let seen = confirmations(false)
  await vm.toggleBot()
  assert.equal(seen[0].title, '停止机器人'); assert.equal(calls.filter(c => c.url.includes('/bot/toggle')).length, 0)
  seen = confirmations(true)
  await vm.toggleBot()
  const post = calls.find(c => c.url.includes('/bot/toggle'))!
  assert.deepEqual(JSON.parse(String(post.init?.body)), { status: '停止' })
})
test('主动撤价与人工介入先确认作用范围', async () => {
  const calls = recordFetch(() => response({ ok: true, data: {} }))
  const vm = setup(Monitor)
  vm.cps.value = [peer]; vm.selCpId.value = 'peer'; vm.activeBond.value = 'A.IB'
  let seen = confirmations(false)
  await vm.confirmWithdraw(peer.bonds[0]); await vm.confirmPause('ma')
  assert.match(seen[0].content, /甲券/); assert.match(seen[1].content, /对手.*甲券/)
  assert.equal(calls.filter(c => c.init?.method === 'POST').length, 0)
  seen = confirmations(true)
  await vm.confirmWithdraw(peer.bonds[0]); await vm.confirmPause()
  const posts = calls.filter(c => c.init?.method === 'POST').map(c => c.url)
  assert.ok(posts.includes('/api/negotiation/groups/ga/sending')); assert.ok(posts.includes('/api/im/inquiry/session/pause'))
})
test('输入法上屏回车不发送人工消息', async () => {
  const calls = recordFetch(() => response({ ok: true, data: { cmd_id: 'c1', status: 'submitted' } }))
  const vm = setup(Monitor)
  vm.cps.value = [peer]; vm.selCpId.value = 'peer'; vm.chatInput.value = '你好'
  vm.onSendKey({ isComposing: true, keyCode: 229 } as KeyboardEvent); await tick()
  assert.equal(calls.filter(c => c.url.includes('/monitor/send')).length, 0)
  vm.onSendKey({ isComposing: false, keyCode: 13 } as KeyboardEvent); await tick()
  assert.equal(calls.filter(c => c.url.includes('/monitor/send')).length, 1)
})
test('聊天轮询内容不变时不替换数组引用', async () => {
  const messages = [{ id: 'm1', revision: 1, role: 'peer', text: 'hi', time: 1 }]
  recordFetch(() => response({ ok: true, data: { revision: 1, messages } }))
  const vm = setup(Monitor)
  vm.cps.value = [peer]; vm.selCpId.value = 'peer'
  await vm.loadChat(); const first = vm.rawChatCache.peer
  await vm.loadChat()
  assert.equal(vm.rawChatCache.peer, first)
})
test('增量通知遇确定性错误停止重连，暂时性错误按退避重连', async () => {
  const delays: number[] = []
  const native = globalThis.setTimeout
  globalThis.setTimeout = ((fn: any, ms?: number, ...args: any[]) => { if (ms && ms >= 1000) { delays.push(ms); return native(() => {}, 0) } return native(fn, ms, ...args) }) as typeof setTimeout
  try {
    recordFetch(url => url.includes('/negotiation/updates') ? response({ ok: true }) : response({ ok: true, data: {} }))
    const vm = setup(Monitor)
    await vm.connectUpdates()
    assert.deepEqual(delays, [], 'non event-stream responses are not retried')
    recordFetch(url => url.includes('/negotiation/updates') ? response({ hint: 'down' }, { status: 503 }) : response({ ok: true, data: {} }))
    await vm.connectUpdates(); await vm.connectUpdates()
    assert.equal(delays.length, 2)
    assert.ok(delays[0] >= 1200 && delays[0] <= 1800 && delays[1] >= 2400 && delays[1] <= 3600, String(delays))
    assert.equal(vm.updatesState.value, '连接中断，正在补拉')
  } finally { globalThis.setTimeout = native }
})

/* ---------------- 采集端切换 / 主用通道 / 共享配置权限 ---------------- */
test('下拉切换采集端先确认，取消时还原选择框且不提交', async () => {
  imLinks.value = [{ id: 'a', name: 'A', mode: 'oss', active: true, tested: true }, { id: 'b', name: 'B', mode: 'oss', active: false, tested: true }] as any
  const calls = recordFetch(() => response({ ok: true, data: { links: imLinks.value } }))
  const vm = setup(ImLinkBar, reactive({ showAddressBook: true, showAddressBookDetails: true }))
  const select = { value: 'b' }
  const seen = confirmations(false)
  await vm.onPick({ target: select })
  assert.match(seen[0].content, /B/); assert.equal(select.value, 'a')
  assert.equal(calls.length, 0)
  confirmations(true); select.value = 'b'
  await vm.onPick({ target: select })
  assert.equal(calls[0].url, '/api/im/links/b/activate')
})
test('切换主用通道先确认', async () => {
  imLinks.value = [{ id: 'x', mode: 'oss', name: 'X', active: false, configured: true }] as any
  const calls = recordFetch(() => response({ ok: true, data: { links: imLinks.value } }))
  const vm = setup(Link)
  vm.editing.value = 'x'
  const seen = confirmations(false)
  await vm.makeCurrent()
  assert.equal(seen[0].title, '切换主用通道'); assert.equal(calls.length, 0)
  confirmations(true); await vm.makeCurrent()
  assert.equal(calls[0].url, '/api/im/links/x/activate')
})
test('共享连接配置 can_manage=false 时只读，缺字段的旧后端按可维护处理', async () => {
  for (const [component, read] of [[QTradeSettings, 'qtSource'], [InnodealingSettings, 'quoteSource'], [MqSettings, 'mqConfig']] as const) {
    const vm = setup(component, reactive({ active: true }))
    vm.state.value = { revision: 'r', configured: true, credentials_set: true, collector_active: false, stats: {}, qt_account_ids: [] }
    assert.equal(vm.canManage.value, false, read + ' legacy backend')
    vm.state.value = { ...vm.state.value, can_manage: true }
    assert.equal(vm.canManage.value, true)
    vm.state.value = { ...vm.state.value, can_manage: false }
    assert.equal(vm.canManage.value, false, read)
    const calls = recordFetch(() => response({ ok: true, data: vm.state.value }))
    await vm.act('save')
    assert.equal(calls.length, 0, read + ' must not write without maintainer rights')
  }
})
test('设置面板未激活时暂停轮询，激活时立即补一次', async () => {
  const calls = recordFetch(() => response({ ok: true, data: { revision: 'r', configured: true, collector_state: 'stopped', stats: {}, qt_account_ids: [] } }))
  const props = reactive({ active: false })
  const vm = setup(QTradeSettings, props)
  vm.poll.start()
  await new Promise(r => setTimeout(r, 20)); assert.equal(calls.length, 0, 'inactive panel does not poll')
  props.active = true; await nextTick(); await tick()
  assert.equal(calls.length, 1, 'activation refreshes immediately')
})
