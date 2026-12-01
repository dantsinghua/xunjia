/** 意向询价左侧筛选。
 *  类型 / 期限 / 清算能翻成订阅组,仍交给 groups(REST 跨维度 AND,WS 换组)。
 *  关键字、价格区间、方案、报价类型、标签在已加载行上收窄。
 *  行上若带了券种 / 剩余期限 / 清算,这三项再收一次,避免订阅是超集时漏网。 */

import type { BondRow } from './types'

// 老数据允许字符串标签与尚未列举的状态；其他筛选字段沿用行情行的口径。
export interface FilterableBond extends Partial<Pick<BondRow,
  'name' | 'code' | 'issuer' | 'term' | 'val' | 'ob' | 'oo' | 'obv' | 'oov' |
  'bondType' | 'firmness' | 'clearing' | 'scheme'>> {
  status?: string
  tags?: string[] | string
}

export interface PriceBounds {
  lo: string
  hi: string
}

export type PriceMap = Record<string, PriceBounds>

export interface QuoteFilterState {
  keyword: string
  chips: Record<string, number>
  prices: PriceMap
}

const BOND_TYPES = ['国债', '政金债', '中票', '短融', 'PPN', '公司债', '企业债', 'ABS', '次级债']
/** 剩余期限档,边界与 mock/db.py TENOR_BUCKETS 对齐:左闭右开,10Y+ 含 10。 */
const TENORS: Record<string, { group: string; min: number; max: number }> = {
  '<1Y': { group: 'bond-tenor_lt1', min: 0, max: 1 },
  '1–3Y': { group: 'bond-tenor_1to3', min: 1, max: 3 },
  '3–5Y': { group: 'bond-tenor_3to5', min: 3, max: 5 },
  '5–7Y': { group: 'bond-tenor_5to7', min: 5, max: 7 },
  '7–10Y': { group: 'bond-tenor_7to10', min: 7, max: 10 },
  '10Y+': { group: 'bond-tenor_gt10', min: 10, max: Infinity },
}

export const FILTER_GROUPS: { title: string; chips: string[] }[] = [
  { title: '当前状态', chips: ['全部', '待询价', '询价中', '待回执', '发送失败', '转人工', '已报价', '还价中', '待人工确认', '已成交', '已暂停', '未成交', '已撤价', '已放弃', '待核对', '停止中'] },
  { title: '方案', chips: ['默认方案', 'Z1', 'D1', 'D3', '习情', '我的关注'] },
  { title: '报价类型', chips: ['全部', '实盘', '可部分执行', '意向价'] },
  { title: '清算', chips: ['全部', '+0', '+1', '+N'] },
  { title: '标签', chips: ['全部', '绿色债', '科创债', '公募', '私募'] },
  { title: '类型', chips: ['全部信用', ...BOND_TYPES] },
  { title: '期限', chips: ['不限', ...Object.keys(TENORS)] },
]

export const PRICE_KEYS = ['Bid', 'Ofr', 'Bid-中债', '中债-Ofr', '买量', '卖量'] as const
export const PRICE_ROWS: [string, string][] = [
  ['Bid', '%'], ['Ofr', '%'], ['Bid-中债', 'BP'], ['中债-Ofr', 'BP'], ['买量', '万'], ['卖量', '万'],
]

/** 后端订阅组筛选（server/market_filter_sql.py）认这些维度。次级债同样是 bond-type_*,能走订阅组。 */
const TYPE_GROUP = Object.fromEntries(BOND_TYPES.map(name => [name, 'bond-type_' + name]))
const CLEAR_GROUP: Record<string, string> = { '+0': 'bond-clearing_T0', '+1': 'bond-clearing_T1', '+N': 'bond-clearing_TN' }

const TAG_ALIAS: Record<string, string[]> = {
  绿色债: ['绿色债', '绿'],
  科创债: ['科创债', '科创'],
  公募: ['公募'],
  私募: ['私募'],
}

export function emptyPrices(): PriceMap {
  const out: PriceMap = {}
  for (const k of PRICE_KEYS) out[k] = { lo: '', hi: '' }
  return out
}

export function defaultFilterState(): QuoteFilterState {
  return {
    keyword: '',
    chips: Object.fromEntries(FILTER_GROUPS.map(g => [g.title, 0])),
    prices: emptyPrices(),
  }
}

/** 恢复全部 chip、关键字和价格区间。调用方再按 bond-all 重新拉。 */
export function resetFilterState(state: QuoteFilterState): void {
  state.keyword = ''
  for (const g of FILTER_GROUPS) state.chips[g.title] = 0
  for (const bounds of Object.values(state.prices)) {
    bounds.lo = ''
    bounds.hi = ''
  }
}

export function chipValue(chips: Record<string, number>, title: string): string {
  const group = FILTER_GROUPS.find(g => g.title === title)
  if (!group) return ''
  return group.chips[chips[title] ?? 0] ?? ''
}

/** 只读类型 / 期限 / 清算。方案、报价类型、标签没有对应组名。 */
export function groupsFromChips(chips: Record<string, number>): string[] {
  const groups = [
    TYPE_GROUP[chipValue(chips, '类型')],
    TENORS[chipValue(chips, '期限')]?.group,
    CLEAR_GROUP[chipValue(chips, '清算')],
  ].filter(Boolean)
  return groups.length ? groups : ['bond-all']
}

function numOf(raw: string | number | null | undefined): number | null {
  if (raw == null) return null
  const t = String(raw).replace(/[,万%\s]/g, '')
  if (!t) return null
  const n = Number(t)
  return Number.isFinite(n) ? n : null
}

function spreadBp(row: FilterableBond, side: 'ob' | 'oo'): number | null {
  const quote = numOf(row[side]), valuation = numOf((row.val || '').split('/')[0])
  if (quote == null || valuation == null) return null
  return (side === 'ob' ? quote - valuation : valuation - quote) * 100
}

function matchKeyword(row: FilterableBond, q: string): boolean {
  if (!q) return true
  return [row.name, row.code, row.issuer].some(s => (s || '').toLowerCase().includes(q))
}

function matchField(raw: string | undefined, chip: string, keepMissing = false): boolean {
  if (!chip || chip === '全部') return true
  const value = (raw || '').trim()
  return value === chip || (keepMissing && !value)
}

const tagStrings = (tags: unknown): string[] => Array.isArray(tags) ? tags.map(t => String(t).trim()).filter(Boolean) : []
function tagList(row: FilterableBond): string[] {
  const raw = row.tags
  if (typeof raw === 'string' && raw.trim().startsWith('[')) {
    try { return tagStrings(JSON.parse(raw)) } catch { return [] } // 坏 JSON 当没有标签，继续按简称匹配
  }
  return tagStrings(raw)
}

function matchTag(row: FilterableBond, chip: string): boolean {
  if (!chip || chip === '全部') return true
  const aliases = TAG_ALIAS[chip] || [chip]
  const tags = tagList(row)
  if (tags.length) return tags.some(t => aliases.includes(t))
  const name = row.name || ''
  return aliases.some(a => name.includes(a))
}

function matchTenor(row: FilterableBond, chip: string): boolean {
  const range = TENORS[chip]
  if (!range) return true
  const match = (row.term || '').match(/(\d+(?:\.\d+)?)\s*Y/i)
  if (!match) return true
  const years = Number(match[1])
  return !Number.isFinite(years) || (years >= range.min && years < range.max)
}

const priceValue: Record<typeof PRICE_KEYS[number], (row: FilterableBond) => number | null> = {
  Bid: row => numOf(row.ob),
  Ofr: row => numOf(row.oo),
  'Bid-中债': row => spreadBp(row, 'ob'),
  '中债-Ofr': row => spreadBp(row, 'oo'),
  买量: row => numOf(row.obv),
  卖量: row => numOf(row.oov),
}

export function prepareQuoteFilter(state: QuoteFilterState) {
  const keyword = state.keyword.trim().toLowerCase()
  const chips = Object.fromEntries(FILTER_GROUPS.map(g => [g.title, g.chips[state.chips[g.title] ?? 0] ?? '']))
  const prices = PRICE_KEYS.map(key => {
    const bounds = state.prices[key], lo = numOf(bounds?.lo), hi = numOf(bounds?.hi)
    return (row: FilterableBond) => {
      const value = priceValue[key](row)
      return (lo == null && hi == null) || (value != null && (lo == null || value >= lo) && (hi == null || value <= hi))
    }
  })
  return (row: FilterableBond, status?: string): boolean => {
    if (!matchKeyword(row, keyword) || !prices.every(matches => matches(row))) return false
    const scheme = chips.方案
    if (scheme && scheme !== '默认方案' && (row.scheme || '').trim() !== scheme) return false
    if (!matchField(row.firmness, chips.报价类型)) return false
    if (!matchTag(row, chips.标签)) return false
    const type = chips.类型
    if (type !== '全部信用' && !matchField(row.bondType, type, true)) return false
    if (!matchTenor(row, chips.期限)) return false
    if (!matchField(row.clearing, chips.清算, true)) return false
    const wanted = chips.当前状态
    return !wanted || wanted === '全部' || ((status ?? row.status) || '待询价') === wanted
  }
}

export function rowMatchesQuoteFilter(row: FilterableBond, state: QuoteFilterState, status: string | undefined = undefined): boolean {
  return prepareQuoteFilter(state)(row, status)
}

export function filterBondRows<T extends FilterableBond>(rows: readonly T[], state: QuoteFilterState): T[] {
  const matches = prepareQuoteFilter(state)
  return rows.filter(row => matches(row))
}
