import { computed, ref, watch, type Ref } from 'vue'
import type { BondRow } from './types'

/* ---------------- 虚拟滚动 ----------------
 * 只渲染视口 ±OVERSCAN 行,DOM 与总行数脱钩:几十万行时渲染的仍是 ~40 行。
 * 行是 nowrap 单行等高,所以固定行高 + 上下占位行即可,表格结构不破坏,
 * sticky 表头/左右列照常工作。 */
export function useQuoteViewport<T extends BondRow>(scroller: Ref<HTMLElement | null>, qt: () => boolean, rows: () => T[]) {
  const qtRowHeight = ref(48)
  const rowHeight = computed(() => qt() ? qtRowHeight.value : 42)
  const overscan = 10
  const scrollTop = ref(0), viewH = ref(800)
  const winStart = computed(() => Math.max(0, Math.floor(scrollTop.value / rowHeight.value) - overscan))
  const winEnd = computed(() => Math.min(rows().length, Math.ceil((scrollTop.value + viewH.value) / rowHeight.value) + overscan))
  const visRows = computed(() => rows().slice(winStart.value, winEnd.value))
  const padTop = computed(() => winStart.value * rowHeight.value)
  const padBottom = computed(() => Math.max(0, (rows().length - winEnd.value) * rowHeight.value))
  const padTopStyle = computed(() => ({ height: padTop.value + 'px' }))
  const padBotStyle = computed(() => ({ height: padBottom.value + 'px' }))

  function firstQtRow(el: HTMLElement) {
    return qt() ? el.querySelector?.<HTMLTableRowElement>('tr[data-row-id]') : null
  }
  function measureRow(row: HTMLElement | null | undefined) {
    const height = row?.getBoundingClientRect().height
    if (height && height > 0) qtRowHeight.value = height
  }
  function syncViewport() {
    const el = scroller.value
    if (!el) return
    measureRow(firstQtRow(el))
    scrollTop.value = el.scrollTop
    viewH.value = el.clientHeight
  }

  // 容器在没有 scroll 事件时也会变高。QT 首条实物行在异步取数后才挂载，
  // 换页或切换通道后重选测量对象；尺寸回调只同步几何，不覆盖在途的补头锚点。
  const firstQtId = () => {
    const row = scroller.value && qt() ? visRows.value[0] : undefined
    return row?.rowId ?? row?.code
  }
  watch([scroller, qt, firstQtId], ([el], _, onCleanup) => {
    if (!el) return
    const row = firstQtRow(el)
    let active = true
    const measure = () => {
      if (!active || el !== scroller.value) return
      measureRow(row)
      viewH.value = el.clientHeight
    }
    const observer = typeof ResizeObserver === 'function' && el.nodeType === 1 ? new ResizeObserver(measure) : null
    if (observer) {
      observer.observe(el)
      if (row) observer.observe(row)
    } else if (typeof window !== 'undefined') window.addEventListener?.('resize', measure)
    measure()
    onCleanup(() => {
      active = false
      if (observer) observer.disconnect()
      else if (typeof window !== 'undefined') window.removeEventListener?.('resize', measure)
    })
  }, { flush: 'post' })

  return { overscan, qtRowHeight, rowHeight, scrollTop, viewH, winStart, winEnd, visRows, padTop, padBottom, padTopStyle, padBotStyle, syncViewport }
}
