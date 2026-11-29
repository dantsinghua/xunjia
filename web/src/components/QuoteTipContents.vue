<script setup lang="ts">
import type { BondRow } from '../lib/types'
import { tagStyle } from '../theme'
import { RFQ_SIDES } from '../lib/rfqAssign'

defineProps<{ bond: BondRow }>()

const DASH = '—'
const or = (v: string | null | undefined) => (v && v !== 'undefined' ? v : DASH)

/** 悬浮卡九宫格,顺序与配色照设计稿 现券询价机器人.dc.html(6 列一行,9 项排 2 行)。
 *  中证估值 v1.0 已取消估值双源,格子保留、取不到显示 —,便于口径回切。 */
function tipMetrics(b: BondRow) {
  const d = b.valDate ? ` ${b.valDate}` : ''
  return [
    { k: '剩余期限', v: or(b.term), c: '#2B2320' },
    { k: '修正久期', v: or(b.dur), c: '#2B2320' },
    { k: '票面利率', v: or(b.coupon), c: '#B01C24' },
    { k: `中债估值${d}`, v: or(b.val), c: '#B01C24' },
    { k: `中证估值${d}`, v: or(b.zz), c: '#B01C24' },
    { k: '债项评级', v: or(b.issuerRating), c: '#2B2320' },
    { k: '隐含评级', v: b.implied ? b.implied + ' 中债' : DASH, c: '#2B2320' },
    { k: '内部担保额度', v: or(b.gLimit), c: '#1F6B3E' },
    { k: '非担保额度', v: or(b.ngLimit), c: '#1F6B3E' },
  ]
}
function tipIssuerMeta(b: BondRow) {
  return [
    { k: '主体评级', v: or(b.issuerRating) },
    { k: '行业', v: or(b.industry) },
    { k: '省', v: or(b.prov) },
    { k: '性质', v: or(b.nature) },
  ]
}
</script>

<template>
  <div class="tip-hd">
    <b>{{ bond.name }}</b>
    <span v-for="t in bond.tags" :key="t" class="mini-tag" :style="{ background: tagStyle(t)[0], color: tagStyle(t)[1] }">{{ t }}</span>
  </div>
  <div class="tip-metrics">
    <div v-for="(m, i) in tipMetrics(bond)" :key="i" class="tm">
      <div class="tm-k">{{ m.k }}</div>
      <div class="tm-v mono" :style="{ color: m.c }">{{ m.v }}</div>
    </div>
  </div>
  <div class="tip-issuer">
    <b>{{ bond.issuer || '—' }}</b>
    <span v-for="im in tipIssuerMeta(bond)" :key="im.k" class="im"><span class="im-k">{{ im.k }}</span><b>{{ im.v }}</b></span>
  </div>
  <div class="tip-sec">当前内部意向指令</div>
  <div class="tip-instr">
    <div v-for="side in RFQ_SIDES" :key="side.quote" class="ti" :class="side.quote">
      <div class="ti-hd">{{ side.label }}方向 · {{ side.quote.toUpperCase() }}</div>
      <div class="ti-bd">
        <div><div class="ti-k">投资经理</div><b>{{ or(bond[side.manager]) }}</b></div>
        <div><div class="ti-k">报 {{ side.quote }}</div><b class="mono px">{{ or(bond[side.intent]) }}</b></div>
        <div><div class="ti-k">{{ side.quote }} 量(万)</div><b class="mono">{{ or(bond[side.volume]) }}</b></div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.mono { font-family: var(--font-ui); font-size: 12.5px; }
.tip-hd { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.tip-hd b { font-size: 15px; color: #B01C24; }
.tip-hd .mono { font-size: 12px; color: #8A7F76; }
.tip-card .mini-tag { flex: none; letter-spacing: .5px; padding: 1px 7px; border-radius: 5px; font-size: 10.5px; font-weight: 700; }
.tip-metrics { display: grid; grid-template-columns: repeat(6, 1fr); gap: 10px 14px; margin-top: 12px; }
.tm-k { font-size: 11px; color: #8A7F76; white-space: nowrap; }
.tm-v { font-size: 13.5px; font-weight: 700; margin-top: 3px; white-space: nowrap; }
.tip-issuer { display: flex; align-items: center; gap: 14px; margin-top: 12px; padding-top: 10px; border-top: 1px dashed rgba(176, 28, 36,.18); font-size: 12px; color: #6E6258; flex-wrap: wrap; }
.tip-issuer > b { color: #2B2320; font-size: 13px; }
.tip-issuer .im-k { color: #A89C90; margin-right: 4px; }
.tip-issuer .im b { color: #2B2320; }
.tip-sec { margin-top: 12px; font-size: 11.5px; font-weight: 600; letter-spacing: 1px; color: #8A7F76; }
.tip-instr { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 6px; }
.ti { border-radius: 10px; overflow: hidden; }
.ti.bid { border: 1px solid rgba(176, 28, 36,.2); }
.ti.ofr { border: 1px solid rgba(46,125,79,.3); }
.ti-hd { color: #fff; text-align: center; font-weight: 700; padding: 5px; font-size: 12.5px; letter-spacing: 2px; }
.ti.bid .ti-hd { background: linear-gradient(135deg, #C2333B, #8E1620); }
.ti.ofr .ti-hd { background: linear-gradient(135deg, #2E8B57, #1F6B3E); }
.ti-bd { display: grid; grid-template-columns: 1fr 1fr 1fr; text-align: center; padding: 8px 6px; font-size: 12px; }
.ti.bid .ti-bd { background: rgba(176, 28, 36,.04); }
.ti.ofr .ti-bd { background: rgba(46,125,79,.05); }
.ti-k { color: #A89C90; font-size: 10.5px; }
.ti.bid .px { color: #B01C24; }
.ti.ofr .px { color: #1F6B3E; }
</style>
