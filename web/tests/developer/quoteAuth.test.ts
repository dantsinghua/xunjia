import { test } from 'node:test'
import assert from 'node:assert/strict'
import { QuoteCore } from '../../src/lib/quoteCore'
import { effectScope, nextTick } from 'vue'
import InnodealingSettings from '../../src/components/InnodealingSettings.vue'
import { api } from '../../src/api'
class Socket {
 static OPEN=1;static instances:Socket[]=[]
 readyState=1; sent:any[]=[];onopen:any;onmessage:any;onerror:any;onclose:any
 constructor(readonly url:string){Socket.instances.push(this)}
 send(text:string){this.sent.push(JSON.parse(text))} close(){}
}
const tick=()=>new Promise(r=>setTimeout(r,0))
test('worker静态请求带认证，WS先认证成功再订阅且stat不泄露token',async()=>{
 Object.defineProperty(globalThis,'WebSocket',{value:Socket,configurable:true})
 let header:Headers|undefined
 globalThis.fetch=async(_url,init)=>{header=new Headers(init?.headers);return new Response(JSON.stringify({ok:true,data:[]}))}
 const core=new QuoteCore();const received:any[]=[];const port=core.connectPort({postMessage:m=>received.push(m)})
 try {
 port.onMessage({type:'INIT_CONNECTIONS',identifiers:{clientId:'x',userScope:'userA',authToken:'secret-a',wsUrl:'ws://localhost/ws/quote'}} as any)
 port.onMessage({type:'JOIN_GROUP',groups:['bond-all']})
 const ws=Socket.instances.at(-1)!;ws.onopen();await tick()
 assert.equal(header?.get('Authorization'),'Bearer secret-a')
 assert.deepEqual(ws.sent,[{op:'auth',token:'secret-a'}])
 assert.equal(received.some(m=>m.type==='OPEN'),false)
 ws.onmessage({data:JSON.stringify({op:'auth',ok:true})})
 assert.deepEqual(ws.sent.at(-1),{op:'sub',groups:['bond-all']})
 assert.equal(received.some(m=>m.type==='OPEN'),true)
 assert.equal(JSON.stringify(core.snapshot()).includes('secret-a'),false)
 }finally{core.dispose()}
})
test('不同用户不得加入已有worker缓存',()=>{
 Object.defineProperty(globalThis,'WebSocket',{value:Socket,configurable:true})
 globalThis.fetch=async()=>new Response(JSON.stringify({ok:true,data:[]}))
 const core=new QuoteCore();const first=core.connectPort({postMessage(){}});const output:any[]=[];const second=core.connectPort({postMessage:m=>output.push(m)})
 try {
 first.onMessage({type:'INIT_CONNECTIONS',identifiers:{clientId:'a',userScope:'userA',authToken:'a',wsUrl:'ws://localhost/ws/quote'}} as any)
 second.onMessage({type:'INIT_CONNECTIONS',identifiers:{clientId:'b',userScope:'userB',authToken:'b'}} as any)
 assert.equal(output.some(m=>m.type==='ERROR'),true)
 assert.equal(core.snapshot().ports,1)
 }finally{core.dispose()}
})
test('未初始化的worker端口不能读取其他端口缓存或加入组',()=>{
 const core=new QuoteCore();const output:any[]=[];const port=core.connectPort({postMessage:m=>output.push(m)})
 try {port.onMessage({type:'JOIN_GROUP',groups:['bond-all']});port.onMessage({type:'PULL',requestTime:0});assert.deepEqual(core.snapshot().groups,[]);assert.equal(output.length,0)}finally{core.dispose()}
})
test('静态delta更新已有缓存，旧flow与迟到REST静态快照不能回退',async()=>{
 Object.defineProperty(globalThis,'WebSocket',{value:Socket,configurable:true})
 let finish!:(r:Response)=>void;globalThis.fetch=async()=>new Promise(r=>{finish=r})
 const core=new QuoteCore();const output:any[]=[];const port=core.connectPort({postMessage:m=>output.push(m)})
 try {
 port.onMessage({type:'INIT_CONNECTIONS',identifiers:{clientId:'a',userScope:'userA',authToken:'a',wsUrl:'ws://localhost/ws/quote'}} as any)
 port.onMessage({type:'JOIN_GROUP',groups:['bond-all']});const ws=Socket.instances.at(-1)!;ws.onopen();ws.onmessage({data:JSON.stringify({op:'auth',ok:true})})
 for(const [f,name] of [[2,'新券名'],[1,'旧券名']] as const) ws.onmessage({data:JSON.stringify({op:'batch',group:'bond-all',items:[{u:'u1',f,t:0,s:{bond_uni_code:'u1',windcode:'000001.IB',sec_name:name}}]})})
 finish(new Response(JSON.stringify({ok:true,data:[{bond_uni_code:'u1',windcode:'000001.IB',sec_name:'旧快照'}]})));await tick()
 port.onMessage({type:'CACHE_REQUEST',reqId:1,codes:['u1']});await tick()
 const cache=output.findLast(m=>m.type==='CACHE_RESPONSE');assert.equal(cache.data.get('u1').sec_name,'新券名')
 }finally{core.dispose()}
})

// Q6/Q7: compile and execute the actual settings component through the normal runner.
const sourceState=(extra:Record<string,unknown>={})=>({can_manage:true,account:'synthetic-A',revision:'rev-A',configured:true,
 password_set:true,reader_configured:true,collector_active:false,collector_state:'stopped',...extra})
const envelope=(data:unknown)=>({ok:true,data})
function settingsHarness(t:any){
 const scope=effectScope()
 const vm:any=scope.run(()=>(InnodealingSettings as any).setup({}, {expose(){}}))
 t.after(()=>scope.stop())
 return vm
}
function deferred<T>(){let resolve!:(v:T)=>void;const promise=new Promise<T>(r=>resolve=r);return {promise,resolve}}

test('FIX9 保存后测试使用同一revision且不重发已清空密码',async t=>{
 const calls:any[]=[]
 t.mock.method(api,'quoteSource',async()=>envelope(sourceState()))
 t.mock.method(api,'saveQuoteSource',async(body:any)=>{calls.push(body);return envelope(sourceState({revision:'rev-B'}))})
 t.mock.method(api,'testQuoteSource',async(body:any)=>{calls.push(body);return envelope({ok:true,note:'synthetic'})})
 const vm=settingsHarness(t);await vm.refresh();vm.form.password='synthetic-only'
 await vm.act('save');await vm.act('test')
 assert.equal(calls[0].expected_revision,'rev-A')
 assert.equal(calls[1].expected_revision,'rev-B')
 assert.equal(calls[1].password,'')
})

test('FIX9 迟到状态查询不得回退已接受的启动结果',async t=>{
 const read=t.mock.method(api,'quoteSource',async()=>envelope(sourceState()))
 t.mock.method(api,'startQuoteSource',async()=>envelope(sourceState({collector_active:true,collector_state:'starting'})))
 const vm=settingsHarness(t);await vm.refresh()
 const late=deferred<any>();read.mock.mockImplementation(()=>late.promise)
 const refresh=vm.refresh(true);await vm.act('start')
 late.resolve(envelope(sourceState()));await refresh
 assert.equal(vm.state.value.collector_active,true)
 assert.equal(vm.state.value.collector_state,'starting')
})

test('FIX9 重测失败必须清除旧通过结果',async t=>{
 t.mock.method(api,'quoteSource',async()=>envelope(sourceState()))
 const probe=t.mock.method(api,'testQuoteSource',async()=>envelope({ok:true,note:'old pass'}))
 const vm=settingsHarness(t);await vm.refresh();await vm.act('test')
 probe.mock.mockImplementation(async()=>{throw Error('synthetic HTTP failure')})
 await vm.act('test')
 assert.equal(vm.tested.value,null)
 assert.match(vm.error.value,/synthetic HTTP failure/)
})

test('FIX9 跨页共享配置更新同步账号revision并清除旧密码',async t=>{
 const read=t.mock.method(api,'quoteSource',async()=>envelope(sourceState()))
 const vm=settingsHarness(t);await vm.refresh();vm.form.password='synthetic-A-only'
 read.mock.mockImplementation(async()=>envelope(sourceState({account:'synthetic-B',revision:'rev-B'})))
 await vm.refresh(true)
 assert.equal(vm.form.account,'synthetic-B')
 assert.equal(vm.form.password,'')
 assert.equal(vm.state.value.revision,'rev-B')
})

test('FIX9 悬挂测试不阻止状态刷新且旧配置测试结果不得落回新配置',async t=>{
 const read=t.mock.method(api,'quoteSource',async()=>envelope(sourceState()))
 const late=deferred<any>();t.mock.method(api,'testQuoteSource',()=>late.promise)
 const vm=settingsHarness(t);await vm.refresh();const action=vm.act('test')
 let reads=0
 read.mock.mockImplementation(async()=>{reads++;return envelope(sourceState({account:'synthetic-B',revision:'rev-B'}))})
 await vm.refresh(true)
 late.resolve(envelope({ok:true,note:'old account pass'}));await action
 assert.equal(reads,1)
 assert.equal(vm.state.value.account,'synthetic-B')
 assert.equal(vm.tested.value,null)
 assert.equal(vm.busy.value,false)
})

test('FIX9 编辑凭据即撤销既往测试结果',async t=>{
 t.mock.method(api,'quoteSource',async()=>envelope(sourceState()))
 t.mock.method(api,'testQuoteSource',async()=>envelope({ok:true,note:'old pass'}))
 const vm=settingsHarness(t);await vm.refresh();await vm.act('test')
 vm.form.password='synthetic-new';await nextTick()
 assert.equal(vm.tested.value,null)
})

test('FIX9 真实API请求超时后组件解除busy并允许重试',{timeout:3000},async t=>{
 t.mock.method(api,'quoteSource',async()=>envelope(sourceState()))
 const vm=settingsHarness(t);await vm.refresh()
 const requests:RequestInit[]=[]
 t.mock.method(globalThis,'fetch',async(_url:any,init:RequestInit={})=>{
  requests.push(init)
  return new Promise<Response>((_resolve,reject)=>{
   init.signal?.addEventListener('abort',()=>reject(new DOMException('synthetic aborted','AbortError')),{once:true})
  })
 })
 t.mock.timers.enable({apis:['setTimeout']})
 const action=vm.act('test');await Promise.resolve();await Promise.resolve()
 assert.ok(requests[0]?.signal,'Quote requests need an abort signal')
 t.mock.timers.tick(61000)
 await action
 assert.equal(vm.busy.value,false)
 assert.equal(vm.tested.value,null)
 assert.ok(vm.error.value)
 t.mock.method(api,'testQuoteSource',async()=>envelope({ok:true,note:'retry accepted'}))
 await vm.act('test')
 assert.equal(vm.tested.value.ok,true)
 assert.equal(vm.busy.value,false)
})
