/**
 * 实时行情管线 · worker 侧核心逻辑(环境无关)
 *
 * 为什么单独抽成一个模块而不直接写在 quoteWorker.ts 里:
 *   三级降级(契约 §7)的第 3 级是"主线程直连 WS,保留 500ms pull 语义"。
 *   如果累积/去重/背压/引用计数这套逻辑只活在 worker 入口文件里,主线程兜底就得再抄一份,
 *   两份代码迟早分叉。所以把核心做成一个只依赖 WebSocket/fetch/setTimeout 的类,
 *   worker 入口(SharedWorker / Worker)和主线程兜底都 new 同一个 QuoteCore,
 *   区别仅在于"端口"是真 MessagePort 还是进程内的假端口。
 *
 * 本文件禁止碰 window / document —— 它会被 Vite 打进 worker bundle。
 */
import { appPath } from './appBase'
import { bufferBatch, pullPort, type CorePort, type PortHandle, type PortState } from './quotePortBuffer'
import type {
  BondStatic, QuoteDelta, GatewayInMsg, GatewayOutMsg,
  MainToWorkerMsg, WorkerToMainMsg, WorkerStat, ConnectionIdentifiers,
} from './quoteTypes'

export { MAX_PENDING_PER_GROUP } from './quotePortBuffer'
/** 心跳间隔;超过 2 个心跳没收到任何网关消息视为半开连接,主动断掉走重连 */
export const HEARTBEAT_MS = 30_000
/** 断线指数退避:1s→2s→4s→8s→上限 15s,±20% 抖动;连上后归零 */
const BACKOFF_MS = [1000, 2000, 4000, 8000, 15000]
const jittered = (attempt: number) => Math.round(BACKOFF_MS[Math.min(attempt, BACKOFF_MS.length - 1)] * (0.8 + Math.random() * 0.4))
/** 网关拒绝令牌(4401)或来源(4403):重连只会带同一令牌再被拒。 */
export const AUTH_REJECTED_CLOSE = 4401
export const ORIGIN_REJECTED_CLOSE = 4403

export type { CorePort, PortHandle } from './quotePortBuffer'

export class QuoteCore {
  private ports = new Map<number, PortState>()
  private nextPortId = 1

  /** 组 -> 持有该组的端口集合。引用计数就是 Set 的 size，分发直接使用端口。 */
  private groupRefs = new Map<string, Set<PortState>>()

  private ws: WebSocket | null = null
  private wsState: WorkerStat['wsState'] = 'idle'
  private wsUrl: string | null = null
  private staticBase = appPath('/api/bond-static')
  private authToken = ''
  private userScope = ''
  private authenticated = false
  /** 当前令牌已被网关拒绝;换新令牌(重新 INIT)前不再重连 */
  private rejected = false
  private staticGeneration = 0
  private retry = 0
  private reconnects = 0
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null
  private heartbeatTimer: ReturnType<typeof setInterval> | null = null
  private lastRx = 0
  private closed = false

  private rxBatches = 0
  private rxItems = 0
  private staleItems = 0

  private staticMap = new Map<string, BondStatic>()
  private staticVersions = new Map<string, number>()
  private staticState: WorkerStat['staticState'] = 'idle'
  private staticRetry = 0
  private staticTimer: ReturnType<typeof setTimeout> | null = null
  /** 静态表首轮加载结束(成功或失败)前到达的 CACHE_REQUEST 先排队 */
  private staticWaiters: Array<() => void> = []
  private staticWarned = false

  /* ------------------------------------------------------------------ */
  /*                            端口生命周期                              */
  /* ------------------------------------------------------------------ */

  connectPort(port: CorePort): PortHandle {
    const st: PortState = { id: this.nextPortId++, initialized:false, port, groups: new Set(), pending: new Map(), dropped: 0 }
    this.ports.set(st.id, st)
    return {
      onMessage: (msg) => this.handle(st, msg),
      close: () => this.detachPort(st),
    }
  }

  /** 端口离开:释放它持有的全部组引用,归零的组向网关 unsub;没端口了就把连接也收掉 */
  private detachPort(st: PortState) {
    if (!this.ports.has(st.id)) return
    this.ports.delete(st.id)
    this.releaseGroups(st, [...st.groups])
    st.pending = new Map()
    if (this.ports.size === 0) {
      // 没人听了还挂着长连接只是白占网关一个 fd。下一个端口 INIT 时会重新连。
      this.teardownSocket()
      this.staticGeneration++; this.staticMap.clear(); this.staticVersions.clear(); this.staticState = 'idle'
      this.authToken = ''; this.userScope = ''
      this.cancelStaticRetry()
    }
  }

  /** 整个核心销毁(主线程兜底模式 dispose 时用;真 worker 由浏览器直接杀,不需要) */
  dispose() {
    this.closed = true
    for (const st of [...this.ports.values()]) this.detachPort(st)
    this.teardownSocket()
    this.cancelStaticRetry()
  }

  /* ------------------------------------------------------------------ */
  /*                        主线程 → worker 消息                          */
  /* ------------------------------------------------------------------ */

  private handle(st: PortState, msg: MainToWorkerMsg) {
    if (!this.ports.has(st.id) || (!st.initialized && msg.type !== 'INIT_CONNECTIONS' && msg.type !== 'CLOSE')) return
    switch (msg.type) {
      case 'INIT_CONNECTIONS': return this.init(st, msg.identifiers)
      case 'JOIN_GROUP': return this.joinGroups(st, msg.groups)
      case 'LEAVE_GROUP': return this.releaseGroups(st, msg.groups)
      case 'PULL': return pullPort(st, msg.requestTime)
      case 'CACHE_REQUEST': return this.cacheRequest(st, msg.reqId, msg.codes)
      case 'CLOSE': return this.detachPort(st)
    }
  }

  private init(st: PortState, ids: ConnectionIdentifiers) {
    if (!ids.authToken || !ids.userScope || (this.userScope && this.userScope !== ids.userScope)) {
      st.port.postMessage({ type:'ERROR', at:Date.now(), message:'行情身份不匹配或未登录' })
      this.detachPort(st)
      return
    }
    if (this.authToken !== ids.authToken) {
      this.teardownSocket()
      this.authToken = ids.authToken
      this.rejected = false; this.retry = 0
      this.staticGeneration++; this.staticState = 'idle'
      this.cancelStaticRetry()
    }
    st.initialized = true
    this.userScope = ids.userScope
    if (!this.wsUrl) {
      this.wsUrl = ids.wsUrl || defaultWsUrl()
      if (ids.staticBase) this.staticBase = appPath(ids.staticBase)
    }
    if (this.rejected) st.port.postMessage({ type: 'AUTH_FAILED', at: Date.now() })
    this.ensureSocket()
    this.ensureStatic()
    // 立刻回一条 STAT 当握手:主线程用"收到第一条消息"判定这一级传输层可用(见 quoteClient 的三级降级)
    st.port.postMessage({ type: 'STAT', stat: this.snapshot() })
  }

  /* ------------------------------------------------------------------ */
  /*                       组订阅 · 引用计数                              */
  /* ------------------------------------------------------------------ */

  /**
   * 为什么要引用计数:SharedWorker 下一条 WS 服务 N 个标签页。
   * 标签 A、B 都看 bond-all,A 关掉时若直接向网关 unsub,B 的行情就断了。
   * 所以组的订阅状态 = "还有没有任何端口要它",最后一个端口退订才真正发 unsub。
   */
  private joinGroups(st: PortState, groups: string[]) {
    const fresh: string[] = []
    for (const g of groups) {
      if (st.groups.has(g)) continue
      st.groups.add(g)
      let refs = this.groupRefs.get(g)
      if (!refs) { refs = new Set(); this.groupRefs.set(g, refs); fresh.push(g) }
      refs.add(st)
    }
    if (fresh.length) this.send({ op: 'sub', groups: fresh })
  }

  private releaseGroups(st: PortState, groups: string[]) {
    const gone: string[] = []
    for (const g of groups) {
      if (!st.groups.delete(g)) continue
      // 退订的组在本端口窗口里残留的增量没人要了,顺手清掉,免得下次再订同一组时先吐一堆陈旧数据
      st.pending.delete(g)
      const refs = this.groupRefs.get(g)
      if (!refs) continue
      refs.delete(st)
      if (refs.size === 0) { this.groupRefs.delete(g); gone.push(g) }
    }
    if (gone.length) this.send({ op: 'unsub', groups: gone })
  }

  /* ------------------------------------------------------------------ */
  /*                     累积 · 去重 · 背压(契约 §4.2)                    */
  /* ------------------------------------------------------------------ */

  private onGatewayBatch(group: string, items: QuoteDelta[]) {
    for (const d of items) {
      if (d.s?.bond_uni_code === d.u && d.f >= (this.staticVersions.get(d.u) ?? -1)) {
        this.putStatic(d.s); this.staticVersions.set(d.u, d.f)
      }
    }
    this.rxBatches++
    this.rxItems += items.length
    const refs = this.groupRefs.get(group)
    if (!refs) return // 刚 unsub 完网关还在推的尾巴,直接丢
    for (const st of refs) this.staleItems += bufferBatch(st, group, items)
  }

  /* ------------------------------------------------------------------ */
  /*                        网关 WebSocket 连接                           */
  /* ------------------------------------------------------------------ */

  private ensureSocket() {
    if (this.closed || this.rejected || this.ws || this.reconnectTimer || !this.wsUrl) return
    this.connect()
  }

  private connect() {
    if (this.closed || !this.wsUrl) return
    this.wsState = 'connecting'
    let ws: WebSocket
    try {
      ws = new WebSocket(this.wsUrl)
    } catch (e) {
      this.broadcast({ type: 'ERROR', at: Date.now(), message: String(e) })
      this.scheduleReconnect()
      return
    }
    this.ws = ws
    ws.onopen = () => {
      if (this.ws !== ws) return
      this.authenticated = false
      this.send({ op:'auth', token:this.authToken })
    }
    ws.onmessage = (ev) => {
      if (this.ws !== ws) return
      this.lastRx = Date.now()
      let m: GatewayInMsg
      try { m = JSON.parse(String(ev.data)) as GatewayInMsg } catch { return } // 脏包丢掉,不影响流
      if (m.op === 'auth') {
        if (!m.ok) { this.rejectAuth(); return }
        this.authenticated = true; this.wsState = 'open'; this.retry = 0
        const groups = [...this.groupRefs.keys()]
        if (groups.length) this.send({op:'sub',groups})
        this.startHeartbeat()
        this.broadcast({type:'OPEN',at:Date.now()}); this.broadcastStat()
        return
      }
      if (!this.authenticated) return
      if (m.op === 'batch' && Array.isArray(m.items)) this.onGatewayBatch(m.group, m.items)
      // pong 只用来刷新 lastRx,没别的事
    }
    ws.onerror = () => {
      // 浏览器出于安全不给 error 细节,统一在 onclose 里处理;这里只保证 close 一定触发
      if (this.ws === ws) ws.close()
    }
    ws.onclose = (ev) => {
      if (this.ws !== ws) return
      if (ev.code === AUTH_REJECTED_CLOSE) { this.rejectAuth(); return }
      this.ws = null
      this.authenticated = false
      this.wsState = 'closed'
      this.stopHeartbeat()
      const stop = this.closed || this.ports.size === 0 || ev.code === ORIGIN_REJECTED_CLOSE
      const retryInMs = stop ? 0 : this.scheduleReconnect()
      this.broadcast({ type: 'CLOSE', at: Date.now(), code: ev.code, reason: ev.reason, retryInMs })
      this.broadcastStat()
    }
  }

  private rejectAuth() {
    this.teardownSocket()
    this.rejected = true
    this.wsState = 'closed'
    this.broadcast({ type: 'AUTH_FAILED', at: Date.now() })
    this.broadcastStat()
  }

  /** 返回下一次重连的等待毫秒数 */
  private scheduleReconnect(): number {
    if (this.closed || this.rejected || this.reconnectTimer) return 0
    const wait = jittered(this.retry)
    this.retry++
    this.reconnects++
    // 退避而不是固定 3s 狂连:后端没起(另一个 agent 并行开发中)时,这里每 15s 才试一次,控制台不会被刷屏
    this.reconnectTimer = setTimeout(() => { this.reconnectTimer = null; this.connect() }, wait)
    return wait
  }

  private teardownSocket() {
    if (this.reconnectTimer) { clearTimeout(this.reconnectTimer); this.reconnectTimer = null }
    this.stopHeartbeat()
    this.authenticated = false
    const ws = this.ws
    this.ws = null
    this.wsState = 'idle'
    if (ws) {
      ws.onopen = ws.onmessage = ws.onerror = ws.onclose = null
      try { ws.close() } catch { /* 已关 */ }
    }
  }

  private send(m: GatewayOutMsg) {
    // 没连上时不用排队:onopen 会按 groupRefs 全量补 sub,unsub 的组既然已经不在 groupRefs 里自然也不会补
    if (this.ws && this.ws.readyState === WebSocket.OPEN && (m.op === 'auth' || this.authenticated)) {
      try { this.ws.send(JSON.stringify(m)) } catch { /* 发送失败等 onclose 走重连 */ }
    }
  }

  private startHeartbeat() {
    this.stopHeartbeat()
    this.heartbeatTimer = setInterval(() => {
      if (!this.ws) return
      if (Date.now() - this.lastRx > HEARTBEAT_MS * 2) {
        // 半开连接:TCP 没断但对端已死,不主动踢的话 onclose 永远不来
        this.ws.close()
        return
      }
      this.send({ op: 'ping' })
      this.broadcastStat()
    }, HEARTBEAT_MS)
  }

  private stopHeartbeat() {
    if (this.heartbeatTimer) { clearInterval(this.heartbeatTimer); this.heartbeatTimer = null }
  }

  /* ------------------------------------------------------------------ */
  /*                     静态信息缓存(契约 §2.3)                          */
  /* ------------------------------------------------------------------ */

  private cancelStaticRetry() {
    if (this.staticTimer) { clearTimeout(this.staticTimer); this.staticTimer = null }
  }

  private ensureStatic() {
    if (this.staticState !== 'idle') return
    this.loadStaticAll()
  }

  private async loadStaticAll() {
    const request = this.staticGeneration
    const versions = new Map(this.staticVersions)
    this.staticState = 'loading'
    try {
      const r = await fetch(`${this.staticBase}/all`, {headers:this.authHeaders()})
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      const body = await r.json() as { ok?: boolean; data?: unknown }
      if (!body || body.ok !== true || !Array.isArray(body.data)) throw new Error('bad shape')
      if (request !== this.staticGeneration || this.closed || !this.ports.size) return
      for (const raw of body.data) {
        const code = (raw as BondStatic)?.bond_uni_code
        if (this.staticVersions.get(code) === versions.get(code)) this.putStatic(raw)
      }
      this.staticState = 'ready'
      this.staticRetry = 0
      this.flushStaticWaiters()
    } catch (e) {
      if (request !== this.staticGeneration || this.closed || !this.ports.size) return
      this.staticState = 'failed'
      if (!this.staticWarned) {
        this.staticWarned = true
        console.warn('[quote] 静态表 /api/bond-static/all 拉取失败,将退避重试:', String(e))
      }
      // 首轮失败也要放行等待者:让主线程拿到空 Map 先渲染,别把页面卡死在"等静态表"
      this.flushStaticWaiters()
      const wait = jittered(this.staticRetry++)
      this.staticTimer = setTimeout(() => { this.staticTimer = null; if (!this.closed) void this.loadStaticAll() }, wait)
    }
  }

  private putStatic(raw: unknown) {
    if (!raw || typeof raw !== 'object') return
    const r = raw as Record<string, unknown>
    const code = r.bond_uni_code
    if (typeof code !== 'string' || !code) return
    const row = { ...r } as unknown as BondStatic
    // 库里 tags 是 JSON 字符串,统一在这里 parse 一次,主线程拿到就是数组
    if (typeof r.tags === 'string') {
      try { row.tags = JSON.parse(r.tags) as string[] } catch { row.tags = [] }
    }
    this.staticMap.set(code, row)
  }

  private flushStaticWaiters() {
    const ws = this.staticWaiters
    this.staticWaiters = []
    for (const w of ws) w()
  }

  private cacheRequest(st: PortState, reqId: number, codes?: string[]) {
    const respond = () => this.respondCache(st, reqId, codes)
    if (this.staticState === 'idle' || this.staticState === 'loading') this.staticWaiters.push(respond)
    else void respond()
  }

  private authHeaders() { return { Authorization:`Bearer ${this.authToken}` } }

  private async respondCache(st: PortState, reqId: number, codes?: string[]) {
    const request = this.staticGeneration
    let data: Map<string, BondStatic>
    if (!codes) {
      // 整表:拷一份而不是直接发 staticMap —— 主线程兜底模式下没有结构化克隆,直接发等于把内部缓存暴露出去被改
      data = new Map(this.staticMap)
    } else {
      data = new Map()
      const missing: string[] = []
      for (const c of codes) {
        const row = this.staticMap.get(c)
        if (row) data.set(c, row); else missing.push(c)
      }
      // 缓存里没有的(新上市的券)按需补拉一次;失败就只回已有的
      if (missing.length && this.staticState === 'ready') {
        try {
          const r = await fetch(`${this.staticBase}?codes=${encodeURIComponent(missing.join(','))}`, {headers:this.authHeaders()})
          const body = await r.json() as { ok?: boolean; data?: unknown }
          if (request !== this.staticGeneration || this.closed || !this.ports.has(st.id)) return
          if (r.ok && body?.ok === true && Array.isArray(body.data)) {
            for (const raw of body.data) {
              if (!this.staticVersions.has((raw as BondStatic)?.bond_uni_code)) this.putStatic(raw)
            }
            for (const c of missing) { const row = this.staticMap.get(c); if (row) data.set(c, row) }
          }
        } catch { /* 网络抖动,回已有的 */ }
      }
    }
    if (!this.ports.has(st.id)) return
    st.port.postMessage({ type: 'CACHE_RESPONSE', reqId, data, complete: this.staticState === 'ready' })
  }

  /* ------------------------------------------------------------------ */
  /*                              埋点                                  */
  /* ------------------------------------------------------------------ */

  snapshot(): WorkerStat {
    return {
      at: Date.now(),
      wsState: this.wsState,
      reconnects: this.reconnects,
      rxBatches: this.rxBatches,
      rxItems: this.rxItems,
      staleItems: this.staleItems,
      groups: [...this.groupRefs.keys()],
      ports: this.ports.size,
      staticState: this.staticState,
      staticSize: this.staticMap.size,
    }
  }

  private broadcastStat() {
    this.broadcast({ type: 'STAT', stat: this.snapshot() })
  }

  private broadcast(msg: WorkerToMainMsg) {
    for (const st of this.ports.values()) {
      try { st.port.postMessage(msg) } catch { /* 端口已死,等 CLOSE / close 事件清理 */ }
    }
  }
}

/** worker 里 `location` 是 worker 脚本的 URL,同源,所以 host 就是页面的 host */
function defaultWsUrl(): string {
  const loc = (globalThis as { location?: { protocol: string; host: string } }).location
  if (!loc) return 'ws://127.0.0.1:8120/ws/quote'
  const proto = loc.protocol === 'https:' ? 'wss:' : 'ws:'
  return `${proto}//${loc.host}${appPath('/ws/quote')}`
}
