import type { BondStatic } from '../lib/quoteTypes'
import type { BondRow, BondStatus } from '../lib/types'
import { numberText, optionalText, percentText, textOr, volumeWanText, yieldText, type Dict } from './fields'

function projectBond(r: Dict) {
  return {
    i: Number(r.i ?? 0),
    rowId: optionalText(r.rowId),
    qtFields: r.qt_fields && typeof r.qt_fields === 'object' && !Array.isArray(r.qt_fields)
      ? Object.fromEntries(Object.entries(r.qt_fields as Dict).filter(([, v]) => typeof v === 'string')) as Record<string,string> : undefined,
    qtStatus: optionalText(r.qt_status),
    name: textOr(r.name), code: textOr(r.code), term: textOr(r.term), val: textOr(r.val),
    dur: numberText(r.dur), coupon: typeof r.coupon === 'number' ? percentText(r.coupon) : textOr(r.coupon),
    ibv: numberText(r.ibv), ib: yieldText(r.ib), io: yieldText(r.io), iov: numberText(r.iov),
    hasActiveIntent: r.has_active_intent === true,
    intentConflicts: Array.isArray(r.intent_conflicts) ? r.intent_conflicts.filter((v): v is string => v === 'BUY' || v === 'SELL') : [],
    obs: textOr(r.obs), obv: numberText(r.obv), ob: yieldText(r.ob), oo: yieldText(r.oo), oov: numberText(r.oov), oos: textOr(r.oos),
    status: (textOr(r.status, '待询价') as BondStatus),
    tags: Array.isArray(r.tags) ? (r.tags as string[]) : [],
    isNew: !!r.isNew,
    issuer: textOr(r.issuer), issuerRating: textOr(r.issuerRating ?? r.bondRating), implied: textOr(r.implied),
    industry: textOr(r.industry), prov: textOr(r.prov), nature: textOr(r.nature),
    gLimit: typeof r.gLimit === 'number' ? volumeWanText(r.gLimit) : textOr(r.gLimit),
    ngLimit: typeof r.ngLimit === 'number' ? volumeWanText(r.ngLimit) : textOr(r.ngLimit),
    zz: textOr(r.zz),
    buyMgr: textOr(r.buyMgr), sellMgr: textOr(r.sellMgr),
    valDate: textOr(r.valDate),
    bondUniCode: r.bondUniCode != null ? String(r.bondUniCode) : undefined,
    flowId: typeof r.flowId === 'number' ? r.flowId : undefined,
    quotedAt: r.issueTime == null && r.quotedAt == null ? undefined : Number(r.issueTime ?? r.quotedAt),
    bondType: optionalText(r.bondType),
    firmness: optionalText(r.firmness),
    clearing: optionalText(r.clearing),
    scheme: optionalText(r.scheme),
  }
}
export type ProjectedBond = ReturnType<typeof projectBond>
export function normBond(r: Dict): BondRow { return projectBond(r) }
export function normBonds(arr: Dict[]): BondRow[] { return arr.map((r, i) => ({ ...normBond(r), i: r.i != null ? Number(r.i) : i })) }

/** 静态增量只映射公共主数据字段，绝不覆盖本人底价和询价状态。 */
export function applyBondStatic(row: BondRow, master: BondStatic): BondRow {
  const next: Record<string, unknown> = {...row}
  for (const [source,target] of [['sec_name','name'],['windcode','code'],['bond_type','bondType'],['residual_maturity','term'],['mod_dur','dur'],['val_date','valDate'],['issuer_rating','issuerRating'],['implied_rating','implied'],['issuer','issuer'],['nature','nature'],['industry','industry'],['prov','prov']] as const) {
    if (source in master) next[target] = textOr(master[source])
  }
  if ('coupon' in master) next.coupon = percentText(master.coupon)
  if ('tags' in master) next.tags = Array.isArray(master.tags) ? master.tags : []
  if ('val_yield' in master || 'net_price' in master) {
    const [oldYield = '—', oldPrice = '—'] = row.val.split('/')
    next.val = `${'val_yield' in master ? numberText(master.val_yield) : oldYield}/${'net_price' in master ? numberText(master.net_price) : oldPrice}`
  }
  return next as unknown as BondRow
}
