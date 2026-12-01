import { computed, reactive, ref, type Ref } from 'vue'

/* 选择模型:几十万行下「全选」不能去写 N 个键。
   用 selectAll 标志 + 例外集:全选 O(1),取消某行只是往例外集加一个 code。
   全选计数以服务端命中数 total 为准,与本页可见行数无关。 */
export function useQuoteSelection(total: Ref<number>) {
  const selectAll = ref(false)
  // selectAll=false 时:被选中的；selectAll=true 时:被排除的。
  const selectionOverrides = reactive(new Set<string>())
  function isPicked(code: string) { return selectAll.value !== selectionOverrides.has(code) }
  /** 选中数:全选时是"当前筛选命中数 − 例外",不枚举 */
  const checkedCount = computed(() => selectAll.value ? Math.max(0, total.value - selectionOverrides.size) : selectionOverrides.size)
  const hasChecked = computed(() => checkedCount.value > 0)
  const allChecked = computed(() => selectAll.value && selectionOverrides.size === 0)
  function toggle(code: string) {
    if (!selectionOverrides.delete(code)) selectionOverrides.add(code)
  }
  function resetSelection(all: boolean) {
    selectAll.value = all
    selectionOverrides.clear()
  }
  /** O(1):不遍历任何行 */
  function toggleAll() { resetSelection(!allChecked.value) }
  function clearSel() { resetSelection(false) }
  return { selectAll, selectionOverrides, isPicked, checkedCount, hasChecked, allChecked, toggle, toggleAll, clearSel, resetSelection }
}
