import type { ChartSpec } from '../lib/types'
import type { QaWorkflowAnswer } from './contracts'
import { optionalText, textOr, type Dict } from './fields'

function normChart(c: Dict | undefined): ChartSpec | undefined {
  if (!c) return undefined
  const COLORS = ['#B01C24', '#C68D58', '#1E5FB4', '#1F6B3E', '#8F6412']
  const type = textOr(c.type, 'bar') as ChartSpec['type']
  const data = (c.data as Dict) || {}
  // 不把缺失值交给SVG算术转换为0；仅展示所有系列均有实数的类别。
  if (Array.isArray(c.categories) && Array.isArray(c.series)) {
    const chart = c as unknown as ChartSpec
    const series = chart.series!
    if (!series.length || series.some(se => !Array.isArray(se.data))) return undefined
    const indices = chart.categories!.map((_, i) => i).filter(i => series.every(se => typeof se.data[i] === 'number' && Number.isFinite(se.data[i])))
    if (!indices.length) return undefined
    return { ...chart, categories:indices.map(i => chart.categories![i]), series:series.map(se => ({...se, data:indices.map(i => se.data[i]!)})) }
  }
  if (Array.isArray(c.points)) return c as unknown as ChartSpec
  if (Array.isArray(data.points)) return { type: 'scatter', title: textOr(c.title, ''), xLabel: textOr(c.xLabel, ''), yLabel: textOr(c.yLabel, ''), points: data.points as ChartSpec['points'] }
  const series = Array.isArray(data.series) ? (data.series as Dict[]).map((se, i) => ({ name: textOr(se.name, `系列${i + 1}`), color: COLORS[i % COLORS.length], data: (se.values ?? se.data ?? []) as number[] })) : []
  return { type, title: textOr(c.title, ''), xLabel: textOr(c.xLabel, ''), yLabel: textOr(c.yLabel, ''), categories: (data.labels ?? c.categories ?? []) as string[], series }
}

export function normalizeQaAnswer(d: Dict): QaWorkflowAnswer {
  return { answer: textOr(d.answer, ''), chart: normChart(d.chart as Dict | undefined),
    session_id: optionalText(d.session_id), workflow_enabled: d.workflow_enabled === true, action: optionalText(d.action),
    requires_selection: d.requires_selection === true, as_of: optionalText(d.as_of), notice: optionalText(d.notice),
    candidates: Array.isArray(d.candidates) ? (d.candidates as Dict[])
      .filter(item => item && typeof item === 'object' && typeof item.code === 'string' && typeof item.name === 'string')
      .map(item => ({code: String(item.code), name: String(item.name), current_day: item.current_day === true})) : [],
  }
}
