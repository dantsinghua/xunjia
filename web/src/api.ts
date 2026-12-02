import { newRequestId } from './lib/requestId'
/** 现券询价谈价机器人 · 前端接口封装(正式服务 8120)。
 *  约定:后端一律 { ok, data } 形状(见 docs/02-frontend-contract.md)。
 *  后端字段口径与前端模型不同(如 cp_id / spread_bp / my_yield / value+unit),
 *  这里逐端做 normalize(照 bondtrade web 的 normalizeInstr 套路)。
 *  请求失败保留失败语义，不用演示数据填补正式交易视图。 */
import { STRATEGY_DEFAULT, type BondRow, type BondDetail, type ChatMsg, type Counterparty, type DetailRow, type Strategy, type TraceView } from './lib/types'
import { authFetch, HttpError, isSubmitRejected, requestJson } from './lib/http'
import { reviewErrorText } from './lib/manualReview'
import { DeterministicError, isDeterministicFailure } from './lib/polling'
import { normBonds } from './api/bondRows'
import { normalizeBondDetail } from './api/bondDetail'
import { emptySummary, normChat, normCp, normDetailRows, normSummary } from './api/monitor'
import { normalizeQaAnswer } from './api/qaAnswer'
import { downloadWorkflowBlob, downloadXlsx, jget, jpost, result, writeJson } from './api/requests'
import type { Dict, Resp } from './api/fields'
import type {
  UnknownCommand, SessionResetStatus, FilterSpec, Selection, RfqPolicy, CounterpartyCapacity,
  RfqPreview, RfqSubmission, BulkResult, CollectorSelection, CollectorCatalog,
  CollectorSelectionResult, NativeHistoryPage, TransferFilePage, MqConfig, MqConfigInput,
  MqConnectionTest, UpgradeDiagnostics, UpgradeSyncStatus, DifyFlowState, QaWorkflowState,
  QaWorkflowInput, QaWorkflowAnswer, QaSession, QaSessionDetail, QaRequestScope,
  QtSourceState, QtSourceInput, BondsResp, QuoteSourceState, QuoteSourceProbe, ImLinkTest, ImContactsPayload,
  NegotiationSnapshot, AnalysisSkipResult, QuarantineState, QuarantinedInbound, QuarantineResolution,
} from './api/contracts'
import type { ImLink } from './lib/imLink'

export type {
  BondRow, BondStatus, BondDetail, Counterparty, ChatMsg, DetailRow, Strategy, QaResult, TraceView, ChartSpec,
} from './lib/types'
export type * from './api/contracts'
export { applyBondStatic } from './api/bondRows'
export { traceOf } from './api/monitor'

type ResolvedBonds<Row> = Resp<Row[]> & Pick<BondsResp, 'privateCombined' | 'quoteConfigRevision'>

function normStrategy(d: Dict): Strategy {
  const templates = Array.isArray(d.templates) ? d.templates as Dict[] : []
  if (d.configured === false && templates.length === 0) return { ...STRATEGY_DEFAULT }
  const t = templates.find(t => t.template_id === d.active_template_id)
  if (!t) throw new Error('缺少当前策略模板')
  const sys = (d.system || {}) as Dict
  return { templateId:String(t.template_id), configured:true, startDev:Number(t.start_offset_bp), boundary:Number(t.boundary_bp), step:Number(t.step_bp), strict:t.strict_match === true, roundLot:Number(sys.s1_round_lot_wan), crossDay:Number(sys.s2_crossday_bp) }
}

export const api = {
  unknownCommands: (signal?:AbortSignal) => requestJson<Resp<UnknownCommand[]>>('/api/im/commands/unknown',{signal}),
  reconcileCommand: (id:string,body:{status:string;evidence:string;native_id?:string;expected_result_hash:string;confirmed:boolean}) => jpost<Resp<{state:string;needs_review:boolean}>>('/api/im/receipts/'+encodeURIComponent(id)+'/reconcile',body),
  /* ---------- 屏1 意向询价 ---------- */
  /** 行情分页:keyset 游标。before=0 取最新一页,之后传上一页的 nextBefore。
   *  不用 offset —— WS 往头部灌新券会让 offset 整体右移,翻页重复取行。
   *  失败不回退示例券:仅接受正式行情或本人内部意向来源，未知来源拒绝。 */
  async bonds(before = 0, limit = 0, groups: string[] = [], channel = 'best', broker = '', beforeUni: number | string = 0, filter?: FilterSpec, signal?: AbortSignal): Promise<BondsResp> {
    const empty = (hint: string, permanent = false): BondsResp => ({ ok: false, data: [], total: 0, hasMore: false, nextBefore: 0, hint, ...(permanent ? {retryable:false} : {}) })
    try {
      const p = new URLSearchParams()
      if (filter) p.set('filter', JSON.stringify(filter))
      if (limit) { p.set('before', String(before)); p.set('limit', String(limit)) }
      if (beforeUni) p.set('beforeUni', String(beforeUni))
      if (groups.length) p.set('groups', groups.join(','))
      if (channel && channel !== 'best') p.set('channel', channel)
      if (broker) p.set('broker', broker)
      const qs = p.toString() ? `?${p}` : ''
      const r = await requestJson<Resp<Dict[]> & Omit<Partial<BondsResp>, 'data'>>(`/api/bonds${qs}`, { signal })
      if (r?.ok === true && r.data != null) {
        if (!r.source || !['public', 'not_configured', 'qt_private', 'public_with_private_qt', 'private_intent'].includes(r.source)) return empty('后端未返回正式行情来源',true)
        if (!Array.isArray(r.data)) return empty('行情分页响应格式无效',true)
        const data = normBonds(r.data)
        return { ok: true, data, total: r.total ?? data.length, hasMore: r.hasMore ?? false, nextBefore: r.nextBefore ?? 0, nextUni: r.nextUni ?? 0, source: r.source, emptyReason: r.emptyReason, qtColumns:r.qtColumns, privateCombined:r.privateCombined, quoteConfigRevision:r.quoteConfigRevision, sourceNotice:r.sourceNotice, qtStatus:r.qtStatus }
      }
      return empty(r?.hint || '行情接口没有返回报价', isDeterministicFailure(r))
    } catch (e) {
      if (e instanceof HttpError) return empty(e.status >= 500 ? '行情服务暂时无法处理请求，请稍后重试' : e.message, isDeterministicFailure(e))
      if (e instanceof SyntaxError) return empty('行情响应格式异常，请刷新后重试',true)
      return empty('连不上询价服务')
    }
  },
  exportBonds: (filter:FilterSpec) => downloadXlsx('/api/bonds/export?' + new URLSearchParams({filter:JSON.stringify(filter)})),
  exportMonitor: (start: string, end: string, target: {scope: 'single'; peer: string} | {scope: 'all'}) =>
    downloadXlsx('/api/monitor/export?' + new URLSearchParams({start, end, ...target})),
  resolveBonds: (selection: Selection, signal?: AbortSignal): Promise<ResolvedBonds<BondRow>> => result(async () => {
    const r = await writeJson<ResolvedBonds<Dict>>('POST', '/api/bonds/resolve', { selection }, { signal })
    return { ...r, data: r.ok ? normBonds(r.data) : [] }
  }, [] as BondRow[]),
  getFloors: (signal?: AbortSignal) => requestJson<Resp<{items:{code:string;kind:'bp'|'yield';value:number|string;revision:number}[]}>>('/api/im/inquiry/floor', { signal }),
  brokers: () => jget<{ ok: boolean; data: { id: number; name: string }[] }>('/api/brokers'),

  async bond(code: string, signal?: AbortSignal): Promise<Resp<BondDetail>> {
    const r = await requestJson<Resp<Dict>>('/api/bond/' + encodeURIComponent(code), { signal })
    if (!r.ok || !r.data) throw new Error(r.hint || '债券详情读取失败')
    return { ok: true, data: normalizeBondDetail(r.data, code) }
  },
  /* 批量操作的"选择"有两种形态,见后端 _resolve_selection:
     ① 枚举 { windcodes }            —— 用户手点了几只
     ② 谓词 { selectAll, groups, except } —— 用户点了全选
     全选必须走谓词:几十万行下枚举会把前端 O(1) 的全选打回原形,请求体也能到几 MB。 */
  rfqStop: (sel: Selection) => result(() => jpost<Resp<BulkResult>>('/api/rfq/stop', sel), { stopped: [], count: 0 }),
  getStrategy: (signal?: AbortSignal) => result(async () => {
    const r = await requestJson<Resp<Dict>>('/api/strategy', { signal })
    return { ...r, data: r.ok ? normStrategy(r.data) : { ...STRATEGY_DEFAULT } }
  }, { ...STRATEGY_DEFAULT }),
  saveStrategy: (st: Strategy) => result(async () => {
    const r = await jpost<Resp<Dict>>('/api/strategy', { template_id: st.templateId || 'personal',
      start_offset_bp:st.startDev, boundary_bp:st.boundary, step_bp:st.step, strict_match:st.strict,
      system:{s1_round_lot_wan:st.roundLot,s2_crossday_bp:st.crossDay} })
    return { ...r, data:r.ok ? normStrategy(r.data) : st }
  }, st),

  /* ---------- 屏2 机器人监控 ---------- */
  async negotiationUpdates(after:number,signal:AbortSignal,onRevision:(revision:number)=>void,onOpen:()=>void):Promise<void> {
    // EventSource cannot attach this application's bearer token; use the shared authenticated transport.
    const response=await authFetch('/api/negotiation/updates?'+new URLSearchParams({after:String(after)}),{signal,headers:{Accept:'text/event-stream'}})
    if(!response.headers.get('Content-Type')?.includes('text/event-stream')||!response.body)throw new DeterministicError('增量通知暂不可用，定时补拉仍继续')
    onOpen()
    const reader=response.body.getReader(),decoder=new TextDecoder()
    let buffer='',revision=after
    try {
      while(!signal.aborted) {
        const chunk=await reader.read()
        if(chunk.done)break
        buffer+=decoder.decode(chunk.value,{stream:true})
        buffer=buffer.replace(/\r\n/g,'\n')
        if(buffer.length>65536)throw new Error('增量通知格式无效')
        let end:number
        while((end=buffer.indexOf('\n\n'))>=0){
          const frame=buffer.slice(0,end);buffer=buffer.slice(end+2)
          if(!frame.split('\n').some(line=>line.trim()==='event: changed'))continue
          const data=frame.split('\n').filter(line=>line.startsWith('data:')).map(line=>line.slice(5).trim()).join('\n')
          const next=JSON.parse(data).revision
          if(Number.isSafeInteger(next)&&next>revision){revision=next;onRevision(next)}
        }
      }
    } finally {await reader.cancel().catch(()=>{});reader.releaseLock()}
  },
  summary: () => result(async () => {
    const r = await jget<Resp<Dict>>('/api/monitor/summary')
    return { ...r, revision:typeof r.data?.revision==='number'?r.data.revision:r.revision,data: normSummary(r.data ?? {}) } as Resp<ReturnType<typeof normSummary>>
  }, emptySummary()),
  botToggle: (on: boolean) => result(() => jpost<Resp<{ botStatus: string }>>('/api/bot/toggle', { status: on ? '正常' : '停止' }), { botStatus: on ? '正常' : '停止' }),
  counterparties: (signal?: AbortSignal) => result(async () => {
    const r = await requestJson<Resp<Dict[]>>('/api/monitor/counterparties', { signal })
    return { ...r, data: (r.data ?? []).map(normCp) } as Resp<Counterparty[]>
  }, [] as Counterparty[]),
  async monitorChat(cp: string, cursor = ''): Promise<Resp<ChatMsg[]> & { hint?: string; nextCursor?: string | null; hasMore?: boolean; revision?:number }> {
    try {
      const r = await jget<Resp<unknown>>(`/api/monitor/chat?cp=${encodeURIComponent(cp)}${cursor ? "&cursor=" + encodeURIComponent(cursor) : ""}`)
      if (r && r.ok === true && r.data != null) { const page=r.data as Dict; return { ok: true, data: normChat(r.data), revision:typeof page.revision==='number'?page.revision:undefined, nextCursor:typeof page.nextCursor==='string'?page.nextCursor:null, hasMore:page.hasMore===true } }
      return { ok: false, data: [], hint: r?.ok === false && r.hint || '消息拉取失败' }
    } catch {
      return { ok: false, data: [], hint: '消息拉取失败' }
    }
  },
  async monitorSend(cp: string, bond: string, text: string, requestId: string = newRequestId()): Promise<{
    ok: boolean
    blocked?: boolean
    hint?: string
    data: { blocked: boolean; status: string; cmd_id: string; reason: string }
  }> {
    const empty = { blocked: false, status: '', cmd_id: '', reason: '' }
    try {
      const r = await jpost<Resp<Dict> & { blocked?: boolean; hint?: string }>('/api/monitor/send', {
        cp, bond, text, idempotency_key: requestId, request_id: requestId,
      })
      const data = (r?.data || {}) as Dict
      if (r && (r.blocked || data.blocked)) {
        return { ok: false, blocked: true, hint: r.hint, data: { ...empty, blocked: true, reason: String(r.hint || '') } }
      }
      if (r && r.ok === true) {
        return {
          ok: true,
          blocked: false,
          data: {
            blocked: false,
            status: String(data.status || ''),
            cmd_id: String(data.cmd_id || ''),
            reason: String(data.reason || ''),
          },
        }
      }
      return { ok: false, blocked: false, hint: r?.hint || '未发送', data: { ...empty, reason: String(r?.hint || '') } }
    } catch (e) {
      // 服务端明确未提交(如账号上下文已变)不是未完成;其余失败结果未知。
      const hint = isSubmitRejected(e) ? reviewErrorText(e, '未发送') : '发送请求没有完成'
      return { ok: false, blocked: false, hint, data: { ...empty, reason: hint } }
    }
  },
  setFloor: (codes: string[], value: string | number, kind: 'bp' | 'yield' = 'bp') => jpost<Resp<{ bp?: number; value?: number }>>('/api/im/inquiry/floor', kind === 'yield' ? { codes, kind, value } : { codes, kind, bp: value }),
  pauseSession: (member_id: string) => result(() => jpost<Resp<{ member_id: string }>>('/api/im/inquiry/session/pause', { member_id }), {} as { member_id: string }),
  resumeSession: (member_id: string) => result(() => jpost<Resp<{ member_id: string }>>('/api/im/inquiry/session/resume', { member_id }), {} as { member_id: string }),
  memberSending: (memberId:string,allowed:boolean) => result(()=>jpost<Resp<Dict>>('/api/negotiation/members/'+encodeURIComponent(memberId)+'/sending',{allowed}),{}),
  groupSending: (groupId:string,allowed:boolean) => result(()=>jpost<Resp<Dict>>('/api/negotiation/groups/'+encodeURIComponent(groupId)+'/sending',{allowed}),{}),
  markInquiry: (code: string, status: string) => result(() => jpost<Resp<{ code: string; status: string }>>('/api/im/inquiry/status', { code, status }), {} as { code: string; status: string }),
  detail: (cp: Counterparty) => result(async () => {
    const r = await jget<Resp<Dict[]>>(`/api/monitor/detail?cp=${encodeURIComponent(cp.id)}`)
    return { ...r, data: normDetailRows(r.data ?? []) } as Resp<DetailRow[]>
  }, [] as DetailRow[]),

  /* ---------- 屏3 智能问答 ---------- */
  /* ---------- 采集端通道 ---------- */
  imHistory: (before?: number, peer?: string) => jget<Resp<NativeHistoryPage>>('/api/im/history?limit=50' + (before ? '&before=' + before : '') + (peer ? '&peer=' + encodeURIComponent(peer) : '')),
  imFiles: (before?: number) => jget<Resp<TransferFilePage>>('/api/im/files?limit=50' + (before ? '&before=' + before : '')),
  sessionReset: () => jget<Resp<SessionResetStatus | null>>('/api/im/session-reset'),
  startSessionReset: (requestId: string, bindingVersion: number) =>
    jpost<Resp<SessionResetStatus>>('/api/im/session-reset', {
      request_id: requestId, expected_binding_version: bindingVersion, confirmed: true,
    }),
  mqConfig: () => jget<Resp<MqConfig>>('/api/im/mq-config'),
  saveMqConfig: (body: MqConfigInput) => writeJson<Resp<MqConfig>>('PUT', '/api/im/mq-config', body),
  testMqConfig: (body: MqConfigInput) => jpost<Resp<MqConnectionTest>>('/api/im/mq-config/test', body),
  upgradeStatus: (signal?: AbortSignal) => requestJson<Resp<UpgradeSyncStatus>>('/api/system/upgrade', { signal }),
  saveUpgradeSchedule: (enabled: boolean) => writeJson<Resp<NonNullable<UpgradeSyncStatus['schedule']>>>('PUT', '/api/system/upgrade/schedule', {enabled}),
  syncUpgrade: (signal?: AbortSignal) => writeJson<Resp<UpgradeSyncStatus>>('POST', '/api/system/upgrade', {}, { signal }),
  recoverUpgrade: (jobId: string, signal?: AbortSignal) => writeJson<Resp<UpgradeSyncStatus>>('POST', '/api/system/upgrade/' + encodeURIComponent(jobId) + '/recover', {}, { signal }),
  upgradeDiagnostics: (jobId: string, signal?: AbortSignal) =>
    requestJson<Resp<UpgradeDiagnostics>>('/api/system/upgrade/' + encodeURIComponent(jobId) + '/diagnostics', { signal }),
  upgradeLog: async (jobId: string, signal?: AbortSignal): Promise<{blob: Blob; filename: string}> => {
    const response = await authFetch('/api/system/upgrade/' + encodeURIComponent(jobId) + '/log', {
      signal, headers: { Accept: 'text/plain' },
    })
    if (response.headers.get('Content-Type')?.split(';')[0]?.trim().toLowerCase() !== 'text/plain')
      throw new Error('服务端未返回诊断文本，未下载')
    const blob = await response.blob()
    if (!blob.size) throw new Error('服务端返回空诊断文件，未下载')
    return { blob, filename: 'upgrade-' + jobId.replace(/[^A-Za-z0-9_-]/g, '_') + '.txt' }
  },
  imLinks: () => jget<Resp<{ active_id?: string; links: ImLink[] }> & { hints?: Record<string, string> }>('/api/im/links'),
  imTest: (id: string, accountId?: string) => jpost<Resp<ImLinkTest | undefined>>('/api/im/links/' + id + '/test', accountId ? { account_id: accountId } : {}),
  imActivate: (id: string, version?:number) => jpost<Resp<{ links: ImLink[] }>>('/api/im/links/' + id + '/activate', {expected_version:version}),
  imContacts: (refresh = false, signal?: AbortSignal) => requestJson<Resp<ImContactsPayload>>('/api/im/contacts' + (refresh ? '?refresh=1' : ''), { signal }),
  negotiationState: (signal?: AbortSignal) => requestJson<Resp<NegotiationSnapshot>>('/api/negotiation/state', { signal }),
  skipFailedAnalysis: (threadId: string, body: { analysis_id: string; through_revision: number; reason: string }) =>
    jpost<Resp<AnalysisSkipResult>>('/api/negotiation/threads/' + encodeURIComponent(threadId) + '/analysis/skip', body),
  quarantine: (state?: QuarantineState, limit = 100, signal?: AbortSignal, after?: string) =>
    requestJson<Resp<QuarantinedInbound[]> & {next?: string | null}>('/api/negotiation/quarantine?' + new URLSearchParams({ ...(state ? { state } : {}), ...(after ? {after} : {}), limit: String(limit) }), { signal }),
  resolveQuarantine: (id: string, action: 'replay' | 'discard') =>
    jpost<Resp<QuarantineResolution>>('/api/negotiation/quarantine/' + encodeURIComponent(id) + '/' + action, {}),
  negotiationCapacity: () => jget<Resp<CounterpartyCapacity>>('/api/negotiation/capacity'),
  imRfqPreview: (items: (RfqPolicy & {peer_ids:string[]})[], requestId: string) =>
    jpost<Resp<RfqPreview>>('/api/im/rfq/preview', {request_id:requestId, items}),
  imRfqSendDirect: (items: (RfqPolicy & {peer_ids:string[]})[], requestId: string) =>
    jpost<Resp<RfqSubmission>>('/api/im/rfq/send-direct', {request_id:requestId, items}),
  imRfqSend: (batchId: string, version: number, requestId: string) =>
    jpost<Resp<RfqSubmission>>('/api/im/rfq/send', {batch_id:batchId, expected_version:version, request_id:requestId}),
  imRfqStatus: (signal?: AbortSignal) => requestJson<{ ok: boolean; hint?: string; data?: { items?: { code: string; status: string; quote?: Record<string, string | number> | null }[] } }>('/api/im/rfq/status', { signal }),
  archiveSession: (id: string) => result(() => jpost<Resp<Dict>>('/api/sessions/' + encodeURIComponent(id) + '/archive', {}), {}),
  imCatalog: () => jget<Resp<CollectorCatalog>>('/api/im/catalog'),
  refreshImCatalog: () => jpost<Resp<CollectorCatalog>>('/api/im/catalog/refresh', {}),
  selectImBinding: (body: CollectorSelection) => jpost<Resp<CollectorSelectionResult>>('/api/im/binding/select', {
    workbench_id: body.workbench_id, account_uid: body.account_uid, expected_version: body.version,
  }),
  startQuoteSource: (revision:string, signal?:AbortSignal) => writeJson<Resp<QuoteSourceState>>('POST', '/api/im/quote/start', {expected_revision:revision}, { signal }),
  stopQuoteSource: (signal?:AbortSignal) => writeJson<Resp<QuoteSourceState>>('POST', '/api/im/quote/stop', {}, { signal }),
  qtSource: () => jget<Resp<QtSourceState>>('/api/im/qt-quote'),
  saveQtSource: (body:QtSourceInput) => writeJson<Resp<QtSourceState>>('PUT', '/api/im/qt-quote', body),
  startQtSource: (revision:string) => jpost<Resp<QtSourceState>>('/api/im/qt-quote/start',{expected_revision:revision}),
  stopQtSource: (revision:string) => jpost<Resp<QtSourceState>>('/api/im/qt-quote/stop',{expected_revision:revision}),
  testQtSource: (revision:string) => jpost<Resp<{ok:boolean;note:string;saved:boolean;reused?:boolean;code?:string}>>('/api/im/qt-quote/test',{expected_revision:revision}),
  quoteSource: (signal?:AbortSignal) => requestJson<Resp<QuoteSourceState>>('/api/im/quote',{signal}),
  saveQuoteSource: (body: { account: string; password: string; expected_revision:string }, signal?:AbortSignal) =>
    writeJson<Resp<QuoteSourceState>>('PUT', '/api/im/quote', body, { signal }),
  testQuoteSource: (body: { account: string; password: string; expected_revision:string }, signal?:AbortSignal) =>
    writeJson<Resp<QuoteSourceProbe | undefined>>('POST', '/api/im/quote/test', body, { signal }),
  imReceipt: (cmdId: string) => jget<{ ok: boolean; hint?: string; data: { cmd_id: string; status: string; ok: boolean; code: string; reason: string } }>('/api/im/receipts/' + encodeURIComponent(cmdId)),

  difyFlow: (stage: 'analysis'|'reply', signal?: AbortSignal) => requestJson<Resp<DifyFlowState>>('/api/dify/'+stage+'/config', {signal}),
  saveDifyFlow: (stage: 'analysis'|'reply', body: {base_url:string;app_key:string;expected_revision:string}, signal?:AbortSignal) => writeJson<Resp<DifyFlowState>>('PUT', '/api/dify/'+stage+'/config', body, { signal }),
  difyFlowDsl: async (stage:'analysis'|'reply') => {
    const response=await authFetch('/api/dify/'+stage+'/dsl')
    downloadWorkflowBlob(await response.blob(), 'xunjia-'+stage+'-0.6.0.yml')
  },
  qaWorkflow: (signal?: AbortSignal) => requestJson<Resp<QaWorkflowState>>('/api/qa/workflow', { signal }),
  qaWorkflowDsl: async () => {
    const response = await authFetch('/api/qa/workflow/dsl')
    downloadWorkflowBlob(await response.blob(), 'xunjia-qa-workflow.yml')
  },
  saveQaWorkflow: (body: QaWorkflowInput, signal?: AbortSignal) => writeJson<Resp<QaWorkflowState>>('PUT', '/api/qa/workflow', body, { signal }),
  qaSessions: (signal?: AbortSignal,before?:string) => requestJson<Resp<{items: QaSession[];has_more?:boolean;next_before?:string|null;notice?:string}>>('/api/qa/sessions'+(before?'?before='+encodeURIComponent(before):''), { signal }),
  createQaSession: (signal?: AbortSignal) => writeJson<Resp<QaSession>>('POST', '/api/qa/sessions', {}, { signal }),
  qaSession: async (sessionId: string, signal?: AbortSignal): Promise<Resp<QaSessionDetail>> => {
    const r = await requestJson<Resp<QaSessionDetail>>(`/api/qa/sessions/${encodeURIComponent(sessionId)}`, { signal })
    if (r.ok && Array.isArray(r.data?.messages)) r.data.messages = r.data.messages.map(message => ({
      ...message, result: message.result ? normalizeQaAnswer(message.result as unknown as Dict) : undefined,
    }))
    return r
  },
  qa: (question: string, signal?: AbortSignal, scope?: QaRequestScope) => result(async () => {
    const r = await writeJson<Resp<Dict>>('POST', '/api/qa', {question, ...scope}, { signal })
    return { ...r, data: normalizeQaAnswer(r.data || {}) } as Resp<QaWorkflowAnswer>
  }, { answer: '没有可用的问答结果', chart: undefined, candidates: [] } as QaWorkflowAnswer),
}

/** 链路追踪:后端消息若带 trace 用后端,缺少服务端审计证据时明确标注缺失。 */
export async function getMessageTrace(messageId: string, signal?: AbortSignal): Promise<TraceView> {
  const r = await requestJson<Resp<TraceView>>(`/api/negotiation/messages/${encodeURIComponent(messageId)}/trace`, { signal })
  return r.data
}
