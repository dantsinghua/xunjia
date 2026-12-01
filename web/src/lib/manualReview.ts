/** 人工处理入口的判定与文案:升级诊断权限、会话清空终态、分析死信、入站隔离、提交拒绝码与链路证据。 */
import type { AnalysisDeadLetter, NegotiationThread, QuarantinedInbound, SessionResetStatus, UpgradeSyncStatus } from '../api/contracts'
import type { TraceView } from './types'
import type { ConfirmOptions } from './uiGuards'

/** 旧后端缺 can_operate 时按操作员处理;通道配置不可读时服务端按任务提交人裁决,入口保留。 */
export function upgradeDiagnosticsVisible(state: Pick<UpgradeSyncStatus, 'can_operate' | 'config_error'> | null | undefined): boolean {
  return state?.can_operate !== false || !!state?.config_error
}

export const SESSION_RESET_LABELS: Record<SessionResetStatus['state'], string> = {
  requested: '已提交，等待采集端建立新会话版本',
  waiting_native: '等待采集端结束在途操作并返回实际进度',
  local_applied: '工作台已应用，等待采集端最终确认',
  complete: '双端会话已清空并完成同步',
  blocked: '同步未完成，请查看原因后重试',
  superseded: '已被新绑定取代：采集端或账号绑定已变化，本次清空不再执行',
}
const RESET_TERMINAL: readonly string[] = ['complete', 'superseded']
/** 终态不再轮询;终态与 blocked 允许重新发起。 */
export function sessionResetSettled(state: string | undefined): boolean { return !!state && RESET_TERMINAL.includes(state) }
export function sessionResetPending(state: string | undefined): boolean { return !!state && !sessionResetSettled(state) && state !== 'blocked' }

export function deadLetterRange(dead: Pick<AnalysisDeadLetter, 'from_revision' | 'through_revision'>): string {
  return dead.through_revision > dead.from_revision + 1 ? `第 ${dead.from_revision + 1}–${dead.through_revision} 条入站` : `第 ${dead.through_revision} 条入站`
}
export function deadLetterThreads(threads: readonly NegotiationThread[] | undefined): (NegotiationThread & { analysis_dead_letter: AnalysisDeadLetter })[] {
  return (threads || []).filter((t): t is NegotiationThread & { analysis_dead_letter: AnalysisDeadLetter } =>
    !!t.analysis_dead_letter && typeof t.analysis_dead_letter.analysis_id === 'string')
}
export const SKIP_REASON_MAX = 1000
export function skipReasonError(reason: string): string {
  if (!reason.trim()) return '请填写跳过原因'
  if (reason.length > SKIP_REASON_MAX) return `原因不超过 ${SKIP_REASON_MAX} 字`
  return reason.includes('\0') ? '原因含非法字符' : ''
}
export function skipAnalysisConfirm(peer: string, dead: AnalysisDeadLetter): ConfirmOptions {
  return {
    title: '跳过此批解析', okText: '确认跳过', danger: true,
    content: `将把与「${peer}」${deadLetterRange(dead)}标记为已读并继续后续解析。这批原文不会生成报价或价量事实，也不会重发或回复对手；原文与审计记录保留。`,
  }
}

export const QUARANTINE_LABELS: Record<string, string> = {
  QUARANTINED: '已隔离，待人工处理', WAITING_TARGET: '暂存，等待被修订或撤回的原消息到达', REPLAYED: '已重放入库', DISCARDED: '已丢弃',
}
export function quarantineActionable(item: Pick<QuarantinedInbound, 'state'>): boolean {
  return item.state === 'QUARANTINED' || item.state === 'WAITING_TARGET'
}
export function quarantineConfirm(action: 'replay' | 'discard', item: Pick<QuarantinedInbound, 'quarantine_id' | 'peer_uid'>): ConfirmOptions {
  const who = item.peer_uid ? `来自「${item.peer_uid}」的` : ''
  return action === 'replay'
    ? { title: '重放隔离入站', okText: '确认重放', content: `将通过原采集账号重新处理${who}这条入站（${item.quarantine_id}），按正常流程入库与解析；重复消息由服务端去重。` }
    : { title: '丢弃隔离入站', okText: '确认丢弃', danger: true, content: `将丢弃${who}这条入站（${item.quarantine_id}），不再入库或解析；隔离记录与审计保留，丢弃后不能重放。` }
}

const ERROR_CODES: Record<string, string> = {
  ANALYSIS_NOT_FAILED_REVIEW: '该批解析已不在待人工状态（可能已处理或有新进展），请刷新后再操作；未修改任何数据',
  QUARANTINE_NOT_REPLAYABLE: '该条入站已处理或不可重放，请刷新列表',
  QUARANTINE_SOURCE_COLLECTOR_UNAVAILABLE: '原采集账号当前未接入，暂不能重放；请先恢复该采集端',
  OPENING_YIELD_TICK: '初始收益率须为 0.01 精度（最多两位小数），请修改后重新提交；本次未提交',
  ACCOUNT_CONTEXT_CHANGED: '提交时采集账号或配置已变化，本次未提交；请刷新账号状态，重新核对收件人与价格后再提交',
  TOOL_RATE_LIMITED: '请求过于频繁，请稍后重试',
  TOOL_REQUEST_TOO_LARGE: '请求内容过大，请缩小范围后重试',
}
/** 已知拒绝码换成可操作的提示,其余沿用服务端 hint。 */
export function reviewErrorText(error: unknown, fallback: string): string {
  const source = error && typeof error === 'object' ? error as { code?: unknown; hint?: unknown; message?: unknown; bond_code?: unknown } : {}
  const text = typeof source.hint === 'string' && source.hint ? source.hint : typeof source.message === 'string' && source.message ? source.message : ''
  const code = typeof source.code === 'string' ? source.code : /^([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)/.exec(text)?.[1]
  const known = code ? ERROR_CODES[code] : undefined
  if (!known) return text || fallback
  return typeof source.bond_code === 'string' && source.bond_code ? `${source.bond_code}：${known}` : known
}

/** 与服务端一致:按数值判断 0.01 精度,末尾补零不算多余位数。 */
export function yieldTickValid(text: string): boolean {
  const match = /^-?\d+(?:\.(\d*))?$/.exec(text.trim())
  return !!match && (match[1] ?? '').replace(/0+$/, '').length <= 2
}

const COMMAND_REASONS: Record<string, string> = {
  REPLY_RETRY_EXHAUSTED: '回复生成多次失败，已暂停该对手本券的自动发送并取消待发指令，请人工处理',
  PENDING_TIMEOUT: '等待采集端回执超时，结果未知；不会自动重发，请核对未决指令',
}
export function commandReasonText(reason: string | undefined): string { return reason ? COMMAND_REASONS[reason] || reason : '' }

type TraceStep = TraceView['steps'][number]
/** 链路节点的人工处理说明;服务端只给状态码,这里补上该做什么。 */
export function traceStepNote(step: Pick<TraceStep, 'title' | 'desc' | 'chips'>): string {
  const chip = (k: string) => step.chips?.find(c => c.k === k)?.v || ''
  const failedReview = /状态：FAILED_REVIEW\b/.test(step.desc)
  if (failedReview && (step.title === '回复任务' || step.title === '决策记录'))
    return '回复生成重试已用尽（REPLY_RETRY_EXHAUSTED），已暂停该对手本券的自动发送；请人工核对后在监控页「恢复本券」交回机器人。'
  if (failedReview && step.title === '分析记录') return '解析重试已用尽，线程后续解析被阻塞；请在监控页「人工处理」中核对原文后跳过此批。'
  if (/状态：SKIPPED\b/.test(step.desc)) return '此批解析已由人工跳过，未生成报价或价量事实。'
  if (step.title === '发送回执' && chip('evidence') === 'PENDING_TIMEOUT')
    return '等待采集端回执超时，结果转为未知；不会自动重发，请在「核对未决指令」中按原生记录人工核对。'
  return ''
}
