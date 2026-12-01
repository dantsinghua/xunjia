import { computed, reactive, ref } from 'vue'
import { formatBp, formatYield } from './format'

export type FloorKind = 'bp' | 'yield'
const NUMERIC = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/

/** 已保存底价(服务端为准)与浮条上的待提交编辑。 */
export function useFloorEditor() {
  const floorMode = ref<FloorKind>('bp')
  const yieldText = ref('')
  const bpAdj = ref(2)
  const floorKind = reactive<Record<string, FloorKind>>({})
  const floorValue = reactive<Record<string, number>>({})
  const savedFloors = computed(() => Object.fromEntries(Object.keys(floorValue).map(code => [code, { kind: floorKind[code], value: floorValue[code] }])))
  const floorLabels = computed(() => {
    const out: Record<string, string> = {}
    for (const code of Object.keys(floorValue)) {
      const value = floorValue[code]
      if (value == null || Number.isNaN(value)) continue
      out[code] = floorKind[code] === 'yield' ? `绝对收益 ${formatYield(value)}` : `估值${value >= 0 ? '+' : ''}${formatBp(value)}BP`
    }
    return out
  })
  function clearFloors() {
    for (const code of Object.keys(floorValue)) delete floorValue[code]
    for (const code of Object.keys(floorKind)) delete floorKind[code]
  }
  /** 替换为服务端快照;返回数值无效、未采用的券。 */
  function replaceFloors(items: { code: string; kind: string; value: unknown }[]): string[] {
    clearFloors()
    const invalid: string[] = []
    for (const item of items) {
      const raw = item.value
      const value = typeof raw === 'number' || (typeof raw === 'string' && NUMERIC.test(raw.trim())) ? Number(raw) : NaN
      if (!Number.isFinite(value) || (item.kind !== 'bp' && item.kind !== 'yield')) { invalid.push(item.code); continue }
      floorKind[item.code] = item.kind; floorValue[item.code] = value
    }
    return invalid
  }
  return { floorMode, yieldText, bpAdj, floorKind, floorValue, savedFloors, floorLabels, clearFloors, replaceFloors }
}
