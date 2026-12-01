import type { ChartSpec } from './types'

const finite = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v)

/**
 * 图表规格来自模型输出,不可信:非有限值置空、series 与 categories 按下标对齐,
 * 没有任何可画的数值时返回 null(显示空态),避免 Math.min([]) 得到 Infinity 或坐标出现 NaN。
 */
export function sanitizeChart(spec: ChartSpec | null | undefined): { spec: ChartSpec; series: { name: string; color?: string; data: (number | null)[] }[] } | null {
  if (!spec || typeof spec !== 'object') return null
  if (spec.type === 'scatter') {
    const points = (Array.isArray(spec.points) ? spec.points : []).filter(p => p && finite(p.x) && finite(p.y))
    return points.length ? { spec: { ...spec, points }, series: [] } : null
  }
  if (spec.type !== 'bar' && spec.type !== 'line') return null
  const categories = (Array.isArray(spec.categories) ? spec.categories : []).map(c => String(c ?? ''))
  if (!categories.length) return null
  const series = (Array.isArray(spec.series) ? spec.series : [])
    .filter(se => se && Array.isArray(se.data))
    .map(se => ({ name: String(se.name ?? ''), color: se.color, data: categories.map((_, i) => finite(se.data[i]) ? se.data[i] : null) }))
    .filter(se => se.data.some(finite))
  return series.length ? { spec: { ...spec, categories }, series } : null
}

export function finiteValues(values: (number | null)[]): number[] { return values.filter(finite) }
