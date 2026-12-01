/** 交互防误触:输入法上屏、二次确认文案、聊天自动滚动与调试开关的判定。 */

/** 中文输入法选词时的回车只是上屏,不能当成发送。 */
export function isImeComposing(event: Pick<KeyboardEvent, 'isComposing' | 'keyCode'>): boolean {
  return event.isComposing === true || event.keyCode === 229
}

export interface ConfirmOptions { title: string; content: string; okText: string; danger?: boolean }
interface ModalApi { confirm(options: Record<string, unknown>): unknown }
/** 关闭、取消或按 Esc 都视为不执行。 */
export function confirmAction(modal: ModalApi | undefined, options: ConfirmOptions): Promise<boolean> {
  if (!modal) return Promise.resolve(false)
  return new Promise(resolve => {
    modal.confirm({
      title: options.title, content: options.content, okText: options.okText, cancelText: '取消',
      okButtonProps: options.danger ? { danger: true } : undefined,
      onOk: () => resolve(true), onCancel: () => resolve(false),
    })
  })
}

/** 全选按服务端谓词作用于全部命中,与当前页可见行数无关。 */
export function selectionScopeText(selectAll: boolean, count: number): string {
  return selectAll ? `以服务端命中为准共 ${count} 只债券` : `已勾选的 ${count} 只债券`
}
export function stopRfqConfirm(selectAll: boolean, count: number): ConfirmOptions {
  return {
    title: '停止询价', okText: '确认停止', danger: true,
    content: `将停止${selectionScopeText(selectAll, count)}的询价。${selectAll ? '全选按当前筛选在服务端解析，可能包含本页未展示的券。' : ''}未决指令继续对账。`,
  }
}
export function applyFloorConfirm(count: number, label: string): ConfirmOptions {
  return {
    title: '调整底价', okText: '确认调整',
    content: `将对以服务端命中为准共 ${count} 只债券保存底价 ${label}。全选按当前筛选在服务端解析，可能包含本页未展示的券。`,
  }
}
export function botToggleConfirm(turnOn: boolean): ConfirmOptions {
  return turnOn
    ? { title: '启动机器人', okText: '确认启动', content: '将恢复本人全部已授权询价的自动发送。' }
    : { title: '停止机器人', okText: '确认停止', danger: true, content: '将暂停本人全部询价的自动发送；接收与分析继续。' }
}
export function withdrawConfirm(bondName: string): ConfirmOptions {
  return {
    title: '主动撤价', okText: '确认撤价', danger: true,
    content: `将停止「${bondName}」所在券组对全部对手的后续发送；不会向对手发送撤价消息，未决指令继续对账。`,
  }
}
export function handoffConfirm(scope: string): ConfirmOptions {
  return {
    title: '人工介入', okText: '确认接管',
    content: `将暂停${scope}的机器人发送，由你人工处理；接收与分析继续。`,
  }
}
export function collectorSwitchConfirm(label: string): ConfirmOptions {
  return {
    title: '切换采集端', okText: '确认切换',
    content: `将把当前采集端切换为「${label}」。意向询价与机器人监控随之改用该账号收发，已勾选的询价请重新确认。`,
  }
}
export function channelSwitchConfirm(label: string): ConfirmOptions {
  return {
    title: '切换主用通道', okText: '确认切换',
    content: `将把「${label}」设为主用收发通道。切换后需重新确认询价授权再启动。`,
  }
}

export interface ChatScrollState { cpChanged: boolean; browsingOlder: boolean; nearBottom: boolean; previousLastId: string; nextLastId: string }
/** 换对手跳到底;浏览旧页或用户已上翻时不打扰;只有最后一条变了才跟随。 */
export function shouldFollowChat(state: ChatScrollState): boolean {
  if (state.browsingOlder) return false
  if (state.cpChanged) return true
  return state.nearBottom && state.nextLastId !== state.previousLastId
}
export function isNearBottom(box: Pick<HTMLElement, 'scrollTop' | 'clientHeight' | 'scrollHeight'>, threshold = 48): boolean {
  return box.scrollHeight - box.scrollTop - box.clientHeight <= threshold
}

/** 轮询结果与当前内容逐项相同就沿用旧数组,避免无谓的重算和滚动。 */
export function sameJsonList(current: readonly unknown[] | undefined, next: readonly unknown[]): boolean {
  return !!current && current.length === next.length && current.every((item, i) => JSON.stringify(item) === JSON.stringify(next[i]))
}
/** 以业务字段生成列表 key;字段完全相同的行按出现次序追加序号,不依赖数组下标。 */
export function stableRowKeys(bases: string[]): string[] {
  const seen = new Map<string, number>()
  return bases.map(base => {
    const n = (seen.get(base) ?? 0) + 1
    seen.set(base, n)
    return n === 1 ? base : `${base}#${n}`
  })
}

/** 生产默认关闭调试埋点;哈希路由下参数在 # 之后。 */
export function isDebugLocation(search = '', hash = ''): boolean {
  const query = (text: string) => new URLSearchParams(text.includes('?') ? text.slice(text.indexOf('?') + 1) : '')
  const enabled = (params: URLSearchParams) => params.has('debug') && params.get('debug') !== '0'
  return enabled(query(search)) || enabled(query(hash))
}
export function debugEnabled(): boolean {
  if ((import.meta as { env?: { DEV?: boolean } }).env?.DEV) return true
  const loc = (globalThis as { location?: { search?: string; hash?: string } }).location
  return isDebugLocation(loc?.search, loc?.hash)
}
