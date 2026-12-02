import type { BondStatus, ChatMsg, ChatRole, Counterparty, CpBond, DetailRow, GroupSummary, NegotiationQuote, TraceView } from '../lib/types'
import { numberText, optionalText, spreadBpText, textOr, timeOfDay, type Dict } from './fields'

export function emptySummary(): ReturnType<typeof normSummary> {
  return {
    botStatus: '未知',
    stats: [
      { k: '活跃对话', v: '0', d: '个' },
      { k: '今日询价', v: '0', d: '笔' },
      { k: '已获报价', v: '0', d: '' },
      { k: '平均回复', v: '0s', d: '' },
      { k: '转人工', v: '0', d: '' },
    ],
  }
}

const STAGE_STEP: Record<string, number> = { 待询价: 0, 询价中: 1, 还价中: 1, 已报价: 1, 挂起: 1, 已暂停: 0, 转人工: 2, 待人工确认: 2, 已成交: 2 }

function projectCpBond(b: Dict) {
  const stage = textOr(b.stage ?? b.quote ?? b.phase ?? b.state, '—')
  return {
    sessionId: optionalText(b.session_id),
    groupId:optionalText(b.group_id),revision:typeof b.revision==='number'?b.revision:undefined,
    groupRevision:typeof b.group_revision==='number'?b.group_revision:undefined,
    analysisPending:b.analysis_pending===true,sendAllowed:b.send_allowed==null?undefined:!!b.send_allowed,
    groupSendAllowed:b.group_send_allowed==null?undefined:!!b.group_send_allowed,
    memberSendAllowed:typeof b.member_send_allowed==='boolean'?b.member_send_allowed:undefined,groupState:optionalText(b.state),
    pendingCommandId:optionalText(b.pending_command_id),commandState:optionalText(b.command_state),responseState:optionalText(b.response_state),
    tradeDay:optionalText(b.trade_day),needsReview:!!b.needs_review,
    quotes:b.quotes && typeof b.quotes==='object'?b.quotes as {bid:NegotiationQuote;ofr:NegotiationQuote}:undefined,
    summary:b.summary && typeof b.summary==='object'?b.summary as GroupSummary:undefined,
    trade: { own_side:textOr(b.own_side), peer_quote:textOr(b.peer_quote), own_limit:textOr(b.own_limit), gap_bp:textOr(b.gap_bp), peer_volume_wan:textOr(b.peer_volume_wan), quote_at:textOr(b.quote_at), freshness:textOr(b.freshness), phase:textOr(b.phase) },
    name: textOr(b.name), code: textOr(b.code, ''), quote: (textOr(b.quote ?? b.stage, '待询价') as BondStatus), stage,
    step: STAGE_STEP[stage] ?? 0,
    spread: b.spread != null ? textOr(b.spread) : spreadBpText(b.spread_bp),
    updated: b.updated != null && typeof b.updated !== 'number' ? textOr(b.updated) : timeOfDay(b.updated),
    ours: b.ours != null ? textOr(b.ours) : numberText(b.my_yield),
    theirs: b.theirs != null ? textOr(b.theirs) : numberText(b.peer_yield),
    room: textOr(b.room),
    used: b.used != null && b.used !== '' && Number.isFinite(Number(b.used)) ? Number(b.used) : null,
  }
}
export type ProjectedCpBond = ReturnType<typeof projectCpBond>

export function normCp(r: Dict): Counterparty {
  const bonds: CpBond[] = Array.isArray(r.bonds) ? (r.bonds as Dict[]).map(projectCpBond) : []
  const org = r.org != null ? textOr(r.org) : `${textOr(r.channel, 'QT')} · ${r.is_broker ? '经纪商' : '交易对手'}`
  return {
    id: textOr(r.id ?? r.cp_id),
    threadId:optionalText(r.thread_id),
    name: textOr(r.name), org,
    username: textOr(r.username),
    hist: Array.isArray(r.hist) ? (r.hist as string[]) : [],
    avgSpread: textOr(r.avgSpread), avgReply: textOr(r.avgReply), winRate: textOr(r.winRate), pref: textOr(r.pref), termPref: textOr(r.termPref),
    bonds,
  }
}

function chatContexts(m: Dict): ChatMsg['contexts'] {
  if (!Array.isArray(m.contexts)) return undefined
  return (m.contexts as Dict[])
    .map(c => ({ code: textOr(c.code,''), name: textOr(c.name,''), memberId:optionalText(c.member_id),relation:optionalText(c.relation) }))
    .filter(c => c.name || c.code)
}

export function normChat(data: unknown): ChatMsg[] {
  // 后端形状 { cp, bonds:[{windcode,name}], messages:[{role,text,tag,time,bond(windcode)}] };
  // 此分页对象携带同一批次的消息、水位和所属券。
  const roleOf = (m: Dict): ChatRole => {
    if (['human','bot','sys','cp','peer','self'].includes(String(m.role))) return m.role as ChatRole
    const direction = String(m.dir ?? m.direction ?? '')
    return ['out','outgoing'].includes(direction) ? 'self' : ['in','incoming'].includes(direction) ? 'cp' : 'unknown'
  }
  function message(m: Dict, bondNames?: Record<string, string>, pageRevision?: unknown): ChatMsg {
    const bond = textOr(m.bond, '')
    const role = roleOf(m)
    const revision = m.projection_revision ?? pageRevision
    return {
      revision:typeof revision==='number'?revision:typeof m.revision==='number'?m.revision:undefined,
      ingestRevision:typeof m.revision==='number'?m.revision:undefined,
      analysisState:optionalText(m.analysis_state),occurredAt:typeof m.time==='number'?m.time:undefined,
      receivedAt:typeof m.received_at==='number'?m.received_at:undefined,kind:optionalText(m.kind),targetId:optionalText(m.target_id),
      role,
      text: textOr(m.text, ''),
      tag: textOr(m.tag, role === 'self' ? '本方' : role === 'unknown' ? '来源未标明' : ''),
      time: typeof m.time === 'number' ? timeOfDay(m.time) : textOr(m.time, ''),
      bond,
      bond_name: textOr(m.bond_name, bondNames?.[bond] || ''),
      bond_state: textOr(m.bond_state, ''),
      contexts: chatContexts(m),
      id: optionalText(m.id ?? m.message_id), cmd_id: optionalText(m.cmd_id),
      trace: m.trace && typeof m.trace === 'object' && !Array.isArray(m.trace) ? m.trace as unknown as TraceView : undefined,
    }
  }
  if (!data || typeof data !== 'object' || Array.isArray(data) || !('messages' in data) || !Array.isArray(data.messages))
    throw new Error('无效的聊天分页响应')
  const d = data as Dict
  const code2name: Record<string, string> = {}
  if (Array.isArray(d.bonds)) (d.bonds as Dict[]).forEach(b => { code2name[textOr(b.windcode ?? b.code)] = textOr(b.name) })
  return (data.messages as Dict[]).map(m => message(m, code2name, d.revision))
}

export function normSummary(d: Dict): { botStatus: string; botEnabled?: boolean; sendingHint?: string; stats: { k: string; v: string; d: string }[] } {
  const bot = (d.bot as Dict) || {}
  const stats = Array.isArray(d.stats) ? (d.stats as Dict[]).map(x => {
    const unit = textOr(x.unit, ''), val = x.value
    const v = unit === '秒' ? `${val}s` : String(val ?? '—')
    return { k: textOr(x.label ?? x.k), v, d: textOr(x.sub ?? x.d, unit && unit !== '秒' ? unit : '') }
  }) : []
  const sending = d.sending as Dict | undefined
  const sendingHint = sending?.ready === false && typeof sending.hint === 'string' ? sending.hint : ''
  return { botStatus: textOr(bot.status ?? d.botStatus, '未知'), ...(typeof bot.enabled === 'boolean' ? {botEnabled:bot.enabled}:{}), ...(sendingHint ? {sendingHint}:{}), stats }
}

export function normDetailRows(arr: Dict[]): DetailRow[] {
  return arr.map(r => {
    if (r.term != null && r.trader != null && r.date != null) return r as unknown as DetailRow // 已是前端形状
    const rawDir = textOr(r.dir ?? r.my_direction, ''); const dir = rawDir === 'SELL' || rawDir.includes('卖') ? '卖出' : rawDir === 'BUY' || rawDir.includes('买') ? '买入' : '—'
    return {
      date: textOr(r.date), name: textOr(r.name), code: textOr(r.code ?? r.windcode), term: textOr(r.term ?? r.residual),
      dir, val: numberText(r.val ?? r.cnbd_val), theirs: numberText(r.theirs ?? r.peer_final_yield), theirVol: numberText(r.theirVol ?? r.peer_vol_wan),
      ours: numberText(r.ours ?? r.my_floor), ourVol: numberText(r.ourVol ?? r.my_vol_wan),
      spread: r.spread != null ? textOr(r.spread) : spreadBpText(r.spread_to_floor_bp),
      trader: textOr(r.trader), pm: textOr(r.pm ?? r.pm_name), st: textOr(r.st ?? r.state, '询价中'),
    }
  })
}


export function traceOf(m: ChatMsg & { idx: number; cp: string; trace?: TraceView }): TraceView {
  return m.trace && !Array.isArray(m.trace) ? m.trace : { id: m.id || '—', text:m.text, status:'无审计记录', summary:'服务端尚未提供此消息的审计证据', dirLabel:['human','bot','self'].includes(m.role) ? '发送' : ['cp','peer'].includes(m.role) ? '接收' : '未提供', steps:[], meta:[] }
}
