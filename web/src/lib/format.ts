/** 行情与谈价展示格式:收益率 4 位、BP 1 位,时间一律按北京时间,与浏览器时区无关。 */
export const DASH = '—'
const NUMERIC = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/

export function finiteNumber(value: unknown): number | undefined {
  if (typeof value === 'number') return Number.isFinite(value) ? value : undefined
  if (typeof value === 'string' && NUMERIC.test(value.trim())) return Number(value)
  return undefined
}

function fixed(value: unknown, digits: number, dash: string): string {
  if (value == null || value === '') return dash
  const n = finiteNumber(value)
  return n === undefined ? String(value) : n.toFixed(digits)
}

/** 非数值(如「待估值」)原样返回,空值显示破折号。 */
export function formatYield(value: unknown, dash = DASH): string { return fixed(value, 4, dash) }
export function formatBp(value: unknown, dash = DASH): string { return fixed(value, 1, dash) }
export function formatSignedBp(bp: number): string { return `${bp >= 0 ? '+' : '−'}${Math.abs(bp).toFixed(1)}` }

/** 去掉二进制浮点尾差(0.1+0.2),不补零也不截断有效位。 */
export function formatNumber(value: unknown, dash = DASH): string {
  if (value == null) return dash
  if (typeof value !== 'number' || !Number.isFinite(value)) return String(value)
  return String(Number(value.toFixed(8)))
}

export function formatVolume(value: unknown, dash = DASH): string {
  if (value == null || value === '') return dash
  const n = finiteNumber(value)
  return n === undefined ? String(value) : Number(n.toFixed(8)).toLocaleString('en-US') + ' 万'
}

export const SHANGHAI = 'Asia/Shanghai'
const partsFormatter = new Intl.DateTimeFormat('en-CA', {
  timeZone: SHANGHAI, hourCycle: 'h23',
  year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit',
})
function shanghaiParts(date: Date): Record<string, string> {
  return Object.fromEntries(partsFormatter.formatToParts(date).map(part => [part.type, part.value]))
}
export function shanghaiDate(date: Date = new Date()): string {
  const p = shanghaiParts(date)
  return `${p.year}-${p.month}-${p.day}`
}
export function shanghaiTime(date: Date = new Date()): string {
  const p = shanghaiParts(date)
  return `${p.hour}:${p.minute}:${p.second}`
}
export function shanghaiDateTime(date: Date = new Date()): string { return `${shanghaiDate(date)} ${shanghaiTime(date)}` }
/** 服务端 epoch 秒。 */
export function shanghaiTimeOfDay(epochSeconds: unknown, dash = DASH): string {
  if (epochSeconds == null) return dash
  const date = new Date(Number(epochSeconds) * 1000)
  return Number.isNaN(date.getTime()) ? dash : shanghaiTime(date)
}
/** 服务端 epoch 秒;0、空值与非有限值都视为未记录。 */
export function shanghaiStamp(epochSeconds: unknown, dash = DASH): string {
  const date = new Date(Number(epochSeconds) * 1000)
  return epochSeconds && !Number.isNaN(date.getTime()) ? shanghaiDateTime(date) : dash
}
