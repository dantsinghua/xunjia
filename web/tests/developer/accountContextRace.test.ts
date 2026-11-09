import { test } from 'node:test'
import assert from 'node:assert/strict'
import { imLinks, imContacts, imBoundAccount, clearImState, setImBinding, loadImLinks, applyCollectorSelection } from '../../src/lib/imLink'
import { channelContext } from '../../src/lib/channelContext'
import { authFetch } from '../../src/lib/http'

const a = { account_uid: 'synthetic-a', workbench_id: 'synthetic-wb', version: 1, context_id: 'synthetic-context-a' }
const b = { ...a, version: 2, context_id: 'synthetic-context-b' }
const link = (binding: typeof a) => ({ ...binding, id: 'synthetic-link', active: true, tested: true, contacts: [{ uin: 'synthetic-peer', name: 'Synthetic' }] }) as any
const response = (binding: typeof a) => new Response(JSON.stringify({ ok: true, data: { links: [link(binding)] } }))

test('refreshed identity invalidates an older active link and its in-flight response', async () => {
  clearImState(); setImBinding(a, a.account_uid); imLinks.value = [link(a)]
  imContacts.value = link(a).contacts
  let complete!: (r: Response) => void
  globalThis.fetch = async () => new Promise(resolve => { complete = resolve })
  const stale = loadImLinks()
  setImBinding(b, b.account_uid)
  assert.equal(channelContext(), b.context_id)
  assert.deepEqual(imContacts.value, [])
  complete(response(a)); await stale
  assert.equal(imBoundAccount.value?.context_id, b.context_id)
  let context = ''
  globalThis.fetch = async (_url, init) => { context = new Headers(init?.headers).get('X-Xunjia-Context') || ''; return new Response('{}') }
  await authFetch('/api/im/rfq/send-direct', { method: 'POST' })
  assert.equal(context, b.context_id)
})

test('identity with no account cannot keep a previous active account', () => {
  clearImState(); setImBinding(a, a.account_uid); imLinks.value = [link(a)]
  setImBinding(null, null)
  assert.equal(imBoundAccount.value, null)
  assert.equal(channelContext(), '')
})

test('unchanged identity refresh preserves contacts and current context', () => {
  clearImState(); setImBinding(a, a.account_uid); imLinks.value = [link(a)]
  imContacts.value = link(a).contacts
  setImBinding(a, a.account_uid)
  assert.equal(channelContext(), a.context_id)
  assert.equal(imContacts.value.length, 1)
})

test('explicit selection already fences late link reloads', async () => {
  clearImState(); setImBinding(a, a.account_uid)
  let complete!: (r: Response) => void
  globalThis.fetch = async () => new Promise(resolve => { complete = resolve })
  const stale = loadImLinks()
  applyCollectorSelection(b, { contacts: [], source: 'synthetic', org: { departments: [], members: [] } })
  complete(response(a)); await stale
  assert.equal(channelContext(), b.context_id)
  clearImState()
})

// Real SFC state; deferred responses ignore AbortSignal to test generation fences.
import { effectScope, nextTick } from 'vue'
import Quote from '../../src/pages/Quote.vue'
const quoteSetup=()=>{
 const originalDocument=globalThis.document
 globalThis.document={addEventListener(){},removeEventListener(){}} as any
 const scope=effectScope()
 const stop=scope.stop.bind(scope)
 scope.stop=()=>{stop();globalThis.document=originalDocument}
 const vm:any=scope.run(()=> (Quote as any).setup({}, {expose(){},emit(){}}))
 return {vm,scope}
}
test('未绑定公共行情周期刷新不读取私人覆盖并清空残留状态', async()=>{
 clearImState(); const {vm,scope}=quoteSetup(); const calls:string[]=[]
 vm.serverStatus['SYN.IB']='已报价';vm.floorValue['SYN.IB']=7;vm.floorKind['SYN.IB']='bp'
 globalThis.fetch=async(url)=>{calls.push(String(url));return new Response(JSON.stringify({ok:true,data:{items:[]}}))}
 try {
  await vm.refreshBusiness();await vm.refreshBusiness()
  assert.deepEqual(calls,[])
  assert.equal(vm.serverStatus['SYN.IB'],undefined)
  assert.equal(vm.floorValue['SYN.IB'],undefined)
 }finally{scope.stop();clearImState()}
})
test('绑定A私人请求迟到不得污染已解除绑定的公共行情', async()=>{
 clearImState();setImBinding(a,a.account_uid); const {vm,scope}=quoteSetup()
 const pending:Array<{url:string,finish:(r:Response)=>void}>=[]
 globalThis.fetch=async(url)=>new Promise(resolve=>pending.push({url:String(url),finish:resolve}))
 try {
  const old=vm.refreshBusiness();assert.equal(pending.length,2)
  setImBinding(null,null);await nextTick()
  for(const p of pending)p.finish(new Response(JSON.stringify({ok:true,data:{items:p.url.includes('/floor')?[{code:'SYN.IB',kind:'bp',value:7}]:[{code:'SYN.IB',status:'已报价'}]}})))
  await old
  assert.equal(vm.serverStatus['SYN.IB'],undefined);assert.equal(vm.floorValue['SYN.IB'],undefined)
 }finally{scope.stop();clearImState()}
})
test('由未绑定切到绑定后恢复个人覆盖读取', async()=>{
 clearImState();const {vm,scope}=quoteSetup();const calls:string[]=[]
 globalThis.fetch=async(url)=>{calls.push(String(url));return new Response(JSON.stringify({ok:true,data:{items:String(url).includes('/floor')?[{code:'SYN.IB',kind:'yield',value:2.1}]:[{code:'SYN.IB',status:'已报价'}]}}))}
 try {
  setImBinding(b,b.account_uid);await nextTick();await vm.refreshBusiness()
  assert.ok(calls.some(u=>u.includes('/floor')));assert.ok(calls.some(u=>u.includes('/rfq/status')))
  assert.equal(vm.floorValue['SYN.IB'],2.1);assert.equal(vm.serverStatus['SYN.IB'],'已报价')
 }finally{scope.stop();clearImState()}
})

test('策略读取迟到不得在解绑后恢复旧账号模板', async()=>{
 clearImState();setImBinding(a,a.account_uid);const {vm,scope}=quoteSetup()
 let complete!:(r:Response)=>void
 globalThis.fetch=async()=>new Promise(resolve=>{complete=resolve})
 try {
  const old=vm.refreshStrategy();assert.equal(typeof complete,'function')
  setImBinding(null,null);await nextTick()
  complete(new Response(JSON.stringify({ok:true,data:{configured:true,active_template_id:'OLD-A',templates:[{template_id:'OLD-A',start_offset_bp:7,boundary_bp:8,step_bp:2,strict_match:true}],system:{s1_round_lot_wan:1000,s2_crossday_bp:2}}})))
  await old
  assert.notEqual(vm.strategy.value.templateId,'OLD-A')
  assert.equal(vm.strategy.value.configured,false)
 }finally{scope.stop();clearImState()}
})
