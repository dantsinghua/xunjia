import { QuoteCore } from './quoteCore'
import type { ConnectionIdentifiers, MainToWorkerMsg, QuoteTransport, WorkerToMainMsg } from './quoteTypes'

export interface Transport {
  kind: QuoteTransport
  post(m: MainToWorkerMsg): void
  dispose(): void
}

/**
 * 第 3 级:主线程直连 WS。
 * 和 quoteStream 的本质区别:WS 消息不再直达业务回调,而是进同一个 QuoteCore 的累积窗口,
 * 主线程仍按 500ms pull —— 渲染频率上限、去重、背压、隐藏暂停全都保留,只是解析 JSON 这点开销回到了主线程。
 * "端口"是进程内的假端口:postMessage 用 queueMicrotask 异步派发,模拟真 worker 的消息语义(不会在调用栈内重入)。
 */
function mainThread(onMessage: (m: WorkerToMainMsg) => void): Transport {
  const core = new QuoteCore()
  const handle = core.connectPort({ postMessage: m => queueMicrotask(() => onMessage(m)) })
  return {
    kind: 'main-thread',
    post: m => queueMicrotask(() => handle.onMessage(m)),
    dispose: () => { handle.close(); core.dispose() },
  }
}

/**
 * 第 1 级:SharedWorker,跨标签共享一条 WS。
 *
 * Vite 6 的坑,必须写成这个字面量形状:
 *   new SharedWorker(new URL('./quoteWorker.ts', import.meta.url), { type: 'module', ... })
 * Vite 靠静态分析识别 `new (Shared)Worker(new URL(字面量, import.meta.url), {字面量对象})`,
 * URL 提到变量里、或 options 不是对象字面量,worker 就不会被单独打包,运行时只会拿到一个普通资源地址。
 *
 * `type: 'module'` 在 dev 下是必需的(Vite dev 直接以 ESM 形式提供 worker 源码,里面有 import),
 * 但 module 型 SharedWorker 的浏览器支持比 module 型 Worker 更窄(Firefox 直到 2024 年底才支持,
 * Safari 16 才重新有 SharedWorker),不支持的浏览器要么构造即抛、要么静默 onerror ——
 * 两种都被 handshake 兜住并降到下一级。生产构建时 Vite 默认把 worker 打成自包含的 iife 单文件,
 * 以 module 方式加载一个没有 import 的脚本没有任何问题,所以 type:'module' 在生产也保留。
 */
function workerTransport(
  kind: 'shared-worker' | 'worker', userScope: string,
  onMessage: (message: WorkerToMainMsg) => void, onError: (e: unknown) => void,
): Transport {
  const name = `xunjia-quote:${userScope}`
  const worker = kind === 'shared-worker'
    ? new SharedWorker(new URL('./quoteWorker.ts', import.meta.url), { type: 'module', name })
    : new Worker(new URL('./quoteWorker.ts', import.meta.url), { type: 'module', name })
  // 共享端只关闭本标签的 port；专用 Worker 独占实例，释放时终止。
  const port = 'port' in worker ? worker.port : worker
  worker.onerror = onError
  port.onmessage = e => onMessage(e.data)
  if ('port' in worker) worker.port.start()
  return {
    kind,
    post: m => port.postMessage(m),
    dispose() {
      port.onmessage = null
      worker.onerror = null
      if ('port' in worker) worker.port.close()
      else worker.terminate()
    },
  }
}

/**
 * 等第一条消息的通用握手。构造成功后发 INIT,worker 立即回 STAT。
 * settle 之前 onerror / 超时 → reject;settle 之后 onerror → onFatal 降级。
 */
export function openQuoteTransport(
  kind: QuoteTransport, identifiers: ConnectionIdentifiers, timeoutMs: number,
  onMessage: (message: WorkerToMainMsg) => void, onFatal: (error: string) => void,
): Promise<Transport> {
  if (kind === 'shared-worker' && typeof SharedWorker !== 'function') return Promise.reject(new Error('浏览器没有 SharedWorker'))
  if (kind === 'worker' && typeof Worker !== 'function') return Promise.reject(new Error('浏览器没有 Worker'))
  return new Promise((resolve, reject) => {
    let settled = false
    let transport: Transport | null = null
    const timer = setTimeout(() => {
      if (settled) return
      settled = true
      transport?.dispose()
      reject(new Error(`${timeoutMs}ms 内未收到 worker 握手`))
    }, timeoutMs)
    function receive(message: WorkerToMainMsg) {
      if (!settled) {
        settled = true
        clearTimeout(timer)
        resolve(transport!)
      }
      onMessage(message)
    }
    function fail(error: unknown) {
      if (settled) { onFatal(errorText(error)); return }
      settled = true
      clearTimeout(timer)
      transport?.dispose()
      reject(error instanceof Error ? error : new Error(errorText(error)))
    }
    try {
      transport = kind === 'main-thread' ? mainThread(receive) : workerTransport(kind, identifiers.userScope, receive, fail)
    } catch (error) {
      settled = true
      clearTimeout(timer)
      reject(error)
      return
    }
    transport.post({ type: 'INIT_CONNECTIONS', identifiers: { ...identifiers } })
  })
}

function errorText(e: unknown): string {
  if (e instanceof Error) return e.message
  if (e && typeof e === 'object') {
    const ev = e as { message?: unknown; filename?: unknown; lineno?: unknown }
    if (typeof ev.message === 'string' && ev.message) return `${ev.message}${ev.filename ? ` @ ${String(ev.filename)}:${String(ev.lineno)}` : ''}`
    // SharedWorker 加载失败时 ErrorEvent 往往是空的(浏览器出于安全不给细节)
    return '(worker error,浏览器未给出细节)'
  }
  return String(e)
}
