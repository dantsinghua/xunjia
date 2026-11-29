import { HISTORY_RANGES, type BondDetail, type ChannelBest, type HistoryRange } from '../lib/types'
import { normBond } from './bondRows'
import { numberText, textOr, timeOfDay, type Dict } from './fields'

/* ============================ 债券详情组装 ============================ */
type CurvePoint = { t: number; y: number }

function readCurve(value: unknown, fields: Record<string, string>, clearing?: string | null) {
  const source = value && typeof value === 'object' ? value as Dict : {}
  const legacy: Record<string, string> = { max: '—', min: '—', d0: '', d1: '', d2: '' }
  const series: [string, CurvePoint[]][] = []
  for (const [target, key] of Object.entries(fields)) {
    legacy[target] = typeof source[target] === 'string' ? source[target] as string : ''
    const values = source[key]
    if (!Array.isArray(values)) continue
    const points = values.filter(v => v && typeof v === 'object'
      && (typeof v.t === 'number' || typeof v.t === 'string' && v.t.trim() !== '')
      && (typeof v.y === 'number' || typeof v.y === 'string' && v.y.trim() !== '')
      && (clearing === undefined || key === 'val' || (v.clearing ?? null) === clearing))
      .map(v => ({ t: Number(v.t), y: Number(v.y) }))
      .filter(v => Number.isFinite(v.t) && Number.isFinite(v.y))
      .sort((a, b) => a.t - b.t)
    series.push([target, points])
  }
  if (!series.length)
    for (const key of ['max', 'min', 'd0', 'd1', 'd2']) if (typeof source[key] === 'string') legacy[key] = source[key] as string
  return { legacy, series }
}

function drawCurve(data: ReturnType<typeof readCurve>, window?: { start: number; end: number }) {
  const result = { ...data.legacy }
  const series = window ? data.series.map(([key, points]) =>
    [key, points.filter(p => p.t >= window.start && p.t <= window.end)] as const) : data.series
  const all = series.flatMap(([, points]) => points)
  if (!all.length) return result
  const start = window?.start ?? Math.min(...all.map(p => p.t)), end = window?.end ?? Math.max(...all.map(p => p.t))
  let low = Math.min(...all.map(p => p.y)), high = Math.max(...all.map(p => p.y))
  if (low === high) { const pad = Math.max(Math.abs(low) * .001, .0001); low -= pad; high += pad }
  result.min = low.toFixed(4); result.max = high.toFixed(4)
  const label = (stamp: number) => new Date(stamp * 1000).toLocaleString('zh-CN', !window
    ? {timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit'}
    : {timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit'})
  result.d0 = label(start); result.d1 = label((start + end) / 2); result.d2 = label(end)
  for (const [target, values] of series) {
    if (window && values.length===1) {
      const point=values[0]
      const date=new Date((point.t+8*3600)*1000).toISOString().slice(0,10)
      result[target+'SingleLabel']=date+' · '+point.y.toFixed(4)+'%'
    }
    result[target] = values.map(p =>
    `${(start === end ? 295 : 40 + (p.t - start) / (end - start) * 510).toFixed(2)},${(140 - (p.y - low) / (high - low) * 120).toFixed(2)}`).join(' ')
  }
  return result
}

function historyCurves(value: unknown): BondDetail['histByRange'] {
  const source = value && typeof value==='object' ? value as Dict : {}
  const raw = Array.isArray(source.avg_trade) || Array.isArray(source.cnbd_val)
  const asOf = typeof source.as_of==='number' && Number.isFinite(source.as_of) ? source.as_of : Date.now()/1000
  // Calendar days in Shanghai. Month subtraction clamps the day at month end.
  const local = new Date((asOf+8*3600)*1000)
  function startOf(range:HistoryRange) {
    const year=local.getUTCFullYear(), month=local.getUTCMonth(), day=local.getUTCDate()
    if (range.endsWith('D')) return Date.UTC(year,month,day-parseInt(range)+1)/1000-8*3600
    const m=month-parseInt(range)
    const last=new Date(Date.UTC(year,m+1,0)).getUTCDate()
    return Date.UTC(year,m,Math.min(day,last)+1)/1000-8*3600
  }
  const fields = { avg: 'avg_trade', zz: 'cnbd_val' }
  const data = readCurve(raw ? {avg_trade:source.avg_trade ?? [], cnbd_val:source.cnbd_val ?? []} : source, fields)
  const empty = readCurve({}, fields)
  const curves = {} as BondDetail['histByRange']
  for (const range of HISTORY_RANGES) {
    // Legacy screen coordinates have no timestamps and can only represent the default view.
    const curve = drawCurve(raw || range === '1M' ? data : empty, {start:startOf(range), end:asOf})
    curves[range]={avg:curve.avg,zz:curve.zz,min:curve.min,max:curve.max,d0:curve.d0,d1:curve.d1,d2:curve.d2,avgSingleLabel:curve.avgSingleLabel,zzSingleLabel:curve.zzSingleLabel}
  }
  return curves
}

// 行情详情转换同时服务旧坐标与带时间戳的序列，盘中报价按当前券的清算方式筛选。
export function normalizeBondDetail(d: Dict, code: string): BondDetail {
  if (!d.bond || typeof d.bond !== 'object' || Array.isArray(d.bond)) throw new Error('缺少债券资料')
  const nb = normBond(d.bond as Dict)
  if (nb.code !== code) throw new Error('债券详情与所选券码不一致')
  const channels: ChannelBest[] = Array.isArray(d.quotes) ? (d.quotes as Dict[]).map(q => ({
    label: textOr(q.channel), bid: numberText(q.best_bid), ofr: numberText(q.best_ofr),
    bidVol: numberText(q.best_bid_vol), ofrVol: numberText(q.best_ofr_vol), bidSide: textOr(q.best_bid_side), ofrSide: textOr(q.best_ofr_side),
  })) : []
  const histByRange = historyCurves(d.hist)
  const intra = drawCurve(readCurve(d.intra, {bid: 'bid', ofr: 'ofr', zz: 'val'}, nb.clearing ?? null))
  intra.clearing = nb.clearing || '清算未知'
  return {
    bond: nb, channels,
    instructions: Array.isArray(d.instructions) ? (d.instructions as Dict[]).map(item => {
      const boundary = item.boundary && typeof item.boundary === 'object' ? item.boundary as Dict : {}
      return { groupId: textOr(item.group_id), side: textOr(item.our_side), volume: numberText(item.target_volume),
        opening: numberText(item.opening_yield_pct), limit: numberText(boundary.value), limitKind: textOr(boundary.kind),
        status: textOr(item.status), tradeDay: textOr(item.trade_day) }
    }) : [],
    trades: Array.isArray(d.trades) ? (d.trades as Dict[]).slice(0,50).map(t => ({
      t: t.time != null ? timeOfDay(t.time) : textOr(t.t), ch: textOr(t.channel ?? t.ch),
      dir: textOr(t.mark ?? t.dir), p: numberText(t.yield ?? t.p), v: numberText(t.vol_wan ?? t.v),
    })) : [],
    tradesTotalToday: typeof d.trades_total_today==='number' && Number.isSafeInteger(d.trades_total_today) && d.trades_total_today>=0 ? d.trades_total_today : null,
    hist:histByRange['1M'], histByRange,
    intra: { bid:'', ofr:'', zz:'', max:'—', min:'—', ...intra },
    modalCps: [],
  }
}
