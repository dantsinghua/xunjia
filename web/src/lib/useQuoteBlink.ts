import { reactive } from 'vue'

/* code -> {字段: 1涨 / -1跌 / 0持平}。只记四个价格字段,量和报价方变化不闪 ——
   少建合成层,也少让眼睛被无关变化拽走。
   新报价标记(参考 Choice):更新过的行保留 RECENT_MS 的浅红底 + 变动格右上角红三角,到期统一摘掉。
   全局只挂一个 1s 定时器扫过期,不按条建定时器(300/s 下会堆出上百个回调)。 */
const RECENT_MS = 5000

export function useQuoteBlink() {
  const blinking = reactive(new Map<string, Record<string, number>>())
  const blinkAt = new Map<string, number>()
  let blinkTimer: ReturnType<typeof setTimeout> | null = null
  function scheduleBlinkExpire() {
    if (blinkTimer !== null) return
    blinkTimer = setTimeout(() => {
      blinkTimer = null
      const now = Date.now()
      for (const [c, t] of blinkAt) if (now - t >= RECENT_MS) { blinkAt.delete(c); blinking.delete(c) }
      if (blinkAt.size) scheduleBlinkExpire()
    }, 1000)
  }
  function markChanged(code: string, chg: Record<string, number>) { blinking.set(code, chg); blinkAt.set(code, Date.now()) }
  function clearBlinks() { blinking.clear(); blinkAt.clear() }
  function stopBlinks() { if (blinkTimer) clearTimeout(blinkTimer); blinkTimer = null }

  /** 整行闪烁 class:该行本轮有任何变化(或新上屏)就整行亮一下;价格上行走绿,其余走红。 */
  function rowCls(code: string) {
    const c = blinking.get(code)
    if (!c) return ''
    return (c.ob === 1 || c.oo === 1) ? 'row-chg up' : 'row-chg'
  }
  /** 单元格闪烁 class。只有该格字段本轮变了才加;涨走 up(绿),跌/持平走默认(红)。 */
  function cellCls(code: string, field: string) {
    const c = blinking.get(code)
    if (!c || c[field] === undefined) return ''
    return c[field] === 1 ? 'chg up' : 'chg'
  }
  return { blinking, markChanged, clearBlinks, stopBlinks, scheduleBlinkExpire, rowCls, cellCls }
}
