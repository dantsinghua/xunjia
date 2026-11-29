import type { QuoteDelta, WorkerToMainMsg, MainToWorkerMsg } from './quoteTypes'

/** 契约 §4.2:每端口每组的窗口上限,超出丢最旧并累加 dropped */
export const MAX_PENDING_PER_GROUP = 5000
/** worker 往主线程发消息的最小抽象:真 MessagePort、DedicatedWorkerGlobalScope、进程内假端口都满足 */
export interface CorePort {
  postMessage(msg: WorkerToMainMsg): void
}

/** connectPort 返回的句柄:入口把收到的主线程消息喂给 onMessage,端口消失时调 close */
export interface PortHandle {
  onMessage(msg: MainToWorkerMsg): void
  close(): void
}

/** 每个端口(= 每个标签页)的私有状态 */
export interface PortState {
  id: number
  initialized: boolean
  port: CorePort
  /** 该端口订阅的组 */
  groups: Set<string>
  /**
   * 该端口的累积窗口:group -> (bond_uni_code -> 最新 delta)。
   * 为什么按端口而不是全局只留一份:各标签页各自 pull、各自清窗口。
   * 如果窗口共享,A 标签 pull 完清空,B 标签这一轮就丢数据了。
   * 代价是后台标签(不 pull)的窗口会一直涨 —— 这正是背压上限存在的理由。
   */
  pending: Map<string, Map<string, QuoteDelta>>
  /** 本窗口内因背压丢弃的条数,随 BATCH 回给主线程后清零 */
  dropped: number
}

export function bufferBatch(st: PortState, group: string, items: QuoteDelta[]): number {
  let stale = 0
  let pend = st.pending.get(group)
  if (!pend) { pend = new Map(); st.pending.set(group, pend) }
  for (const d of items) {
    const cur = pend.get(d.u)
    let next = d
    if (cur) {
      // 同一只券已在窗口里:只保留最大 flow_id(last-write-wins)。
      // 版本不新的直接忽略 —— 这是去重,不是背压丢弃,不计入 dropped。
      if (cur.f >= d.f) { stale++; continue }
      // 先 delete 再 set,让这只券挪到 Map 尾部(最新)。
      // 这样 Map 的迭代顺序 = "最久没更新 → 最近更新",背压淘汰时 keys().next() 拿到的就是最该丢的那只。
      pend.delete(d.u)
      // 字段级合并而非整体替换:delta 字段都是可选的,若新一条恰好缺某字段,整体替换会把上一条的值抹掉。
      next = { ...cur, ...d }
    } else if (pend.size >= MAX_PENDING_PER_GROUP) {
      // 背压:窗口满了(典型场景是后台标签长时间不 pull)。
      // 策略是丢"最旧"而不是丢"最新"或拒收:行情是状态量不是事件流,
      // 用户切回来时要的是每只券的最新价,最旧那条大概率早已被更新的行覆盖了语义;
      // 丢最新则会让用户看到过期价格。丢掉的条数累计给主线程,>0 即告警(契约 §6)。
      const oldest = pend.keys().next().value as string
      pend.delete(oldest)
      st.dropped++
    }
    pend.set(d.u, next)
  }
  return stale
}

/**
 * 为什么是主线程 pull 而不是 worker push:
 *   push 的节奏由行情决定,高峰期每秒几十批,主线程每收一批就得跑一次 upsert+render,
 *   这正是事故根源(每条 WS 一次渲染 → 130% CPU)。
 *   pull 把节奏交给消费者:主线程每 500ms 拿一次"这段时间每只券的最终状态",
 *   渲染频率被硬性封顶在 2Hz;标签页隐藏时干脆不拉,worker 这边只是内存里多攒几条,主线程零开销。
 */
export function pullPort(st: PortState, requestTime: number) {
  const notification = new Map<string, QuoteDelta[]>()
  for (const [g, pend] of st.pending) {
    if (pend.size) notification.set(g, [...pend.values()])
  }
  // 回完即清空窗口。用新建 Map 代替 clear():发出去的 notification 与新窗口零共享,
  // 主线程兜底模式(无结构化克隆,对象按引用传递)下也不会出现"主线程还在遍历、worker 已在往里写"的交叉。
  st.pending = new Map()
  const dropped = st.dropped
  st.dropped = 0
  st.port.postMessage({ type: 'BATCH', requestTime, workerSendTime: Date.now(), notification, dropped })
}
