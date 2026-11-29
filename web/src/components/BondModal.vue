<script setup lang="ts">
import ModalShell from './ModalShell.vue'
import ModalClose from './ModalClose.vue'
import BondChartAxes from './BondChartAxes.vue'
/** 债券详情弹窗:内部意向买卖卡 / 市场最优(按渠道切换) / 最近成交表 /
 *  历史YTM折线SVG / 盘中三线 / 右侧对手卡(点击跳监控)。还原设计稿 hasModal。 */
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { api } from '../api'
import { statusColors as st, tagStyle } from '../theme'
import { HISTORY_RANGES, type HistoryRange, type BondRow, type BondDetail } from '../lib/types'
import { useBodyScrollLock } from '../lib/useModal'
import { imBoundAccount } from '../lib/imLink'
import { authUserId } from '../lib/http'
import { canStartRfqFromStatus, RFQ_SIDES } from '../lib/rfqAssign'

const props = defineProps<{ bond: BondRow | string | null; rfqBusy?: boolean }>()
const emit = defineEmits<{ (e: 'close'): void; (e: 'jump', cpId: string, bondName: string): void; (e: 'configure-rfq', bond: BondRow): void }>()
useBodyScrollLock(() => !!props.bond)

const detail = ref<BondDetail | null>(null)
const shownBond = computed(() => typeof props.bond === 'string' ? detail.value?.bond : props.bond)
const loadError = ref('')
const counterpartyLoading = ref(false)
const counterpartyError = ref('')
let generation = 0
let requestController: AbortController | undefined
const hasUnfinishedInquiry = computed(() => !!detail.value && (detail.value.bond.hasActiveIntent === true
  || !canStartRfqFromStatus(detail.value.bond.status)
  || detail.value.modalCps.some(cp => !canStartRfqFromStatus(cp.stage))))
function opening(side: string) {
  const values = detail.value?.instructions?.filter(item => item.side === side) || []
  return values.length === 1 ? values[0].opening : values.length > 1 ? '多组待核对' : '—'
}
function limitLabel(kind: string) { return ({YIELD:'收益率（%）', NET_PRICE:'净价', DIRTY_PRICE:'全价'} as Record<string, string>)[kind] || '待核对' }
const channel = ref(0)
const range = ref<HistoryRange>('1M')
const history = computed(() => detail.value?.histByRange[range.value])
const panels = ['内部意向','市场报价','最近成交','成交与走势','询价对手'] as const
const panel = ref(0)

const bindingScope = computed(() => {
  const binding = imBoundAccount.value
  return JSON.stringify([authUserId(), binding?.context_id, binding?.workbench_id, binding?.account_uid, binding?.version ?? 0])
})
watch(() => [props.bond, bindingScope.value] as const, async ([b, scope], previous) => {
  const request = ++generation
  requestController?.abort()
  detail.value = null
  loadError.value = ''
  counterpartyLoading.value = false
  counterpartyError.value = ''
  channel.value = 0
  range.value = '1M'; panel.value = 0
  if (previous && previous[1] !== scope) { emit('close'); return }
  if (!b) return
  const controller = new AbortController()
  requestController = controller
  const timeout = setTimeout(() => controller.abort(), 20000)
  try {
    const r = await api.bond(typeof b === 'string' ? b : b.code, controller.signal)
    if (request === generation) {
      if (!r.ok) throw new Error(r.hint || '债券详情读取失败')
      detail.value = r.data
      if (imBoundAccount.value) {
        counterpartyLoading.value = true
        try {
          const cps = await api.counterparties(controller.signal)
          if (request !== generation || scope !== bindingScope.value) return
          if (!cps.ok) throw new Error(cps.hint || '请稍后重试')
          detail.value.modalCps = cps.data.flatMap(cp => cp.bonds.filter(cb => cb.code === r.data.bond.code)
            .map(cb => ({ id:cp.id, name:cp.name, stage:cb.stage, spread:cb.spread, updated:cb.updated })))
        } catch (e) {
          if (request === generation && scope === bindingScope.value)
            counterpartyError.value = `询价对手读取失败：${e instanceof Error ? e.message : '请稍后重试'}`
        } finally { if (request === generation) counterpartyLoading.value = false }
      }
    }
  } catch (e) { if (request === generation) loadError.value = `债券详情读取失败：${e instanceof Error ? e.message : '请稍后重试'}` }
  finally { clearTimeout(timeout) }
}, { immediate: true, flush:'sync' })
onBeforeUnmount(() => { generation++; requestController?.abort() })

const intraColors = ['#C2333B', '#2E8B57', '#C68D58']
function singlePoint(points: string) {
  if (!points || /\s/.test(points.trim())) return undefined
  const [x, y] = points.split(',').map(Number)
  return Number.isFinite(x) && Number.isFinite(y) ? {x, y} : undefined
}

function dirColor(d: string) { return d === 'GVN' ? '#B01C24' : d === 'TKN' ? '#1F6B3E' : '#7A5A2E' }
</script>

<template>
  <ModalShell :open="!!bond" kind="bond" @close="emit('close')">
    <template v-if="bond">
      <!-- 头:固定,不进滚动条 -->
      <div class="mdl-hd">
        <div class="head">
          <div class="head-l">
            <h2 class="serif">{{ shownBond?.name || bond }}</h2>
            <span v-for="t in shownBond?.tags" :key="t" class="tag" :style="{ background: tagStyle(t)[0], color: tagStyle(t)[1] }">{{ t }}</span>
            <span v-if="shownBond" class="term">剩余期限 <b>{{ shownBond.term }}</b> · 中债估值 <b class="mono">{{ shownBond.val }}</b></span>
            <span v-if="shownBond" class="status" :style="{ background: st(shownBond.status)[0], color: st(shownBond.status)[1] }">{{ shownBond.status }}</span>
          </div>
          <ModalClose round :size="16" aria-label="关闭债券详情" @click="emit('close')" />
        </div>
        <p class="tip">左侧为我方内部意向与市场最优报价,中间为成交与走势,右侧为机器人今日在聊的对手——点击对手卡片可直达聊天记录。</p>
      </div>

      <nav v-if="detail" class="panel-nav" aria-label="债券详情分区">
        <button v-for="(label,i) in panels" :key="label" type="button" :aria-pressed="panel===i" @click="panel=i">{{ label }}</button>
      </nav>
      <div class="mdl-bd">
      <div v-if="detail" class="grid">
        <!-- 左列 -->
        <div class="col">
          <!-- 内部意向 -->
          <div class="card intent-card" :class="{selected:panel===0}">
            <div class="card-title">内部意向指令</div>
            <div class="list-area">
            <div class="two">
              <div v-for="side in RFQ_SIDES" :key="side.quote" class="side-card" :class="side.quote">
                <div class="side-head" :class="side.quote">{{ side.label }}</div>
                <div class="side-body">
                  <div class="kv"><span>投资经理</span><b>{{ detail.bond[side.manager] }}</b></div>
                  <div class="kv"><span>起始报 {{ side.quote }}</span><b class="mono" :class="side.color">{{ opening(side.order) }}</b></div>
                  <div class="kv"><span>{{ side.quote }} 底价</span><b class="mono" :class="side.color">{{ detail.bond[side.intent] }}</b></div>
                  <div class="kv"><span>{{ side.quote }} 量(万)</span><b class="mono">{{ detail.bond[side.volume] }}</b></div>
                </div>
              </div>
            </div>
            <p v-if="detail.bond.intentConflicts?.length" class="intent-conflict" role="status">同券同方向存在多组未结束指令，底价和数量未合并，请逐组核对。</p>
            <p class="tip">活动指令展示本方目标量及底价，起始报价单独列示；无活动指令时显示本人保存的底价参考。</p>
            <ul v-if="detail.instructions?.length" class="own-instructions" data-testid="bond-own-instructions">
              <li v-for="item in detail.instructions" :key="item.groupId">
                <b>{{ item.side === 'BUY' ? '买入' : '卖出' }}</b> · {{ item.tradeDay }} · {{ item.status }}<br>
                目标量 {{ item.volume }} 万 · 起始收益率 {{ item.opening }}%<br>
                底价 {{ item.limit }}（{{ limitLabel(item.limitKind) }}）
              </li>
            </ul>
            </div>
          </div>

          <!-- 市场最优 -->
          <div class="card market-card" :class="{selected:panel===1}">
            <div class="list-area">
            <div class="card-hd">
              <div class="card-title">当前市场最优报价</div>
              <div class="chans">
                <span v-for="(ch, i) in detail.channels" :key="i" class="chan" :class="{ on: channel === i }" @click="channel = i">{{ ch.label }}</span>
              </div>
            </div>
            <div v-if="detail.channels[channel]" class="two best">
              <div v-for="side in RFQ_SIDES" :key="side.quote" class="best-card" :class="side.quote">
                <div class="bl">最优 {{ side.title }}</div>
                <div class="bv mono">{{ detail.channels[channel][side.quote] }}</div>
                <div class="bm">{{ detail.channels[channel][side.marketVolume] }}(万) · {{ detail.channels[channel][side.marketSide] }}</div>
              </div>
            </div>
          </div>

          </div>

          <!-- 最近成交 -->
          <div class="card trade-card" :class="{selected:panel===2}">
            <div class="card-hd"><div class="card-title">最近成交</div><span class="muted"><span>{{ detail.tradesTotalToday == null ? '今日总笔数未知' : '今日 '+detail.tradesTotalToday+' 笔' }}</span> · 展示 {{ detail.trades.length }} 笔</span></div>
            <p class="tip">仅显示本服务已采集的最近 50 笔，不代表外部市场全部成交。</p>
            <div class="list-area">
            <p v-if="!detail.trades.length" class="muted">{{ detail.tradesTotalToday === 0 ? '本服务尚未采集到该券今日成交记录。' : '暂无可展示的今日成交明细。' }}</p>
            <table class="tr-table">
              <thead><tr><th>时间</th><th>渠道</th><th>方向</th><th class="r">成交价</th><th class="r">量(万)</th></tr></thead>
              <tbody>
                <tr v-for="(t, i) in detail.trades" :key="i">
                  <td class="mono muted">{{ t.t }}</td>
                  <td><span class="ch-pill">{{ t.ch }}</span></td>
                  <td><b :style="{ color: dirColor(t.dir) }">{{ t.dir }}</b></td>
                  <td class="r mono b">{{ t.p }}</td>
                  <td class="r mono muted">{{ t.v }}</td>
                </tr>
              </tbody>
            </table>
            </div>
          </div>
        </div>

        <!-- 中列:图表 -->
        <div class="col chart-col" :class="{paired:panel===3}">
          <div class="card chart-card" :class="{selected:panel===3}">
            <div class="card-hd">
              <div class="card-title">历史成交价格 · YTM(%)</div>
              <div class="ranges"><button v-for="rg in HISTORY_RANGES" :key="rg" type="button" class="rg" :aria-pressed="range===rg" :class="{on:range===rg}" @click="range=rg">{{ rg }}</button></div>
            </div>
            <div class="legend"><span><i class="ls red" />平均成交</span><span><i class="ls gold dash" />中债估值</span></div>
            <svg viewBox="0 0 560 170" class="chart">
              <g v-if="history && (history.avg || history.zz)">
              <BondChartAxes :axis="history" :end-x="500" />
              <polyline :points="history?.zz" fill="none" stroke="#C68D58" stroke-width="1.6" stroke-dasharray="4 4" />
              <polyline :points="history?.avg" fill="none" stroke="#C2333B" stroke-width="2.2" stroke-linejoin="round" style="filter:drop-shadow(0 0 6px rgba(176, 28, 36,.45))" />
              <g v-for="(point,i) in [history.avg,history.zz].map(singlePoint)" :key="i">
                <circle v-if="point" :cx="point.x" :cy="point.y" r="3" :fill="i===0 ? '#C2333B' : '#C68D58'">
                  <title>{{ i===0 ? history.avgSingleLabel : history.zzSingleLabel }}</title>
                </circle>
              </g>
              <text v-if="history.avgSingleLabel" x="44" y="35" class="point-label">平均成交 {{ history.avgSingleLabel }}</text>
              <text v-if="history.zzSingleLabel" x="44" y="50" class="point-label">中债估值 {{ history.zzSingleLabel }}</text>
              </g>
              <text v-else x="295" y="88" text-anchor="middle" class="plot-empty">暂无已接入的历史成交序列</text>
            </svg>
          </div>
          <div class="card chart-card" :class="{selected:panel===3}">
            <div class="card-hd"><div class="card-title">日内报价走势 · YTM(%) · {{ detail.intra.clearing || '清算未知' }}</div></div>
            <div class="legend"><span><i class="ls red" />bid</span><span><i class="ls green" />ofr</span><span><i class="ls gold dash" />中债估值</span></div>
            <svg viewBox="0 0 560 170" class="chart">
              <g v-if="detail.intra.bid || detail.intra.ofr || detail.intra.zz">
              <BondChartAxes :axis="detail.intra" :end-x="510" />
              <polyline :points="detail.intra.zz" fill="none" stroke="#C68D58" stroke-width="1.6" stroke-dasharray="4 4" />
              <polyline :points="detail.intra.bid" fill="none" stroke="#C2333B" stroke-width="2.2" stroke-linejoin="round" style="filter:drop-shadow(0 0 6px rgba(176, 28, 36,.45))" />
              <polyline :points="detail.intra.ofr" fill="none" stroke="#2E8B57" stroke-width="2.2" stroke-linejoin="round" style="filter:drop-shadow(0 0 6px rgba(46,125,79,.4))" />
              <template v-for="(point, i) in [detail.intra.bid, detail.intra.ofr, detail.intra.zz].map(singlePoint)" :key="i">
                <circle v-if="point" :cx="point.x" :cy="point.y" r="3" :fill="intraColors[i]" />
              </template>
              </g>
              <text v-else x="295" y="88" text-anchor="middle" class="plot-empty">本服务尚无该券已采集的日内报价序列。</text>
            </svg>
          </div>
        </div>

        <!-- 右列:在聊对手 -->
        <div class="card cps-col" :class="{selected:panel===4}">
          <div class="card-hd"><div class="card-title">{{ hasUnfinishedInquiry ? '今日机器人在聊对手' : '询价策略' }}</div><span v-if="detail.modalCps.length" class="muted">{{ detail.modalCps.length }} 个</span></div>
          <div class="list-area">
          <p v-if="!imBoundAccount" class="empty-cp" data-testid="bond-binding-required">尚未绑定本人消息账号。请前往<router-link to="/link" @click="emit('close')">系统设置</router-link>绑定后使用询价功能；公共行情不受影响。</p>
          <p v-else-if="counterpartyLoading" class="empty-cp" role="status">正在读取询价对手…</p>
          <p v-else-if="counterpartyError" class="empty-cp" role="alert" data-testid="bond-counterparty-error">{{ counterpartyError }}</p>
          <template v-else>
          <div v-if="!hasUnfinishedInquiry" class="rfq-entry" data-testid="bond-rfq-entry">
            <b>为 {{ detail.bond.name }} 设置询价策略</b>
            <p>填写本方方向、目标量、起始收益率、底价和步幅，再选择对手并确认发送。</p>
            <button class="btn-primary" type="button" data-testid="bond-configure-rfq" :disabled="rfqBusy" @click="emit('configure-rfq', detail.bond)">{{ rfqBusy ? '正在核对当前状态…' : '设置策略并开始询价' }}</button>
          </div>
          <p v-else class="tip sm" data-testid="bond-rfq-existing">该券存在未结束询价，请在当前会话中处理；不重复发起。点击对手卡片可查看完整聊天记录。</p>
          <div v-if="hasUnfinishedInquiry && !detail.modalCps.length" class="empty-cp">当前会话尚无可展示的对手记录<br><span>请等待回执或刷新查看</span></div>
          <div v-for="cp in detail.modalCps" :key="cp.id" class="cp-card" @click="emit('jump', cp.id, detail!.bond.code)">
            <div class="cp-top"><span class="qd">企点</span><b>{{ cp.name }}</b><span class="dot" :style="{ background: st(cp.stage)[1], boxShadow: '0 0 8px ' + st(cp.stage)[1] }" /></div>
            <div class="cp-mid"><span class="stage" :style="{ background: st(cp.stage)[0], color: st(cp.stage)[1] }">{{ cp.stage }}</span></div>
            <div class="cp-bot"><span>与底价价差 <b class="mono red">{{ cp.spread }}</b></span><span class="mono muted">{{ cp.updated }}</span></div>
          </div>
          </template>
          </div>
        </div>
      </div>
      <div v-else class="loading">{{ loadError || '加载中…' }}</div>
      </div>
    </template>
  </ModalShell>
</template>

<style scoped>
/* 遮罩/骨架/滚动区用 styles.css 的 .ov / .mdl / .mdl-hd / .mdl-bd,此处只定宽 */
.bond-mdl .mdl-bd { overflow:hidden; padding-bottom:16px; }
.bond-mdl .mdl-bd::after, .panel-nav { display:none; }

.head { display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
.head-l { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
.head h2 { margin: 0; font-weight: 900; font-size: 24px; color: #B01C24; }
.code { font-size: 13px; color: #8A7F76; }
.tag { padding: 2px 8px; border-radius: 5px; font-size: 11px; font-weight: 700; }
.term { font-size: 12.5px; color: #6E6258; }
.status { padding: 4px 11px; border-radius: 999px; font-size: 12px; font-weight: 600; }
.x { --modal-close-size: 34px; }
.x:hover { background: rgba(176, 28, 36,.1); }
.tip { margin: 6px 0 0; font-size: 12px; color: #A89C90; }
.tip.sm { font-size: 11.5px; margin: 0; }

/* 版面自适应:宽屏三列,中屏两列,窄屏单列。minmax 的 0 下限防止图表把列撑破 */
.grid { display:grid; height:100%; grid-template-columns:repeat(3,minmax(0,1fr)); grid-template-rows:minmax(0,1fr); gap:14px; }
.col { display:flex; flex-direction:column; gap:12px; min-width:0; min-height:0; }
.card { display:flex; flex-direction:column; min-width:0; min-height:0; overflow:hidden; border-radius:16px; padding:14px; background:rgba(255,255,255,.7); border:1px solid rgba(176,28,36,.12); box-shadow:0 6px 20px rgba(43,35,32,.05); }
.intent-card { flex: 1.15 1 0; }
.market-card { flex: 0 0 196px; }
.trade-card { flex:1 1 0; }
.list-area { min-height:0; overflow:auto; overscroll-behavior:contain; }
.cps-col .list-area { display:flex; flex-direction:column; gap:10px; }
.tr-table th { position:sticky; top:0; background:#faf7f2; }
.chart-card { flex:1 1 0; }
.chart-card .card-hd { height:56px; flex:none; flex-direction:column; align-items:flex-start; justify-content:center; gap:4px; }
.point-label { font-size:12px; fill:#51453f; paint-order:stroke; stroke:#fff; stroke-width:3px; }
.plot-empty { fill:#81756a; font-size:13px; }
.card-title { font-size: 12px; font-weight: 700; letter-spacing: 1.5px; color: #8A7F76; }
.card-hd { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
.muted { color: #A89C90; font-size: 11.5px; }

.two { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 10px; }
.side-card { border-radius: 10px; overflow: hidden; border: 1px solid rgba(176, 28, 36,.2); }
.side-card.ofr { border-color: rgba(46,125,79,.3); }
.side-head { color: #fff; text-align: center; font-weight: 700; padding: 6px; font-size: 13px; letter-spacing: 3px; }
.side-head.bid { background: linear-gradient(135deg, #C2333B, #8E1620); }
.side-head.ofr { background: linear-gradient(135deg, #2E8B57, #1F6B3E); }
.side-body { padding: 10px 8px; font-size: 12px; display: grid; gap: 6px; background: rgba(176, 28, 36,.04); }
.side-card.ofr .side-body { background: rgba(46,125,79,.05); }
.kv { display: flex; justify-content: space-between; }
.kv span { color: #A89C90; }
.red { color: #B01C24; }
.green { color: #1F6B3E; }

.chans { display: flex; gap: 4px; flex-wrap: wrap; }
.chan { cursor: pointer; padding: 4px 9px; border-radius: 7px; font-size: 11.5px; font-weight: 600; background: rgba(255,255,255,.6); color: #5C5148; border: 1px solid rgba(176, 28, 36,.16); transition: all .18s; }
.chan.on { background: linear-gradient(135deg, #C2333B, #8E1620); color: #fff; border-color: transparent; }
.best { margin-top: 12px; }
.best-card { border-radius: 12px; padding: 18px 12px; text-align: center; color: #fff; }
.best-card.bid { background: linear-gradient(160deg, #C2333B, #7C231F); box-shadow: 0 0 22px rgba(176, 28, 36,.35); }
.best-card.ofr { background: linear-gradient(160deg, #2E8B57, #1A5C36); box-shadow: 0 0 22px rgba(46,125,79,.3); }
.bl { font-size: 12px; opacity: .85; }
.bv { font-weight: 700; font-size: 30px; margin-top: 4px; }
.bm { font-size: 12px; opacity: .85; margin-top: 2px; }


.tr-table { width: 100%; border-collapse: collapse; font-size: 12.5px; margin-top: 8px; }
.tr-table th { text-align: left; padding: 6px 4px; font-size: 11px; color: #A89C90; font-weight: 600; border-bottom: 1px solid rgba(176, 28, 36,.12); }
.tr-table td { padding: 7px 4px; border-bottom: 1px solid rgba(176, 28, 36,.06); }
.tr-table .r { text-align: right; }
.tr-table .b { font-weight: 700; }
.ch-pill { padding: 1px 7px; border-radius: 5px; font-size: 11px; background: rgba(176, 28, 36,.08); color: #B01C24; }

.legend { display: flex; gap: 14px; font-size: 11.5px; color: #6E6258; margin-top: 8px; }
.ls { display: inline-block; width: 10px; height: 3px; border-radius: 2px; vertical-align: middle; margin-right: 5px; }
.ls.red { background: #C2333B; }
.ls.green { background: #2E8B57; }
.ls.gold { background: #C68D58; }
.ls.dash { height: 0; border-top: 2px dashed #C68D58; background: none; }
.chart { display:block; width:100%; flex:1 1 0; min-height:0; margin-top:6px; }
.ranges, .chans { display: flex; gap: 4px; }
.rg { cursor: pointer; padding: 3px 9px; border-radius: 6px; font-size: 11.5px; font-weight: 600; background: transparent; color: #8A7F76; border: 1px solid rgba(176, 28, 36,.12); }
.rg.on { background: rgba(176, 28, 36,.1); color: #B01C24; border-color: rgba(176, 28, 36,.4); }

.cps-col { display: flex; flex-direction: column; gap: 10px; }
.empty-cp { padding: 26px 12px; text-align: center; font-size: 12.5px; color: #A89C90; border: 1px dashed rgba(176, 28, 36,.2); border-radius: 12px; }
.empty-cp span { font-size: 11.5px; }
.cp-card { cursor: pointer; border-radius: 12px; padding: 12px 13px; background: rgba(255,255,255,.8); border: 1px solid rgba(176, 28, 36,.14); transition: all .22s; }
.cp-card:hover { border-color: rgba(176, 28, 36,.55); box-shadow: 0 0 18px rgba(176, 28, 36,.22); transform: translateY(-2px); }
.cp-top { display: flex; align-items: center; gap: 8px; }
.cp-top b { font-size: 13.5px; }
.qd { padding: 2px 7px; border-radius: 6px; font-size: 10.5px; font-weight: 700; background: rgba(46,125,79,.1); color: #1F6B3E; }
.cp-top .dot { margin-left: auto; width: 9px; height: 9px; border-radius: 50%; }
.cp-mid { margin-top: 8px; }
.stage { padding: 2px 9px; border-radius: 999px; font-size: 11px; font-weight: 600; }
.cp-bot { display: flex; justify-content: space-between; margin-top: 8px; font-size: 11.5px; color: #6E6258; }
.rfq-entry { padding:16px 12px;border:1px solid rgba(176,28,36,.18);border-radius:12px;line-height:1.7;font-size:13px; }
.rfq-entry p { color:#6E6258; }.rfq-entry button { padding:9px 12px;border-radius:8px;cursor:pointer; }.rfq-entry button:disabled { opacity:.5;cursor:wait; }
.own-instructions { margin:10px 0 0;padding-left:18px;font-size:12px;line-height:1.7;color:#6E6258; }.own-instructions li { margin:8px 0; }.intent-conflict { color:#885600;font-size:12px; }
.loading { padding: 60px; text-align: center; color: #A89C90; }
@media (max-width:1050px), (max-height:650px) {
  .panel-nav { display:flex; flex:none; gap:4px; padding:4px 16px 8px; overflow-x:auto; }
  .panel-nav button { flex:none; padding:5px 8px; border:0; border-radius:6px; background:transparent; color:#6e6258; cursor:pointer; }
  .panel-nav button:focus-visible, .rg:focus-visible { outline:2px solid #932128; outline-offset:1px; }
  .panel-nav button[aria-pressed="true"] { background:#f0dfd8; color:#932128; }
  .grid { display:block; }
  .col { display:contents; }
  .grid .card { display:none; }
  .grid .card.selected { display:flex; height:100%; box-sizing:border-box; }
  .bond-mdl:has(.chart-col.paired) .mdl-hd > .tip { display:none; }
  .bond-mdl:has(.chart-col.paired) .head-l { flex-wrap:nowrap; overflow-x:auto; }
  .bond-mdl:has(.chart-col.paired) .head-l > * { flex:none; white-space:nowrap; }
  .chart-col.paired { display:grid; grid-template-rows:repeat(2,minmax(0,1fr)); height:100%; gap:6px; }
  .chart-col .chart-card { padding:8px 12px; }
  .chart-card .card-hd { height:40px; gap:2px; }
  .chart-card .legend, .chart-card .chart { margin-top:2px; }
  .bond-mdl .head { flex-wrap:nowrap; }
  .head-l { min-width:0; }
  .x { flex:none; }
}
@media (max-height:480px) {
  .mdl-hd { padding:6px 16px; }
  .mdl-hd > .tip { display:none; }
  .head h2 { font-size:18px; }
  .chart-col .chart-card { padding:4px 8px; }
  .chart-card .card-hd { height:32px; flex-direction:row; align-items:center; justify-content:space-between; gap:2px; }
  .chart-card .card-title { letter-spacing:0; }
  .chart-card .rg { padding:1px 4px; }
  .chart-card .legend { margin:0; }
}
</style>
