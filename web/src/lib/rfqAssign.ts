import type { BondRow } from './types'
// 带扩展名:tests/rfqLimit.test.ts 用 node 原生 strip-types 直接加载本文件。
import { shanghaiDateTime } from './format.ts'
/** 开始询价的两行正文。与 imlink/rfq_assign.py 同一套空字段和换行规则。 */

export const RFQ_MERGED_LIMIT = 1500
export const RFQ_MERGED_LIMIT_HINT = '拼合后超过 1500 字，没有发送'

// 详情与悬浮卡都按本方买、卖顺序展示；市场量和内部指令量来自不同字段。
export const RFQ_SIDES = [
  { order: 'BUY', label: '买', quote: 'bid', title: 'Bid', color: 'red', manager: 'buyMgr', intent: 'ib', volume: 'ibv', marketVolume: 'bidVol', marketSide: 'bidSide' },
  { order: 'SELL', label: '卖', quote: 'ofr', title: 'Ofr', color: 'green', manager: 'sellMgr', intent: 'io', volume: 'iov', marketVolume: 'ofrVol', marketSide: 'ofrSide' },
] as const

const restartableRfqStatuses = new Set(['待询价', '已放弃', '已撤价', '未成交', '已成交'])

// 新询价还须满足各入口的约束，包括有效意向以及对手是否仍在询价。
export function canStartRfqFromStatus(status: string): boolean {
  return restartableRfqStatuses.has(status)
}

const BLANK = new Set(['', '--', '—', '–', '-'])

export function quoteFieldText(value: string | undefined): string {
  const text = (value || '').trim()
  return BLANK.has(text) ? '' : text
}

export function quoteBroker(value: string | undefined): string {
  return quoteFieldText(value).replace(/^经纪商/, '').trim()
}

export function quoteFields(bond: BondRow) {
  const ofr = quoteFieldText(bond.oo)
  const bid = quoteFieldText(bond.ob)
  const side = ofr ? 'ofr' : (bid ? 'bid' : '')
  const place = bond.tags?.includes('私募') ? '私募' : (bond.tags?.includes('公募') ? '公募' : '')
  const val = quoteFieldText(bond.val).split('/')[0]?.trim() || ''
  return {
    price: side === 'bid' ? bid : ofr,
    side,
    tenor: quoteFieldText(bond.term),
    name: quoteFieldText(bond.name),
    placement: place,
    bid,
    ofr,
    bid_vol: quoteFieldText(bond.obv),
    ofr_vol: quoteFieldText(bond.oov),
    coupon: quoteFieldText(bond.coupon),
    issuer_rating: quoteFieldText(bond.issuerRating),
    bond_rating: '',
    cnbd: val,
    balance: '',
    maturity: '',
    broker: quoteBroker(side === 'bid' ? bond.obs : bond.oos),
    quoted_at: bond.quotedAt ? shanghaiDateTime(new Date(bond.quotedAt)) : '',
  }
}

export interface RfqFields extends ReturnType<typeof quoteFields> {}

export function dash(value: unknown): string {
  const text = String(value ?? '').trim()
  if (BLANK.has(text)) return '--'
  return text
}

export function money2(value: unknown): string {
  const text = dash(value)
  if (text === '--') return text
  const number = Number(String(value ?? '').replace(/,/g, ''))
  if (!Number.isFinite(number)) return text
  return number.toFixed(2)
}

export function renderQuote(code: string, fields: Partial<RfqFields> | null | undefined): string {
  const src = fields || {}
  const line1 = `${money2(src.price)}*${dash(src.side)}`
  const parts = [
    dash(src.tenor),
    dash(code),
    dash(src.name),
    dash(src.placement),
    `${money2(src.bid)}/${money2(src.ofr)}`,
    `${dash(src.bid_vol)}/${dash(src.ofr_vol)}(*)`,
    `票面${dash(src.coupon)}`,
    `${dash(src.issuer_rating)}/${dash(src.bond_rating)}`,
    `中债${money2(src.cnbd)}`,
    `余额${dash(src.balance)}`,
    `到期日${dash(src.maturity)}`,
    dash(src.broker),
    dash(src.quoted_at),
  ]
  return `${line1}\n${parts.join('  ')}`
}

export interface RfqItem {
  code: string
  fields: Partial<RfqFields>
  uins: string[]
}

function groupByRecipient<T extends { uins: string[] }, Value>(items: T[], valueOf: (item: T) => Value) {
  const groups = new Map<string, Value[]>()
  for (const item of items) {
    const value = valueOf(item)
    const seen = new Set<string>()
    for (const raw of item.uins || []) {
      const uin = String(raw ?? '').trim()
      if (!uin || seen.has(uin)) continue
      seen.add(uin)
      const entries = groups.get(uin)
      if (entries) entries.push(value)
      else groups.set(uin, [value])
    }
  }
  return groups
}

/** 同一 uin 只留一批，多只债的正文用换行接起来。uin 顺序按第一次出现。 */
export function mergeByUin(items: RfqItem[]): { uin: string; text: string; codes: string[] }[] {
  const groups = groupByRecipient(items, item => ({ text: renderQuote(item.code, item.fields), code: item.code }))
  return Array.from(groups, ([uin, entries]) => ({
    uin, text: entries.map(entry => entry.text).join('\n'), codes: [...new Set(entries.map(entry => entry.code))],
  }))
}

/** 按将要发出的原文拼合同一收件人。超过 1500 字返回错误文案，调用方不得发送。 */
export function mergedOverLimit(items: { code: string; text: string; uins: string[] }[]): string | null {
  for (const texts of groupByRecipient(items, item => String(item.text ?? '')).values()) {
    if ([...texts.join('\n')].length > RFQ_MERGED_LIMIT) return RFQ_MERGED_LIMIT_HINT
  }
  return null
}
/** Bounds round inward on the 0.01 tick; suggested openings round to the nearest tick. */
export function yieldAfterBp(valuation:string,bp:string,side?:'BUY'|'SELL'):string {
  const parse=(text:string)=>{
    if(!/^-?\d+(?:\.\d+)?$/.test(text))throw new Error('估值和BP须是十进制数字')
    const negative=text.startsWith('-'),[integer,fraction='']=text.replace(/^-/,'').split('.')
    return {value:BigInt(integer+fraction)*(negative?-1n:1n),scale:fraction.length}
  }
  const a=parse(valuation),b=parse(bp),scale=Math.max(a.scale,b.scale+2,2)
  const value=a.value*10n**BigInt(scale-a.scale)+b.value*10n**BigInt(scale-b.scale-2)
  const divisor=10n**BigInt(scale-2),absolute=value<0n?-value:value
  const remainder=absolute%divisor
  const roundAway = side ? remainder!==0n && (side==='BUY')===(value>0n) : remainder*2n>=divisor
  const cents=absolute/divisor+(roundAway?1n:0n)
  return `${value<0n&&cents>0n?'-':''}${cents/100n}.${String(cents%100n).padStart(2,'0')}`
}
