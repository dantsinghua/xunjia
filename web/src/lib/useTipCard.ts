import { onUnmounted, ref } from 'vue'
import type { BondRow } from './types'

/* ---------------- 悬浮卡:定位与显隐 ----------------
 * 四条规则:①悬在简称上→显示 ②悬在卡内→保持 ③简称→卡片途中→不消失 ④移到别处→消失
 *
 * 卡片保持 pointer-events:none(与设计稿一致)。不能给它加 auto:卡片 640×330 会盖住
 * 下方五六行,那些行就 hover 不到也点不了(实测撞到)。所以 ②③ 不走 DOM 事件,
 * 改用 document mousemove 按坐标判定:指针在 简称 / 卡片 / 两者之间的竖直通道 内就留着。*/
const TIP_W = 640
const TIP_H = 340 // 卡片实高约 331,留点余量
const TIP_GAP = 6 // 贴着简称,通道也窄
const TIP_PAD = 8 // 判定时把卡片四周放宽一点,容忍手抖

function inRect(x: number, y: number, r: DOMRect, pad = 0) {
  return x >= r.left - pad && x <= r.right + pad && y >= r.top - pad && y <= r.bottom + pad
}

export function useTipCard() {
  const tip = ref<{ bond: BondRow; x: number; y: number } | null>(null)
  const tipEl = ref<HTMLElement | null>(null)
  let tipTimer: ReturnType<typeof setTimeout> | null = null
  let tipAnchor: HTMLElement | null = null

  function cancelTipClose() { if (tipTimer) { clearTimeout(tipTimer); tipTimer = null } }
  function closeTipNow() {
    cancelTipClose()
    tip.value = null
    tipAnchor = null
    document.removeEventListener('mousemove', onTipMove)
  }
  /** 延迟关:留给鼠标穿过缝隙的时间,途中若判定回到安全区会被撤销 */
  function scheduleTipClose(ms = 120) {
    cancelTipClose()
    tipTimer = setTimeout(closeTipNow, ms)
  }
  function tipActive() { return !!tip.value || tipTimer !== null }

  function onTipMove(e: MouseEvent) {
    if (!tip.value || !tipAnchor) return
    const ar = tipAnchor.getBoundingClientRect()
    if (inRect(e.clientX, e.clientY, ar, 2)) { cancelTipClose(); return } // ① 还在简称上
    const card = tipEl.value
    if (card) {
      const cr = card.getBoundingClientRect()
      if (inRect(e.clientX, e.clientY, cr, TIP_PAD)) { cancelTipClose(); return } // ② 在卡内
      // ③ 简称与卡片之间那条竖直通道(卡在下方或上方两种情况)
      const inX = e.clientX >= cr.left - TIP_PAD && e.clientX <= cr.right + TIP_PAD
      const band = cr.top >= ar.bottom
        ? e.clientY >= ar.bottom && e.clientY <= cr.top
        : e.clientY >= cr.bottom && e.clientY <= ar.top
      if (inX && band) { cancelTipClose(); return }
    }
    scheduleTipClose() // ④ 其他区域
  }

  function showTip(e: MouseEvent, b: BondRow) {
    cancelTipClose() // 从一只券直接滑到另一只券:换内容,不闪
    const el = e.currentTarget as HTMLElement
    const r = el.getBoundingClientRect()
    let y = r.bottom + TIP_GAP
    if (y + TIP_H > window.innerHeight - 8) y = Math.max(8, r.top - TIP_H - TIP_GAP) // 下方放不下就翻上方
    const x = Math.max(8, Math.min(r.left, window.innerWidth - TIP_W - 8))
    tipAnchor = el
    tip.value = { bond: b, x, y }
    document.addEventListener('mousemove', onTipMove)
  }
  onUnmounted(closeTipNow)
  return { tip, tipEl, showTip, scheduleTipClose, closeTipNow, tipActive }
}
