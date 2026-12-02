import { test } from 'node:test'
import assert from 'node:assert/strict'
import { monitorTradeDay, isCurrentInquiry, canResumeInquiry } from '../src/lib/monitorBonds.ts'
const current = { tradeDay: '2026-10-22', stage: '询价中', groupState: 'OPEN', memberSendAllowed: true, groupSendAllowed: true } as any

test('日期仍按北京时间计算，但不替代服务端询价状态', () => {
  assert.equal(monitorTradeDay(new Date('2026-10-21T16:00:00Z')), '2026-10-22')
  assert.equal(monitorTradeDay(new Date('2026-10-22T15:59:59Z')), '2026-10-22')
  assert.equal(monitorTradeDay(new Date('2026-10-22T16:00:00Z')), '2026-10-23')
})
test('四态：所有询价中都展示，回执、日期与暂停不删除券卡', () => {
  for (const change of [{}, {tradeDay:'2026-10-21'}, {tradeDay:'2026-10-23'}, {tradeDay:undefined},
    {commandState:'UNKNOWN'}, {commandState:'PENDING'}, {commandState:'QUEUED'}, {commandState:'FAILED'},
    {groupSendAllowed:false}, {memberSendAllowed:false}, {sendAllowed:false}]) {
    assert.equal(isCurrentInquiry({...current,...change},'2026-10-22'),true,JSON.stringify(change))
  }
  for (const stage of ['待询价','询价失败','询价完成'])
    assert.equal(isCurrentInquiry({...current,stage},'2026-10-22'),false)
})
test('恢复入口用控制字段引用原member，不以业务标签伪装暂停', () => {
  const paused={...current,memberSendAllowed:false,sessionId:'original-member'}
  assert.equal(canResumeInquiry(paused,'2026-10-22'),true)
  assert.equal(isCurrentInquiry(paused,'2026-10-22'),true)
  for (const change of [{stage:'询价完成'},{groupState:'HANDOFF'},{groupSendAllowed:false},{sessionId:undefined}])
    assert.equal(canResumeInquiry({...paused,...change},'2026-10-22'),false)
})
test('筛选不修改原始历史、日期或当前价量', () => {
  const raw=Object.freeze({...current,quotes:Object.freeze({ofr:{price:{value:'1.52'},volume_wan:'500'}})})
  const before=JSON.stringify(raw)
  assert.equal([raw].filter(b=>isCurrentInquiry(b,'2026-10-23')).length,1)
  assert.equal(JSON.stringify(raw),before)
})
