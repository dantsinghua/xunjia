import assert from 'node:assert/strict'
import { setImmediate } from 'node:timers/promises'
import test from 'node:test'
import { computed, effectScope, ref } from 'vue'
import { api } from '../../src/api'
import { HttpError } from '../../src/lib/http'
import { isDeterministicFailure } from '../../src/lib/polling'
import { useMarketFeed } from '../../src/lib/useMarketFeed'

function market() {
  const scope = effectScope()
  const feed = scope.run(() => useMarketFeed({
    scroller:ref(null), viewport:{ scrollTop:ref(0), rowHeight:computed(()=>20), visRows:computed(()=>[]), syncViewport() {} },
    rows:()=>[], qt:()=>false, aggregate:()=>true, clearingFilter:()=>false, groups:()=>[],
    filterSpec:()=>({}), scopeKey:()=>'market', hasRealName:()=>true, clearSel() {},
    refreshBusiness:async()=>{}, onProjectionInvalidated() {}, markChanged() {}, scheduleBlinkExpire() {}, debug:false,
  }))!
  return { feed, close:()=>{ feed.stop();scope.stop() } }
}

test('a permanent market rejection pauses every HTTP path until the query is reset', async t => {
  const {feed,close}=market()
  t.after(close)
  const visibility=Object.assign(new EventTarget(), {hidden:false})
  Object.defineProperty(globalThis,'document',{value:visibility, configurable:true})
  t.after(()=>Reflect.deleteProperty(globalThis,'document'))
  let status=403
  const fetch=t.mock.method(globalThis,'fetch',async()=>new Response(JSON.stringify(status===200
    ? {ok:true,data:[],source:'public',total:0,hasMore:false,nextBefore:0}
    : {ok:false,hint:'forbidden'}),{status}))
  t.mock.timers.enable({apis:['setTimeout']})
  feed.startPolling()
  assert.equal(await feed.loadFirst(),false)
  status=200
  visibility.dispatchEvent(new Event('visibilitychange'))
  feed.scheduleHeadSync()
  t.mock.timers.tick(60000)
  await feed.headSync()
  await feed.loadMore()
  assert.equal(fetch.mock.callCount(),1)
  feed.resetScope()
  visibility.hidden=true
  t.mock.timers.tick(3000)
  await feed.loadFirst()
  assert.equal(fetch.mock.callCount(),1)
  visibility.hidden=false
  visibility.dispatchEvent(new Event('visibilitychange'))
  await setImmediate()
  assert.equal(fetch.mock.callCount(),2)
  assert.ok(!feed.feedHint.value.includes('暂停'))
})

test('a thrown market denial and a wrapped denial use the same classification', async t => {
  const {feed,close}=market()
  t.after(close)
  const query=t.mock.method(api,'bonds',async()=>{throw new HttpError(422,{hint:'invalid filter'})})
  assert.equal(await feed.loadFirst(),false)
  await feed.headSync()
  assert.equal(query.mock.callCount(),1)
  for (const status of [408,409,425,429,500,503])
    assert.equal(isDeterministicFailure(new HttpError(status,{})),false)
})

test('transient page failures keep the first cadence and back off until a successful read', async t => {
  const {feed,close}=market()
  t.after(close)
  t.mock.timers.enable({apis:['setTimeout']})
  t.mock.method(Math,'random',()=>0.5)
  let status=503
  const fetch=t.mock.method(globalThis,'fetch',async()=>new Response(JSON.stringify(status===200
    ? {ok:true,data:[],source:'public',total:0,hasMore:false,nextBefore:0}
    : {ok:false,hint:'temporarily unavailable'}),{status}))
  feed.startPolling()
  async function advance(ms:number) { t.mock.timers.tick(ms);await setImmediate() }
  await advance(3000); assert.equal(fetch.mock.callCount(),1)
  await advance(3000); assert.equal(fetch.mock.callCount(),2)
  await advance(3000); assert.equal(fetch.mock.callCount(),2)
  status=200
  await advance(3000); assert.equal(fetch.mock.callCount(),3)
  await advance(3000); assert.equal(fetch.mock.callCount(),4)
})
