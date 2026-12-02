import { computed, nextTick, ref, shallowRef, watch, type ComputedRef, type Ref } from 'vue'
import { api, applyBondStatic, type FilterSpec, type Selection } from '../api'
import { above, anchorShift, compareCursors, cursorOf, firstCursor, mergeHeadRows, quoteRowCursor, quoteRowId, rowsById, type Cursor } from './quotePageRows'
import { authToken, authUserId, requestJson } from './http'
import { createQuoteClient, type QuoteLinkState } from './quoteClient'
import type { QuoteDelta, QuoteTransport } from './quoteTypes'
import { formatYield, shanghaiTime } from './format'
import { isDeterministicFailure, pageHidden, pollDelay, useVisiblePoll } from './polling'
import type { PipelineStat } from '../components/PipelineStats.vue'
import type { BondRow, QtColumn } from './types'

/** 推送健康时 15 秒兜底补拉,断开或降级时 3 秒。 */
export const MARKET_CADENCE = { visibleMs: 3000, liveMs: 15000 }

export interface MarketFeedOptions {
  scroller: Ref<HTMLElement | null>
  viewport: { scrollTop: Ref<number>; rowHeight: ComputedRef<number>; visRows: ComputedRef<BondRow[]>; syncViewport: () => void }
  /** 当前展示行(已应用本地关键字/价格筛选)。 */
  rows: () => BondRow[]
  qt: () => boolean
  /** 公共推送可直接更新的聚合视图。 */
  aggregate: () => boolean
  clearingFilter: () => boolean
  groups: () => string[]
  filterSpec: () => FilterSpec
  scopeKey: () => string
  hasRealName: (row: BondRow) => boolean
  clearSel: () => void
  refreshBusiness: () => Promise<void>
  /** 行情权限或配置修订变化:页面清掉依赖旧投影的业务态、弹窗与选择。 */
  onProjectionInvalidated: () => void
  markChanged: (code: string, chg: Record<string, number>) => void
  scheduleBlinkExpire: () => void
  debug: boolean
}

/**
 * 意向询价行情主流程:首屏/历史分页、头部补拉、权限投影核对与实时推送合并。
 * 页面只持有筛选、选择与业务覆盖态;行、游标与推送状态都在这里。
 */
export function useMarketFeed(options: MarketFeedOptions) {
  const { scroller, rows, qt, aggregate, clearingFilter, groups, filterSpec, scopeKey, hasRealName, clearSel, refreshBusiness,
    onProjectionInvalidated, markChanged, scheduleBlinkExpire, debug } = options
  const { scrollTop, rowHeight, visRows, syncViewport } = options.viewport
  /* shallowRef + 冻结行对象:几十万条量级下绝不能让每行都变成深层 Proxy。
     行数据是只读展示数据,覆盖态(勾选/状态/底价)另存在旁边的 map 里。 */
  const bonds = shallowRef<BondRow[]>([])
  function freezeRows(list: BondRow[]): BondRow[] { return list.map(b => Object.freeze(b)) }

  const channelNote = ref('')
  const qtColumns = ref<QtColumn[]>([])
  const privateCombined = ref(false)
  let quoteConfigRevision: string | undefined
  const sourceNotice = ref('')

  const PAGE = 50
  const total = ref(0)

  const hasMore = ref(true)
  const loading = ref(false)
  const feedHint = ref('正在读取公共行情…')

  let blocked = false, connectionRequested = false
  let lastMarketSuccess = 0
  let pageController: AbortController | undefined
  let headController: AbortController | undefined

  let nextBefore = 0
  const beforeUni = ref<number | string>(0)
  function setHistoryCursor(cursor: Cursor) {
    nextBefore = cursor.before
    beforeUni.value = cursor.uni
  }

  const pageIndex = ref(0)
  type MarketPage = Awaited<ReturnType<typeof api.bonds>>
  // The history cursor belongs only to the last appended server page. Head scans
  // have their own continuation and stop at the previous head page's lower bound.
  let headFloor = firstCursor
  let gap: { cursor:Cursor; newFloor:Cursor } | undefined
  let unreadHistory = 0
  const livePrefix = new Set<string>()
  let compensatedTop: number | undefined
  const projectionReview = shallowRef<{ids:string[]; display:string[]; height:number} | null>(null)
  let feedEpoch = 0
  let generation = 0
  function projectionChanged(page:Pick<MarketPage,'privateCombined'|'quoteConfigRevision'>) {
    return privateCombined.value !== (page.privateCombined === true) ||
      (quoteConfigRevision !== undefined && page.quoteConfigRevision !== quoteConfigRevision)
  }
  async function readPage(more:boolean): Promise<boolean> {
    if (feedStopped || blocked || pageHidden()) return false
    const cursor = more ? { before: nextBefore, uni: beforeUni.value } : firstCursor
    const request = ++generation, key = scopeKey()
    if (!more) pendingOffset.value = undefined
    pageController?.abort()
    headController?.abort()
    headController = undefined
    const controller = new AbortController()
    pageController = controller
    const started = rowsById(bonds.value, identity)
    loading.value = true
    try {
      const page = await quoteBonds(cursor.before, cursor.uni, controller.signal)
      if (request !== generation || key !== scopeKey() || feedStopped) return false
      if (!page.ok) return marketFailure(page.hint,page)
      if (more && (projectionChanged(page) || projectionReview.value)) return revalidateProjection(page)
      if (more && page.hasMore && !above(cursor,cursorOf(page))) {
        marketFailure('历史行情游标未推进'); return false
      }
      const recovering = !!projectionReview.value
      projectionReview.value = null
      takePage(reconcilePage(page,started,!more), more ? 'more' : 'replace')
      if (recovering) subscribeFeed()
      pageIndex.value = more ? pageIndex.value+1 : 0
      lastMarketSuccess = Date.now()
      if (!more && scroller.value) { scroller.value.scrollTop = 0; syncViewport() }
      return true
    } catch (error) {
      if (request === generation && key === scopeKey() && !controller.signal.aborted && !feedStopped)
        return marketFailure(error instanceof Error ? error.message : '',error)
      return false
    } finally { if (request === generation) loading.value = false }
  }
  async function loadMore() {
    if (loading.value || !hasMore.value || channelNote.value) return
    await readPage(true)
  }

  function onScroll() {
    if (projectionReview.value) { syncViewport(); return }
    if (compensatedTop !== undefined) {
      const compensated = scroller.value?.scrollTop === compensatedTop
      compensatedTop = undefined
      if (compensated) { syncViewport(); return }
    }
    if (pendingOffset.value && scroller.value?.scrollTop !== pendingOffset.value.dom) pendingOffset.value = undefined
    const wasBelow = scrollTop.value > 0
    syncViewport()
    if (wasBelow && scrollTop.value === 0) { void refreshLatest(); return }
    const el = scroller.value
    if (el && el.scrollHeight > el.clientHeight && el.scrollTop + el.clientHeight >= el.scrollHeight - rowHeight.value) {
      void loadMore()
    }
  }

  /* ---------------- 实时灌入:QuoteClient(SharedWorker + 500ms pull) ----------------
   * 改造前是「WS 推一条→前端缓冲 300ms→prepend」。现在照 DM:
   *   网关每组 200ms 成批并服务端去重 → SharedWorker 按组累积 → 主线程每 500ms 主动 pull
   * 后台标签不 pull,消息压根不进主线程。
   *
   * 公共增量更新字段与闪烁，完整成员与私有报价由当前筛选的服务端投影决定。 */
  let quote: ReturnType<typeof createQuoteClient> | null = null
  let unsub: (() => void) | null = null
  const idx = new Map<string, number>()            // bondUniCode -> bonds 数组下标

  const stat = ref<PipelineStat>({ latencyMs: 0, batchSize: 0, dispatchMs: 0, dropped: 0,
                                   transport: '-', rendered: 0, held: 0 })

  /* 推送通道状态:断开、降级或令牌被拒时提示仍在按 3 秒补拉。 */
  const feedLink = ref<QuoteLinkState | null>(null)
  const TRANSPORT_LABELS: Record<QuoteTransport, string> = { 'shared-worker': 'SharedWorker', worker: '专用 Worker', 'main-thread': '主线程直连' }
  const liveHint = computed(() => {
    const link = feedLink.value
    if (!link || link.connected) return ''
    if (link.authFailed) return '实时推送认证失败，已停止重连，按 3 秒补拉'
    if (link.unavailable) return '实时推送不可用，按 3 秒补拉'
    if (!link.dropped || !link.transport) return ''
    return `实时推送已断开，按 3 秒补拉（传输层：${TRANSPORT_LABELS[link.transport]}）`
  })
  function newQuoteClient() {
    return createQuoteClient({ authToken:authToken(), userScope:authUserId(), onLinkChange: link => {
      feedLink.value = link
      // 令牌被网关拒绝:走一次 HTTP 认证,401 由 authFetch 触发现有的登录过期处理。
      if (link.authFailed) void requestJson('/api/auth/me').catch(() => {})
    } })
  }

  function reindex() {
    idx.clear()
    bonds.value.forEach((bond, i) => { if (bond.bondUniCode) idx.set(bond.bondUniCode, i) })
  }

  /** delta 的缩写字段 → 表格行字段。契约 §2.2 定的缩写,这里是唯一的映射点。 */
  function applyDelta(row: BondRow, d: QuoteDelta): { row: BondRow; chg: Record<string, number> } {
    const next: BondRow = d.s?.bond_uni_code === d.u ? applyBondStatic(row, d.s) : { ...row }
    const chg: Record<string, number> = {}
    const cmp = (k: string, old: string, nv: number) => {
      const p = parseFloat(old)
      chg[k] = Number.isNaN(p) || p === nv ? 0 : nv > p ? 1 : -1
    }
    // bb/bo 是最优收益率(服务端 best_bid/best_ofr),与 REST 行同为 4 位。
    for (const [source, target] of [['bb','ob'],['bo','oo']] as const) {
      if (!(source in d)) continue
      const value = d[source]
      if (value == null) { next[target] = '—'; chg[target] = 0 }
      else { cmp(target, row[target], value); next[target] = formatYield(value) }
    }
    for (const [source, target] of [['bbv','obv'],['bov','oov'],['bbs','obs'],['bos','oos'],['fm','firmness'],['cl','clearing']] as const) {
      if (source in d) next[target] = d[source] == null ? '—' : String(d[source])
    }

    if ('t' in d) next.quotedAt = d.t
    next.flowId = d.f
    return { row: Object.freeze(next), chg }
  }

  /* 端到端延迟埋点:数据到达本机(入库) → 本批被应用到行,保留最近 500 个样本;
     仅调试模式(开发构建或 ?debug=1)采样,window.__qbE2E 供 Playwright 读取,埋点面板显示 P50/P95。 */
  const e2eLat: number[] = []
  function e2eStat() {
    if (e2eLat.length > 500) e2eLat.splice(0, e2eLat.length - 500)
    const s = e2eLat.slice().sort((a, b) => a - b)
    ;(window as Window & { __qbE2E?: number[] }).__qbE2E = e2eLat
    return s.length ? { p50: s[Math.floor(s.length / 2)], p95: s[Math.max(0, Math.ceil(s.length * 0.95) - 1)] } : null
  }

  function onBatch(b: Map<string, QuoteDelta[]>) {
    if (blocked || pageHidden() || projectionReview.value || !aggregate()) return
    // Public worker deltas are not an owner-scoped combined best. Refresh the
    // server projection instead of overwriting a winning private QT side.
    if (privateCombined.value || clearingFilter()) {
      scheduleHeadSync(); return
    }
    const t0 = performance.now()
    let n = 0
    let unseen = 0
    const arr = bonds.value.slice()   // shallowRef:换引用才触发渲染
    let mutated = false

    for (const deltas of b.values()) {
      for (const d of deltas) {
        n++
        const i = idx.get(d.u)
        if (i === undefined) { unseen++; continue }  // 没见过的券:不凭空造行,交给 headSync 走 REST 拿完整行
        const cur = arr[i]
        if (cur.flowId != null && d.f < cur.flowId) continue // 乱序旧版本丢弃
        if (debug && d.c) e2eLat.push(Date.now() - d.c)
        const { row, chg } = applyDelta(cur, d)
        // 券名格也闪:价/量/报价方任一变化都算(价格列常在视口右侧,光闪价格格用户看不到「有更新」)
        if (row.ob !== cur.ob || row.oo !== cur.oo || row.obv !== cur.obv || row.oov !== cur.oov
            || row.obs !== cur.obs || row.oos !== cur.oos) chg.name = 0
        arr[i] = row
        if (Object.keys(chg).length) markChanged(cur.code, chg)   // 闪烁按展示行 code 取(cellCls 用 r.code)
        mutated = true
      }
    }
    if (mutated) {
      if (!scrollTop.value && !pageIndex.value) arr.sort(compareOrder)
      bonds.value = arr
      reindex()
    }
    if (unseen || mutated) scheduleHeadSync()

    if (debug) {
      const s = quote?.stats()
      stat.value = {
        latencyMs: s?.latencyMs ?? 0, batchSize: n, dispatchMs: Math.round(performance.now() - t0),
        dropped: s?.dropped ?? 0, transport: s?.transport ?? '-',
        rendered: visRows.value.length, held: bonds.value.length,
        e2e: e2eStat(),
      }
    }
    // 闪烁清理:全局只留一个在途定时器。每批都 setTimeout 会在 300/s 下堆出
    // 上百个待触发回调,白烧 CPU。
    if (mutated) scheduleBlinkExpire()
  }

  /* WS负责当前页字段更新；REST补完整快照与筛选成员，单经纪商也定时刷新。
     推送触发的补拉先防抖 1 秒,且与上一次补拉至少间隔 3 秒,高峰期不按批次打 REST。 */
  const HEAD_SYNC_MS = 1000
  const HEAD_SYNC_GAP_MS = 3000
  let headTimer: ReturnType<typeof setTimeout> | null = null
  let lastHeadSyncAt = 0
  function scheduleHeadSync() {
    if (headTimer !== null || blocked || pageHidden() || feedStopped) return
    const wait = Math.max(HEAD_SYNC_MS, lastHeadSyncAt + HEAD_SYNC_GAP_MS - Date.now())
    headTimer = setTimeout(() => { headTimer = null; void headSync() }, wait)
  }
  async function headSync() {
    if (headController || loading.value || feedStopped || blocked || pageHidden()) return
    lastHeadSyncAt = Date.now()
    const controller = new AbortController()
    headController = controller
    const request = generation, key = scopeKey()
    const valid = () => !controller.signal.aborted && request === generation && key === scopeKey() && !feedStopped
    try {
      // Consume at most two pages per tick. A larger burst resumes from the
      // server's exact composite cursor next tick, even if its boundary row moves.
      for (let i=0; i<2; i++) {
        const scan = gap
        const cursor = scan?.cursor ?? firstCursor
        const started = rowsById(bonds.value, identity)
        const page = await quoteBonds(cursor.before,cursor.uni,controller.signal)
        if (!valid()) return
        if (!page.ok) return marketFailure(page.hint,page)
        if (projectionReview.value || (projectionChanged(page) && (scan || pageIndex.value || scrollTop.value))) {
          return revalidateProjection(page)
        }
        const incoming = reconcilePage(page,started,!scan && !pageIndex.value && !scrollTop.value)
        if ((page.emptyReason || !page.total) && (pageIndex.value || scrollTop.value)) {
          applyPageMetadata(page)
          clearSel()
          updateAnchored([])
          total.value = page.total
          channelNote.value = page.emptyReason || ''
          break
        }
        if (!scrollTop.value && !pageIndex.value) {
          takePage(incoming,'replace')
          pageIndex.value = 0
          break
        }
        updateAnchored(mergeHeadRows(bonds.value, incoming.data.filter(hasRealName), headFloor, livePrefix, qt()))
        total.value = page.total
        feedHint.value = ''
        const next = cursorOf(page)
        const newFloor = scan?.newFloor ?? next
        if (!page.hasMore || !above(next,headFloor)) {
          // A previously unread row may move into an already scanned segment.
          // Revisit the range from the head until its membership covers the
          // server count less the untouched historical suffix.
          if (bonds.value.length + unreadHistory >= page.total) headFloor = newFloor
          gap = undefined
          break
        }
        if (scan && !above(cursor,next)) { marketFailure('头部行情游标未推进'); return false }
        gap = {cursor:next,newFloor}
      }
      // Revalidate only visible historical identities against the owner's filter.
      if (scrollTop.value || pageIndex.value) {
        const visible = visRows.value.slice(0,PAGE)
        if (visible.length) {
          const selected = rowSelection(visible.map(identity))
          const started = rowsById(bonds.value, identity)
          const response = await api.resolveBonds(selected,controller.signal)
          if (!valid()) return
          if (!response.ok) return marketFailure(response.hint,response)
          if (response.privateCombined !== undefined && projectionChanged(response)) {
            return revalidateProjection()
          }
          const wanted = new Set(visible.map(identity))
          const updates = rowsById(response.data, identity)
          updateAnchored(bonds.value.flatMap(row => {
            const id = identity(row), incoming = updates.get(id)
            if (incoming) return [reconcileRow(row,incoming,started.get(id))]
            return !wanted.has(id) || started.get(id) !== row ? [row] : []
          }))
        }
      }
      lastMarketSuccess = Date.now()
      await refreshBusiness()
    } catch (e) { if (valid()) return marketFailure(e instanceof Error ? e.message : '',e) }
    finally { if (headController === controller) headController = undefined }
  }
  function identity(row: BondRow) { return quoteRowId(row, qt()) }
  function rowOrder(row: BondRow) { return quoteRowCursor(row, qt()) }
  function compareOrder(a: BondRow, b: BondRow) { return compareCursors(rowOrder(a), rowOrder(b)) }
  function rowSelection(ids: string[]): Selection {
    return qt() ? { rowIds: ids, filter: filterSpec() } : { windcodes: ids, filter: filterSpec() }
  }
  function reconcileRow(current:BondRow, incoming:BondRow, started?:BondRow) {
    if (incoming.flowId === -1 && current === started) return incoming
    return mergeRestRow(current,incoming)
  }
  function reconcilePage(page:MarketPage, started:Map<string,BondRow>, latest:boolean): MarketPage {
    if (projectionChanged(page) || page.privateCombined) return page
    const live = rowsById(bonds.value, identity)
    const data = page.data.map(row => {
      const id = identity(row), current = live.get(id)
      return current ? reconcileRow(current,row,started.get(id)) : row
    })
    if (latest && aggregate() && !page.emptyReason && page.quoteConfigRevision === quoteConfigRevision) {
      const returned = new Set(data.map(identity))
      for (const [id,row] of live) {
        const prior = started.get(id)
        if (!prior || returned.has(id) || (row.flowId ?? -1) <= (prior.flowId ?? -1)) continue
        // REST omitted this identity. Only its newer public observation is vouched for.
        data.push({...row, ib:'—', io:'—', ibv:'—', iov:'—', buyMgr:'—', sellMgr:'—',
          qtFields:undefined, qtStatus:undefined, hasActiveIntent:false, intentConflicts:undefined, status:'待核对'})
      }
      if (data.length !== page.data.length || data.some((row,i)=>row.flowId !== page.data[i].flowId)) data.sort(compareOrder)
      const head = data.slice(0,PAGE)
      return {...page,data:head,total:Math.max(page.total,head.length)}
    }
    return {...page,data}
  }
  // Vue batches DOM patches. Several merges can therefore see the same DOM
  // offset; accumulate their logical offsets and let only the last patch commit.
  const pendingOffset = shallowRef<{ el:HTMLElement; dom:number; target:number; scope:string }>()
  function updateAnchored(next:BondRow[]) {
    const el = scroller.value
    const dom = el?.scrollTop ?? 0
    const top = pendingOffset.value && pendingOffset.value.el === el && pendingOffset.value.dom === dom ? pendingOffset.value.target : dom
    const index = Math.floor(top / rowHeight.value)
    const before = rows()
    bonds.value = next
    reindex()
    if (!el || top <= 0 || index >= before.length) return
    const delta = anchorShift(index, before.length, i => identity(before[i]), rows(), identity)
    if (!delta) return
    pendingOffset.value = { el, dom, target: Math.max(0, top + delta * rowHeight.value), scope: scopeKey() }
    scrollTop.value = pendingOffset.value.target
  }

  // Commit the native position in the same Vue flush as the virtual spacer,
  // even when no component render is required for the pending adjustment.
  watch(pendingOffset, adjustment => {
    if (!adjustment) return
    pendingOffset.value = undefined
    const { el, dom, target, scope } = adjustment
    if (feedStopped || scroller.value !== el || scopeKey() !== scope) return
    if (el.scrollTop === dom) {
      el.scrollTop = target
      compensatedTop = el.scrollTop === dom ? undefined : el.scrollTop
    }
    syncViewport()
  }, { flush: 'post' })
  function invalidateProjection() {
    feedEpoch++
    unsub?.(); unsub = null
    // A worker pull can already be in flight for this port when the revision changes.
    if (quote) {
      quote.dispose()
      quote = blocked ? null : newQuoteClient()
    }
    qtColumns.value = []; sourceNotice.value = ''
    onProjectionInvalidated()
  }
  function subscribeFeed() {
    unsub?.(); unsub = null
    if (!quote || blocked || feedStopped || projectionReview.value) return
    const epoch = feedEpoch, key = scopeKey()
    unsub = quote.subscribe(groups(), batch => {
      if (epoch === feedEpoch && key === scopeKey()) onBatch(batch)
    })
  }
  async function revalidateProjection(metadata?:MarketPage): Promise<boolean> {
    if (feedStopped || blocked || pageHidden()) return false
    const request = ++generation, key = scopeKey()
    headController?.abort(); headController = undefined
    pageController?.abort()
    const controller = new AbortController()
    pageController = controller
    const valid = () => request === generation && key === scopeKey() && !controller.signal.aborted && !feedStopped
    const el = scroller.value
    const review = projectionReview.value ?? {
      ids:bonds.value.map(identity), display:rows().map(identity),
      height:el?.scrollHeight ?? rows().length*rowHeight.value,
    }
    projectionReview.value = review
    invalidateProjection()
    bonds.value = []; reindex(); gap = undefined; pendingOffset.value = undefined
    loading.value = true
    feedHint.value = '正在核对当前行情权限…'
    try {
      const page = metadata ?? await quoteBonds(0,0,controller.signal)
      if (!valid()) return false
      if (!page.ok) return marketFailure(page.hint || '行情配置读取失败',page)
      const visible = new Map<string,BondRow>()
      for (let i=0; i<review.ids.length && !page.emptyReason; i+=PAGE) {
        const ids = review.ids.slice(i,i+PAGE)
        const selection = rowSelection(ids)
        const result = await api.resolveBonds(selection,controller.signal)
        if (!valid()) return false
        if (!result.ok) return marketFailure(result.hint || '行情权限核对失败',result)
        if (result.privateCombined !== page.privateCombined || result.quoteConfigRevision !== page.quoteConfigRevision)
          throw new Error(result.hint || '行情权限尚未核对完成')
        for (const row of result.data) if (hasRealName(row) && ids.includes(identity(row))) visible.set(identity(row),row)
      }
      applyPageMetadata(page)
      const top = el?.scrollTop ?? scrollTop.value
      const index = Math.min(review.display.length-1,Math.floor(top/rowHeight.value))
      bonds.value = freezeRows(review.ids.flatMap(id=>visible.has(id)?[visible.get(id)!]:[]))
      reindex()
      const delta = anchorShift(index, review.display.length, i => review.display[i], rows(), identity)
      const target = delta === undefined ? 0 : Math.max(0, top + delta * rowHeight.value)
      total.value = page.total
      unreadHistory = Math.max(0,page.total-bonds.value.length)
      channelNote.value = page.emptyReason || ''
      feedHint.value = ''
      projectionReview.value = null
      scrollTop.value = target
      await nextTick()
      if (!valid()) return false
      if (el) { el.scrollTop = target; compensatedTop = el.scrollTop; syncViewport() }
      subscribeFeed()
      await refreshBusiness()
      return valid()
    } catch (e) {
      if (valid()) return marketFailure(e instanceof Error ? e.message : '',e)
      return false
    } finally { if (valid()) loading.value = false }
  }
  function mergeRestRow(current: BondRow, incoming: BondRow): BondRow {
    if (privateCombined.value || !aggregate() || (current.flowId ?? 0) <= (incoming.flowId ?? 0)) return incoming
    // Public flowId says nothing about the owner's projection. Always take the
    // completed REST projection, while retaining newer public market/master data.
    return { ...incoming, flowId:current.flowId, quotedAt:current.quotedAt,
      ob:current.ob, oo:current.oo, obv:current.obv, oov:current.oov, obs:current.obs, oos:current.oos,
      firmness:current.firmness, clearing:current.clearing, name:current.name, term:current.term,
      bondType:current.bondType, val:current.val, valDate:current.valDate, dur:current.dur, coupon:current.coupon,
      issuer:current.issuer, issuerRating:current.issuerRating, implied:current.implied, tags:current.tags,
      nature:current.nature, industry:current.industry, prov:current.prov }
  }
  function marketFailure(hint?: string, cause?: unknown): false {
    if (isDeterministicFailure(cause)) {
      blocked = true
      if (headTimer) { clearTimeout(headTimer); headTimer = null }
      marketPoll.reschedule()
      // A revoked or invalid projection cannot continue to show cached private rows.
      generation++; pageController?.abort(); headController?.abort()
      headController = undefined; loading.value = false
      invalidateProjection()
      resetMarketPages(); clearSel()
      feedHint.value = (hint || '行情请求被拒绝') + '。已暂停补拉，请核对身份或筛选后重新读取。'
      return false
    }
    const last = lastMarketSuccess ? `；最近成功读取 ${shanghaiTime(new Date(lastMarketSuccess))}` : ''
    feedHint.value = `行情已过期：${hint || '刷新失败，保留上次成功内容'}${last}`
    return false
  }
  async function refreshLatest() { await loadFirst() }
  // 后台标签暂停补拉,回到前台立即补一次。
  // 实时推送在线且本视图由推送驱动时只做兜底补拉,与机器人监控一致;私有 QT 合并报价不走推送,仍按 3 秒。
  const pushLive = computed(() => feedLink.value?.connected === true && aggregate() && !privateCombined.value)
  const marketPoll = useVisiblePoll(() => headSync(), () => pollDelay(MARKET_CADENCE, { hidden: pageHidden(), live: pushLive.value, active: !blocked }))
  watch(pushLive, () => marketPoll.reschedule())

  let feedStopped = false
  /** 首屏只接受正式公共行情；未配置显示服务端空态，不补示例券。 */
  async function loadFirst(): Promise<boolean> { return readPage(false) }
  function quoteBonds(before: number, uni: number | string = 0, signal?: AbortSignal) {
    const filter = filterSpec()
    return api.bonds(before, PAGE, filter.groups, filter.channel, filter.broker, uni, filter, signal)
  }
  function applyPageMetadata(r:MarketPage) {
    qtColumns.value = r.qtColumns || []
    privateCombined.value = r.privateCombined === true
    quoteConfigRevision = r.quoteConfigRevision
    sourceNotice.value = r.sourceNotice || ''

  }
  function resetMarketPages() {
    gap = undefined; headFloor = firstCursor; livePrefix.clear(); unreadHistory = 0
    bonds.value = []
    total.value = 0
    hasMore.value = false
    setHistoryCursor(firstCursor)
    reindex()
  }
  function takePage(r:MarketPage, mode:'replace' | 'more') {
    if (projectionChanged(r)) {
      invalidateProjection()
      subscribeFeed()
    }
    applyPageMetadata(r)
    if (connectionRequested && !quote) connect()
    if (r.emptyReason && (mode === 'replace' || !r.total)) {
      resetMarketPages()
      channelNote.value = r.emptyReason
      feedHint.value = ''
      return
    }
    channelNote.value = ''
    const rows = freezeRows(r.data).filter(hasRealName)
    if (mode === 'more') {
      const existing = new Set(bonds.value.map(identity))
      const additions = rows.filter(row => !existing.has(identity(row)))
      bonds.value = [...bonds.value,...additions]
      unreadHistory = r.hasMore ? Math.max(0,unreadHistory-additions.length) : 0
    } else {
      bonds.value = rows
      unreadHistory = r.hasMore ? Math.max(0,r.total-rows.length) : 0
      livePrefix.clear()
      gap = undefined
      headFloor = cursorOf(r)
    }
    setHistoryCursor(cursorOf(r))
    total.value = r.total
    hasMore.value = r.hasMore
    reindex()
    feedHint.value = bonds.value.length ? '' : '当前筛选范围没有公共报价'
  }

  /** 筛选或账号范围变化:作废在途请求与全部分页状态,由页面安排重新读取。 */
  function resetScope() {
    blocked = false; marketPoll.reschedule()
    generation++; feedEpoch++; projectionReview.value = null; pendingOffset.value = undefined; loading.value = false
    pageController?.abort(); headController?.abort()
    headController = undefined
    lastMarketSuccess = 0; compensatedTop = undefined
    resetMarketPages()
    feedHint.value = '正在读取行情…'; privateCombined.value = false
    quoteConfigRevision = undefined
    qtColumns.value = []; sourceNotice.value = ''; channelNote.value = ''
    pageIndex.value = 0
  }
  /** 登录账号变化:推送客户端按新身份重建,订阅由随后的重新读取恢复。 */
  function renewClient() {
    if (!quote) return
    unsub?.(); unsub = null
    quote.dispose()
    quote = newQuoteClient()
  }
  function connect() {
    connectionRequested = true
    if (!blocked && !pageHidden() && !feedStopped && !quote) { quote = newQuoteClient(); subscribeFeed() }
  }
  function startPolling() { marketPoll.start() }
  function stop() {
    feedStopped = true; generation++; pageController?.abort(); headController?.abort(); marketPoll.stop()
    unsub?.(); quote?.dispose()
    if (headTimer) clearTimeout(headTimer)
  }

  return {
    PAGE, bonds, total, hasMore, loading, feedHint, channelNote, qtColumns, privateCombined, sourceNotice, pageIndex, beforeUni,
    projectionReview, feedLink, liveHint, stat,
    readPage, loadMore, loadFirst, refreshLatest, onScroll, headSync, scheduleHeadSync, revalidateProjection, takePage, updateAnchored,
    onBatch, applyDelta, subscribeFeed, resetScope, renewClient, connect, startPolling, stop,
    isStopped: () => feedStopped, currentGeneration: () => generation, currentEpoch: () => feedEpoch,
    pageSignal: () => pageController?.signal,
  }
}
