import type { BondsResp } from '../api/contracts'
import type { BondRow } from './types'

export type Cursor = { before: number; uni: number | string }
export const firstCursor: Cursor = { before: 0, uni: 0 }
export const cursorOf = (page: BondsResp): Cursor => ({ before: page.nextBefore, uni: page.nextUni ?? 0 })

export function above(cursor: Cursor, floor: Cursor) {
  return cursor.before > floor.before || (cursor.before === floor.before && String(cursor.uni) > String(floor.uni))
}

export function quoteRowId(row: BondRow, qt: boolean) { return qt ? row.rowId || row.code : row.code }
export function quoteRowCursor(row: BondRow, qt: boolean): Cursor {
  return { before: row.flowId ?? 0, uni: qt ? quoteRowId(row, true) : row.bondUniCode || row.code }
}
export function compareCursors(left: Cursor, right: Cursor) {
  if (above(left, right)) return -1
  return above(right, left) ? 1 : 0
}

export function rowsById(rows: readonly BondRow[], id: (row: BondRow) => string) {
  const result = new Map<string, BondRow>()
  for (const row of rows) result.set(id(row), row)
  return result
}

export function mergeHeadRows(current: BondRow[], incoming: BondRow[], floor: Cursor, livePrefix: Set<string>, qt: boolean) {
  const id = (row: BondRow) => quoteRowId(row, qt)
  const updates = rowsById(incoming, id)
  const existing = new Set(current.map(id))
  // 补头的响应可能延伸到未读历史；只有原头部下界以上的新行进入前缀。
  const prefix = [...updates.values()].filter(row => !existing.has(id(row)) && above(quoteRowCursor(row, qt), floor))
  for (const row of prefix) livePrefix.add(id(row))
  const history: BondRow[] = []
  for (const old of current) {
    const row = updates.get(id(old)) ?? old
    if (livePrefix.has(id(row))) prefix.push(row)
    else history.push(row)
  }
  prefix.sort((a, b) => compareCursors(quoteRowCursor(a, qt), quoteRowCursor(b, qt)))
  return [...prefix, ...history]
}

// 锚点被过滤时优先取后继；后继都已消失才向前找。返回相对原行的位移。
export function anchorShift(index: number, count: number, previousId: (i: number) => string,
  current: readonly BondRow[], id: (row: BondRow) => string): number | undefined {
  if (index < 0 || index >= count) return
  const positions = new Map<string, number>()
  current.forEach((row, i) => positions.set(id(row), i))
  for (let i = index; i < count; i++) {
    const at = positions.get(previousId(i))
    if (at !== undefined) return at - index
  }
  for (let i = index - 1; i >= 0; i--) {
    const at = positions.get(previousId(i))
    if (at !== undefined) return at - index
  }
}
