import { formatNumber, formatVolume, formatYield, shanghaiTimeOfDay } from '../lib/format'
export type Dict = Record<string, unknown>
export type Resp<T> = { ok: boolean; data: T; hint?: string; revision?:number; retryable?: false }

/* ============================ normalize 工具 ============================ */
export const textOr = (v: unknown, dash = '—'): string => (v == null || v === '' ? dash : String(v))
/** 筛选字段:空和占位符不当成已填,避免「—」被当成报价类型。 */
export const optionalText = (v: unknown): string | undefined => {
  if (v == null || v === '') return undefined
  const t = String(v).trim()
  return t && t !== '—' ? t : undefined
}
export const numberText = (v: unknown): string => formatNumber(v)
/** 收益率统一 4 位小数(与推送路径 applyDelta 一致,否则同一列 REST 行与推送行位数不同)。数值字符串同样补齐。 */
export const yieldText = (v: unknown): string => (v == null ? '—' : formatYield(v))
export function volumeWanText(v: unknown): string { return formatVolume(v) }
export function percentText(v: unknown): string { if (v == null) return '—'; return Number(v).toFixed(2) + '%' }
export function timeOfDay(epoch: unknown): string { return shanghaiTimeOfDay(epoch) }
export function spreadBpText(v: unknown): string { if (v == null) return '—'; const n = Number(v); return `${n >= 0 ? '+' : ''}${n.toFixed(1)}bp` }
