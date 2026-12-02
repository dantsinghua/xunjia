import { test } from 'node:test'
import assert from 'node:assert/strict'
import { canResumeInquiry, isCurrentInquiry } from '../src/lib/monitorBonds.ts'
const pending={sessionId:'synthetic-member',tradeDay:'2026-10-27',stage:'询价中',groupState:'OPEN',groupSendAllowed:true,memberSendAllowed:false} as any

test('人工暂停保留询价中券卡与显式交回机器入口',()=>{
  assert.equal(canResumeInquiry(pending,'2026-10-27'),true)
  assert.equal(isCurrentInquiry(pending,'2026-10-27'),true)
})

test('组级完成、暂停组、完成或缺member均不能从单对手入口恢复',()=>{
  for(const change of [{groupState:'HANDOFF'},{groupState:'CLOSED'},{groupSendAllowed:false},{stage:'询价完成'},{memberSendAllowed:true},{sessionId:undefined}])
    assert.equal(canResumeInquiry({...pending,...change},'2026-10-27'),false)
})
