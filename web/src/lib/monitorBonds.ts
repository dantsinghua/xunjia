import type { CpBond } from './types'

/** The desk uses the current China business date, independent of the browser timezone. */
const dayFormatter = new Intl.DateTimeFormat('en-CA', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
})
export function monitorTradeDay(now: Date = new Date()): string {
  const parts = dayFormatter.formatToParts(now)
  const part = (name: string) => parts.find(value => value.type === name)?.value || ''
  return `${part('year')}-${part('month')}-${part('day')}`
}

/** Business status is authoritative. Receipt latency and pause controls do not hide an open inquiry. */
export function isCurrentInquiry(bond: CpBond, _day?: string): boolean {
  return bond.stage === '询价中'
}

/** A paused open member keeps its explicit recovery action without leaving the board. */
export function canResumeInquiry(bond: CpBond, _day?: string): boolean {
  return isCurrentInquiry(bond) && bond.groupState === 'OPEN'
    && bond.groupSendAllowed !== false && bond.memberSendAllowed === false && !!bond.sessionId
}
