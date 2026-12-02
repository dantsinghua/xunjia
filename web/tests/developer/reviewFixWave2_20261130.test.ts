/** 2026-11-30 第二轮:升级诊断权限、会话清空 superseded、解析死信与入站隔离、拒绝码、429/413、北京时间与行情主流程拆分。 */
import { afterEach, test } from 'node:test'
import assert from 'node:assert/strict'
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { effectScope, nextTick, reactive } from 'vue'
import { api } from '../../src/api'
import { normChat } from '../../src/api/monitor'
import { normalizeBondDetail } from '../../src/api/bondDetail'
import { authFetch, AUTH_TOKEN_KEY, HttpError, setAuthUserId } from '../../src/lib/http'
import { shanghaiStamp } from '../../src/lib/format'
import { orgReadNotice } from '../../src/lib/orgTree'
import { pollDelay } from '../../src/lib/polling'
import { MARKET_CADENCE } from '../../src/lib/useMarketFeed'
import { clearImState, imBinding } from '../../src/lib/imLink'
import {
  SESSION_RESET_LABELS, commandReasonText, deadLetterRange, deadLetterThreads, quarantineActionable, quarantineConfirm,
  reviewErrorText, sessionResetPending, sessionResetSettled, skipAnalysisConfirm, skipReasonError, traceStepNote,
  upgradeDiagnosticsVisible, yieldTickValid,
} from '../../src/lib/manualReview'
import UpgradeSyncSettings from '../../src/components/UpgradeSyncSettings.vue'
import UpgradeJobReport from '../../src/components/UpgradeJobReport.vue'
import SessionResetSettings from '../../src/components/SessionResetSettings.vue'
import ManualReviewModal from '../../src/components/ManualReviewModal.vue'
import StrategyModal from '../../src/components/StrategyModal.vue'
import RfqAssignModal from '../../src/components/RfqAssignModal.vue'
import FileTransferFiles from '../../src/components/FileTransferFiles.vue'
import CollectorHistory from '../../src/components/CollectorHistory.vue'
import CollectorAccountSettings from '../../src/components/CollectorAccountSettings.vue'
import Quote from '../../src/pages/Quote.vue'
import { STRATEGY_DEFAULT } from '../../src/lib/types'
import { buildBonds } from './fixtures'

const response = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status })
const tick = () => new Promise(resolve => setTimeout(resolve, 0))
const scopes: ReturnType<typeof effectScope>[] = []
const globalsBefore = new Map(['fetch', 'localStorage', 'sessionStorage', 'document', 'window', 'location'].map(name => [name, Object.getOwnPropertyDescriptor(globalThis, name)]))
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
  return scope.run(() => component.setup(props, { expose() {}, emit() {} })) as any
}
function define(name: string, value: unknown) { Object.defineProperty(globalThis, name, { value, configurable: true, writable: true }) }
function storage(entries: Record<string, string> = {}) {
  const values = new Map(Object.entries(entries))
  return { getItem: (k: string) => values.get(k) ?? null, setItem: (k: string, v: string) => { values.set(k, v) }, removeItem: (k: string) => { values.delete(k) } }
}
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
const posts = (calls: { url: string; init?: RequestInit }[]) => calls.filter(c => c.init?.method === 'POST')
/** 2026-11-30 16:30:05 UTC = 北京时间 12-01 00:30:05 */
const INSTANT = Date.UTC(2026, 10, 30, 16, 30, 5) / 1000

/* ---------------- 1. 升级面板权限 ---------------- */
test('升级诊断入口:can_operate=false 隐藏，旧后端缺字段按可操作，通道不可读时交由服务端裁决', () => {
  assert.equal(upgradeDiagnosticsVisible(undefined), false)
  assert.equal(upgradeDiagnosticsVisible({}), false, 'legacy backend without can_operate')
  assert.equal(upgradeDiagnosticsVisible({can_read_diagnostics: true,  can_operate: true }), true)
  assert.equal(upgradeDiagnosticsVisible({can_read_diagnostics: false,  can_operate: false }), false)
  assert.equal(upgradeDiagnosticsVisible({can_read_diagnostics: true,  can_operate: false, config_error: 'UPGRADE_CHANNEL_UNAVAILABLE' }), true)
})
test('非操作员不请求诊断与日志，缺少 blockers/恢复明细也不报错', async () => {
  define('localStorage', storage({ [AUTH_TOKEN_KEY]: 'tok' })); define('sessionStorage', storage()); define('location', { pathname: '/link' })
  const calls = recordFetch()
  const vm = setup(UpgradeSyncSettings, reactive({ active: true }))
  const job = { id: 'job-1', state: 'failed', message: '升级失败', created_at: 1, updated_at: 2, detail: { phase: 'failed', rollback: 'failed' } }
  vm.applyStatus({can_read_diagnostics: false,  enabled: true, can_upgrade: false, can_operate: false, current_build: 'b', retention_days: 30, job })
  assert.equal(vm.diagnosticsVisible.value, false)
  vm.toggleDiagnostics(); await vm.downloadLog(); await tick()
  assert.equal(calls.length, 0, 'non-operators must not hit the 403 diagnostics endpoints')
  vm.applyStatus({can_read_diagnostics: true,  enabled: true, can_upgrade: true, current_build: 'b', retention_days: 30, job })
  assert.equal(vm.diagnosticsVisible.value, true, 'legacy backend keeps the entry')
})
test('升级报告对非操作员改为联系操作员，时间按北京时间', () => {
  const state = {can_read_diagnostics: false,  enabled: true, can_upgrade: false, can_operate: false, current_build: 'b', retention_days: 30,
    job: { id: 'j', state: 'failed', message: 'x', created_at: 1, updated_at: INSTANT, detail: { phase: 'failed', rollback: 'failed' } } }
  const base = { state, unknown: false, diagnostics: null, diagnosticsOpen: false, diagnosticsLoading: false, diagnosticsError: '', logError: '' }
  const hidden = setup(UpgradeJobReport, reactive({ ...base, diagnosticsVisible: false }))
  assert.match(hidden.recovery.value.message, /请联系升级操作员处理/)
  assert.doesNotMatch(hidden.recovery.value.message, /下载诊断日志/)
  const shown = setup(UpgradeJobReport, reactive({ ...base, diagnosticsVisible: true }))
  assert.match(shown.recovery.value.message, /下载诊断日志/)
  assert.equal(shown.when(INSTANT), '2026-12-01 00:30:05')
  assert.equal(shown.when(undefined), '尚无记录')
})

/* ---------------- 2. 会话清空 superseded ---------------- */
test('会话清空 superseded 是终态：有文案、停止轮询、允许重新发起', () => {
  assert.match(SESSION_RESET_LABELS.superseded, /已被新绑定取代/)
  assert.equal(sessionResetSettled('superseded'), true); assert.equal(sessionResetPending('superseded'), false)
  assert.equal(sessionResetSettled('complete'), true); assert.equal(sessionResetPending('complete'), false)
  assert.equal(sessionResetSettled('blocked'), false); assert.equal(sessionResetPending('blocked'), false)
  assert.equal(sessionResetPending('waiting_native'), true)
  imBinding.value = { account_uid: 'acct', workbench_id: 'wb', version: 2 } as any
  recordFetch(() => response({ ok: true, data: null }))
  const vm = setup(SessionResetSettings, reactive({ offline: false }))
  vm.status.value = { reset_id: 'r', scope: { workbench_id: 'wb', account_uid: 'acct' }, binding_version: 1, account_epoch: 3, state: 'superseded', code: 'SESSION_RESET_BINDING_CHANGED', snapshot: null, created_at: 1, updated_at: 2 }
  assert.equal(vm.pending.value, false)
  assert.equal(vm.labels[vm.status.value.state], SESSION_RESET_LABELS.superseded)
})

/* ---------------- 3. 解析死信、入站隔离、拒绝码 ---------------- */
const letter = { analysis_id: 'an-1', from_revision: 4, through_revision: 7, attempts: 5, failure: 'DIFY_TIMEOUT' }
const snapshot = { engine: 'v22', revision: 9, send_allowed: true, threads: [
  { thread_id: 't-ok', peer_uid: 'peer-a', analysis_state: 'COMMITTED', analysis_dead_letter: null },
  { thread_id: 't/dead', peer_uid: 'peer-b', analysis_state: 'FAILED_REVIEW', analysis_attempts: 5, analysis_dead_letter: letter },
] }
test('死信线程筛选、范围文案与跳过原因校验', () => {
  assert.deepEqual(deadLetterThreads(snapshot.threads as any).map(t => t.thread_id), ['t/dead'])
  assert.deepEqual(deadLetterThreads(undefined), [])
  assert.equal(deadLetterRange(letter), '第 5–7 条入站')
  assert.equal(deadLetterRange({ from_revision: 6, through_revision: 7 }), '第 7 条入站')
  assert.equal(skipReasonError('  '), '请填写跳过原因'); assert.match(skipReasonError('x'.repeat(1001)), /1000/); assert.equal(skipReasonError('已人工核对'), '')
  const confirm = skipAnalysisConfirm('peer-b', letter)
  assert.equal(confirm.danger, true); assert.match(confirm.content, /peer-b.*第 5–7 条入站.*不会生成报价/)
})
test('人工处理：跳过此批解析需二次确认与必填原因，按后端契约提交', async () => {
  const calls = recordFetch(url => url.startsWith('/api/negotiation/state') ? response({ ok: true, data: snapshot })
    : url.startsWith('/api/negotiation/quarantine?') ? response({ ok: true, data: [] })
    : response({ ok: true, data: { thread_id: 't/dead', analysis_id: 'an-1', analyzed_revision: 7, state: 'SKIPPED' } }))
  const vm = setup(ManualReviewModal, reactive({ open: true }))
  await tick(); await tick()
  assert.deepEqual(vm.dead.value.map((t: any) => t.thread_id), ['t/dead'])
  assert.equal(calls.find(c => c.url.startsWith('/api/negotiation/quarantine?'))!.url, '/api/negotiation/quarantine?state=QUARANTINED&limit=100')
  vm.choose(vm.dead.value[0])
  let seen = confirmations(true)
  await vm.skip()
  assert.equal(seen.length, 0, 'empty reason is rejected before confirmation'); assert.equal(vm.actionError.value, '请填写跳过原因')
  vm.reason.value = '已人工核对，与询价无关'
  seen = confirmations(false); await vm.skip()
  assert.equal(seen[0].title, '跳过此批解析'); assert.equal(posts(calls).length, 0)
  confirmations(true); await vm.skip()
  const post = posts(calls)[0]
  assert.equal(post.url, '/api/negotiation/threads/t%2Fdead/analysis/skip')
  assert.deepEqual(JSON.parse(String(post.init?.body)), { analysis_id: 'an-1', through_revision: 7, reason: '已人工核对，与询价无关' })
})
test('人工处理：过期的死信给出可操作提示', async () => {
  recordFetch((url, init) => init?.method === 'POST' ? response({ ok: false, hint: 'ANALYSIS_NOT_FAILED_REVIEW: refresh the thread before skipping' }, 400)
    : url.startsWith('/api/negotiation/state') ? response({ ok: true, data: snapshot }) : response({ ok: true, data: [] }))
  const vm = setup(ManualReviewModal, reactive({ open: true }))
  await tick(); await tick()
  vm.choose(vm.dead.value[0]); vm.reason.value = '核对'
  confirmations(true); await vm.skip()
  assert.match(vm.actionError.value, /已不在待人工状态/)
})
test('隔离入站：仅待处理可操作，重放与丢弃都要确认，路径与后端一致', async () => {
  const held = { quarantine_id: 'q 1', state: 'QUARANTINED', reason: 'UNKNOWN_PEER', attempts: 2, peer_uid: 'peer-c', created_at: INSTANT, updated_at: INSTANT }
  assert.equal(quarantineActionable(held as any), true); assert.equal(quarantineActionable({ state: 'WAITING_TARGET' }), true)
  assert.equal(quarantineActionable({ state: 'REPLAYED' }), false); assert.equal(quarantineActionable({ state: 'DISCARDED' }), false)
  assert.equal(quarantineConfirm('discard', held).danger, true); assert.match(quarantineConfirm('replay', held).content, /peer-c/)
  const calls = recordFetch(url => url.startsWith('/api/negotiation/state') ? response({ ok: true, data: { ...snapshot, threads: [] } })
    : url.startsWith('/api/negotiation/quarantine?') ? response({ ok: true, data: [held] })
    : response({ ok: true, data: { quarantine_id: 'q 1', state: url.endsWith('/replay') ? 'REPLAYED' : 'DISCARDED' } }))
  const vm = setup(ManualReviewModal, reactive({ open: true }))
  await tick(); await tick()
  confirmations(false); await vm.resolve(vm.held.value[0], 'discard')
  assert.equal(posts(calls).length, 0)
  confirmations(true); await vm.resolve(vm.held.value[0], 'replay')
  await vm.resolve({ ...held, state: 'REPLAYED' }, 'discard')
  assert.deepEqual(posts(calls).map(c => c.url), ['/api/negotiation/quarantine/q%201/replay'])
})
test('聊天消息与链路证据：FAILED_REVIEW、回复重试用尽、PENDING_TIMEOUT 有人工处理文案', () => {
  const [m] = normChat({ messages: [{ id: 'm', text: 'x', dir: 'in', time: INSTANT, analysis_state: 'FAILED_REVIEW', bond_state: '解析失败待人工' }] })
  assert.equal(m.analysisState, 'FAILED_REVIEW'); assert.equal(m.bond_state, '解析失败待人工')
  assert.match(traceStepNote({ title: '回复任务', desc: '…；状态：FAILED_REVIEW', chips: [] }), /REPLY_RETRY_EXHAUSTED.*暂停/)
  assert.match(traceStepNote({ title: '决策记录', desc: '…；状态：FAILED_REVIEW', chips: [] }), /恢复本券/)
  assert.match(traceStepNote({ title: '分析记录', desc: '…；状态：FAILED_REVIEW', chips: [] }), /跳过此批/)
  assert.match(traceStepNote({ title: '分析记录', desc: '…；状态：SKIPPED', chips: [] }), /人工跳过/)
  assert.match(traceStepNote({ title: '发送回执', desc: '…', chips: [{ k: 'evidence', v: 'PENDING_TIMEOUT' }] }), /超时.*核对未决指令/)
  assert.equal(traceStepNote({ title: '分析记录', desc: '…；状态：COMMITTED', chips: [] }), '')
  assert.match(commandReasonText('REPLY_RETRY_EXHAUSTED'), /暂停/); assert.match(commandReasonText('PENDING_TIMEOUT'), /超时/)
  assert.equal(commandReasonText('OTHER'), 'OTHER'); assert.equal(commandReasonText(undefined), '')
})
test('提交拒绝码：初始收益率精度与账号上下文变化给出友好提示', async () => {
  const tick = new HttpError(400, { ok: false, submitted: false, code: 'OPENING_YIELD_TICK', hint: '初始收益率须为0.01精度，本次未提交', bond_code: 'A.IB' })
  assert.match(reviewErrorText(tick, ''), /^A\.IB：初始收益率须为 0\.01 精度/)
  const changed = new HttpError(409, { ok: false, submitted: false, code: 'ACCOUNT_CONTEXT_CHANGED', hint: 'x' })
  assert.match(reviewErrorText(changed, ''), /账号或配置已变化，本次未提交/)
  assert.equal(reviewErrorText(new HttpError(400, { hint: '其他原因' }), 'f'), '其他原因')
  assert.equal(reviewErrorText(null, '兜底'), '兜底')
  recordFetch(() => response({ ok: false, submitted: false, code: 'ACCOUNT_CONTEXT_CHANGED', hint: 'x' }, 503))
  const sent = await api.monitorSend('peer', '', 'hi', 'req-1')
  assert.equal(sent.ok, false); assert.match(sent.hint || '', /本次未提交/)
  recordFetch(() => { throw new TypeError('offline') })
  assert.equal((await api.monitorSend('peer', '', 'hi', 'req-2')).hint, '发送请求没有完成', 'transport loss stays uncertain')
})
test('初始收益率按数值 0.01 精度前置校验，末尾补零不算超位', () => {
  for (const ok of ['2', '2.1', '2.10', '2.1000', '-0.05']) assert.equal(yieldTickValid(ok), true, ok)
  for (const bad of ['2.105', '2.0001', 'abc', '']) assert.equal(yieldTickValid(bad), false, bad)
  define('window', { innerWidth: 1440 })
  define('document', { documentElement: { clientWidth: 1440 }, body: { style: { setProperty() {}, removeProperty() {} }, classList: { add() {}, remove() {} } } })
  recordFetch(() => response({ ok: true, data: { org_state: 'empty', org: {}, contacts: [] } }))
  const vm = setup(RfqAssignModal, reactive({ open: false, bonds: buildBonds().slice(0, 1), floors: {}, savedFloors: {} }))
  const draft = { ...vm.seed(buildBonds()[0]), uins: ['p'], our_side: 'BUY', volume_wan: '10', opening_yield_pct: '2.105', limit_yield_pct: '2', step_bp: '1' }
  assert.deepEqual(vm.draftIssues(draft).map((i: any) => i.field), ['opening_yield_pct'])
  assert.deepEqual(vm.draftIssues({ ...draft, opening_yield_pct: '2.10' }), [])
})
test('策略步幅必须大于 0，否则不提交', async () => {
  define('window', { innerWidth: 1440 })
  define('document', { documentElement: { clientWidth: 1440 }, body: { style: { setProperty() {}, removeProperty() {} }, classList: { add() {}, remove() {} } } })
  imBinding.value = { account_uid: 'acct', workbench_id: 'wb', version: 1 } as any
  const calls = recordFetch()
  const vm = setup(StrategyModal, reactive({ open: true, value: { ...STRATEGY_DEFAULT } }))
  vm.draft.step = 0
  await vm.save()
  assert.equal(calls.length, 0)
})
test('api 路径与查询参数和后端一致', async () => {
  const calls = recordFetch(() => response({ ok: true, data: [] }))
  await api.quarantine(undefined, 20); await api.quarantine('WAITING_TARGET')
  await api.resolveQuarantine('q', 'discard'); await api.negotiationState()
  assert.deepEqual(calls.map(c => c.url), ['/api/negotiation/quarantine?limit=20', '/api/negotiation/quarantine?state=WAITING_TARGET&limit=100',
    '/api/negotiation/quarantine/q/discard', '/api/negotiation/state'])
})

/* ---------------- 4. 429 / 413 ---------------- */
test('429/413 不当作登录过期，兜底文案友好，限流码可识别', async () => {
  const local = storage({ [AUTH_TOKEN_KEY]: 'tok' }); define('localStorage', local)
  const events: string[] = []
  define('window', { dispatchEvent: (e: Event) => events.push(e.type) })
  for (const [status, body, pattern] of [[429, {}, /请求过于频繁/], [413, {}, /请求内容过大/], [429, { code: 'TOOL_RATE_LIMITED', hint: '公开工具调用过于频繁，请稍后重试' }, /过于频繁/]] as const) {
    recordFetch(() => response(body, status))
    await assert.rejects(authFetch('/api/x'), (e: unknown) => e instanceof HttpError && e.status === status && pattern.test(e.message) && pattern.test(reviewErrorText(e, '')))
  }
  assert.deepEqual(events, []); assert.equal(local.getItem(AUTH_TOKEN_KEY), 'tok')
  recordFetch(() => response({}, 401))
  await assert.rejects(authFetch('/api/x'))
  assert.deepEqual(events, ['xj-auth-expired'])
})

/* ---------------- 5. 北京时间 ---------------- */
test('设置页、组织架构与详情曲线时间与浏览器时区无关', () => {
  process.env.TZ = 'America/New_York'
  assert.equal(shanghaiStamp(INSTANT), '2026-12-01 00:30:05')
  assert.equal(shanghaiStamp(0, '未记录'), '未记录'); assert.equal(shanghaiStamp(null, '未记录'), '未记录'); assert.equal(shanghaiStamp('x', '—'), '—')
  assert.match(orgReadNotice({ departments: [{ id: 'd', parent_id: '', name: 'D', order: 1 }], members: [] } as any, { org_state: 'error', org_updated_at: INSTANT }), /2026-12-01 00:30:05/)
  imBinding.value = { account_uid: 'acct', workbench_id: 'wb', version: 1 } as any
  recordFetch(() => response({ ok: true, data: null }))
  assert.equal(setup(FileTransferFiles, reactive({ offline: true })).when(INSTANT), '2026-12-01 00:30:05')
  assert.equal(setup(CollectorHistory, reactive({ online: false })).when(INSTANT), '2026-12-01 00:30:05')
  assert.equal(setup(CollectorAccountSettings, reactive({ autoLoad: false })).when(INSTANT), '2026-12-01 00:30:05')
  const detail = normalizeBondDetail({ bond: { name: '甲', code: 'A.IB' }, hist: { as_of: INSTANT, avg_trade: [{ t: INSTANT, y: 2 }], cnbd_val: [] } }, 'A.IB')
  assert.equal(detail.histByRange['1M'].avgSingleLabel, '2026-12-01 · 2.0000%')
  assert.equal(detail.histByRange['1M'].d2, '12/01')
})
test('源码中不再有按浏览器本地时区格式化的写法', () => {
  const offenders: string[] = []
  const walk = (dir: string) => {
    for (const name of readdirSync(dir)) {
      const path = join(dir, name)
      if (statSync(path).isDirectory()) walk(path)
      else if (/\.(ts|vue)$/.test(name) && /toLocale(String|DateString|TimeString)\((\)|'zh)/.test(readFileSync(path, 'utf8'))) offenders.push(path)
    }
  }
  walk(join(process.cwd(), 'src'))
  assert.deepEqual(offenders, [])
})

/* ---------------- 6. 行情主流程拆分与补拉降频 ---------------- */
test('行情补拉:推送健康时 15 秒兜底，断开时 3 秒，后台暂停', () => {
  assert.equal(pollDelay(MARKET_CADENCE, { hidden: false }), 3000)
  assert.equal(pollDelay(MARKET_CADENCE, { hidden: false, live: true }), 15000)
  assert.equal(pollDelay(MARKET_CADENCE, { hidden: true, live: true }), null)
})
test('Quote 页的行情状态来自 useMarketFeed；推送在线降频，私有 QT 合并与非聚合视图保持 3 秒', async () => {
  recordFetch(() => response({source:'public', ok: true, data: [], total: 0, hasMore: false }))
  const vm = setup(Quote)
  assert.equal(vm.bonds, vm.feed.bonds); assert.equal(vm.feedLink, vm.feed.feedLink); assert.equal(vm.headSync, vm.feed.headSync)
  const delays: number[] = []
  const native = globalThis.setTimeout
  globalThis.setTimeout = ((fn: any, ms?: number, ...args: any[]) => { if (ms === 3000 || ms === 15000) { delays.push(ms); return native(() => {}, 0) } return native(fn, ms, ...args) }) as typeof setTimeout
  try {
    vm.feed.startPolling()
    vm.feedLink.value = { transport: 'shared-worker', connected: true, dropped: false, authFailed: false, unavailable: false }
    await nextTick()
    vm.feedLink.value = { ...vm.feedLink.value, connected: false, dropped: true }
    await nextTick()
    vm.feedLink.value = { ...vm.feedLink.value, connected: true, dropped: false }
    await nextTick()
    vm.privateCombined.value = true
    await nextTick()
    vm.privateCombined.value = false
    await nextTick()
    vm.selectChan(1)
    await nextTick()
  } finally { globalThis.setTimeout = native; vm.feed.stop() }
  assert.deepEqual(delays, [3000,15000,3000,15000,3000,15000,3000,3000], 'private QT merge and non-aggregate views are not push driven')
  assert.equal(vm.liveHint.value, '')
})
