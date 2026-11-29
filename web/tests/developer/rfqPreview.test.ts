import { test } from 'node:test'
import assert from 'node:assert/strict'
import { effectScope, reactive, nextTick } from 'vue'
import Rfq from '../../src/components/RfqAssignModal.vue'
import { buildBonds } from './fixtures'
import { imLinks, imContacts, imOrgStatus, imOrg } from '../../src/lib/imLink'
Object.defineProperty(globalThis,'window',{value:{innerWidth:1440},configurable:true})
Object.defineProperty(globalThis,'document',{value:{documentElement:{clientWidth:1440},body:{style:{setProperty(){},removeProperty(){}},classList:{add(){},remove(){}}}},configurable:true})
const response=(data:unknown,status=200)=>new Response(JSON.stringify(data),{status})
const preview={batch_id:'batch-test',version:3,status:'DRAFT',items:[],commands_preview:[{peer_id:'peer1',text:'服务端最终首句'}]}
// Keep every business request observable while serving the independent, read-only book lookup.
function mockBusinessFetch(handler:typeof fetch) {
 globalThis.fetch=(url,init)=>String(url)==='/api/im/contacts'
  ? Promise.resolve(response({ok:true,data:{org_state:'empty',org:{},contacts:imContacts.value}}))
  : handler(url,init)
}
function setup(){
 imLinks.value=[{id:'link1',active:true,tested:true,account_uid:'owner-account',workbench_id:'wb1'}] as any
 imOrgStatus.value={org_state:'empty'}
 imContacts.value=[{uin:'peer1',name:'合成对手',remark:''}]
 const scope=effectScope(),events:any[]=[]
 const props=reactive({open:true,bonds:buildBonds().slice(0,1),floors:{},savedFloors:{}})
 const vm:any=scope.run(()=>(Rfq as any).setup(props,{expose(){},emit:(...args:any[])=>events.push(args)}))
 vm.drafts.value=[{...vm.seed(props.bonds[0]),uins:['peer1'],our_side:'BUY',volume_wan:'1000',opening_yield_pct:'2.1',limit_yield_pct:'2',step_bp:'2'}]
 return {vm,scope,events}
}
test('源ofr不替本人选择BUY或数量',()=>{const {vm,scope}=setup();const d=vm.seed(buildBonds()[0]);assert.equal(d.our_side,'');assert.equal(d.volume_wan,'');scope.stop()})
test('没有服务端预览时确认入口零发送',async()=>{
 const {vm,scope}=setup();let calls=0;mockBusinessFetch(async()=>{calls++;return response({ok:true,data:{batches:[]}})})
 await vm.confirm();assert.equal(calls,0);scope.stop()
})
test('先预览后确认只提交批次版本，重试沿用request_id，queued不报已发',async()=>{
 const {vm,scope,events}=setup();const calls:any[]=[]
 globalThis.fetch=async(url,init)=>{calls.push({url:String(url),body:JSON.parse(String(init?.body))});return response({ok:true,data:String(url).endsWith('/preview')?preview:{batch_id:'batch-test',commands:[{command_id:'cmd1',cmd_id:'cmd1',peer_id:'peer1',status:'queued',text:'服务端最终首句'}]}})}
 const original=vm.drafts.value[0].text
 await vm.requestPreview();assert.equal(calls[0].url,'/api/im/rfq/preview');assert.equal(calls[0].body.items[0].our_side,'BUY');assert.equal(calls[0].body.items[0].text,undefined);assert.equal(vm.drafts.value[0].text,original)
 await vm.confirm();await vm.confirm()
 assert.equal(calls[1].url,'/api/im/rfq/send');assert.equal(calls[1].body.batch_id,'batch-test');assert.equal(calls[1].body.expected_version,3);assert.equal(calls[1].body.items,undefined);assert.equal(calls[1].body.request_id,calls[2].body.request_id)
 assert.equal(events.some(e=>e[0]==='sent'),false);assert.equal(vm.submission.value.commands[0].status,'queued');scope.stop()
})
test('改参数或收件人使已显示预览立即失效',async()=>{
 const {vm,scope}=setup();globalThis.fetch=async()=>response({ok:true,data:preview})
 await vm.requestPreview();assert.ok(vm.preview.value);vm.drafts.value[0].volume_wan='2000';await nextTick();assert.equal(vm.preview.value,null)
 await vm.requestPreview();vm.togglePerson('peer2');await nextTick();assert.equal(vm.preview.value,null);scope.stop()
})
test('预览期间编辑后旧响应不能复活授权',async()=>{
 const {vm,scope}=setup();let resolve!:(r:Response)=>void;globalThis.fetch=async()=>new Promise(r=>{resolve=r})
 const pending=vm.requestPreview();vm.drafts.value[0].step_bp='3';resolve(response({ok:true,data:preview}));await pending
 assert.equal(vm.preview.value,null);scope.stop()
})
test('空方向空量和非有限数字不能请求预览',async()=>{
 const {vm,scope}=setup();let calls=0;mockBusinessFetch(async()=>{calls++;return response({ok:true,data:preview})})
 vm.drafts.value[0].our_side='';await vm.requestPreview();vm.drafts.value[0].our_side='BUY';vm.drafts.value[0].volume_wan=' ';await vm.requestPreview();vm.drafts.value[0].volume_wan='1000';vm.drafts.value[0].step_bp='Infinity';await vm.requestPreview();assert.equal(calls,0);scope.stop()
})
test('超1500字服务端首句不能进入确认发送',async()=>{
 const {vm,scope}=setup();let sends=0;globalThis.fetch=async(url)=>{if(String(url).endsWith('/send'))sends++;return response({ok:true,data:{...preview,commands_preview:[{peer_id:'peer1',text:'a'.repeat(1501)}]}})}
 await vm.requestPreview();await vm.confirm();assert.equal(vm.preview.value,null);assert.equal(sends,0);scope.stop()
})
test('确认响应丢失后重试保持原批次和同一个request_id',async()=>{
 const {vm,scope}=setup();const sent:any[]=[]
 globalThis.fetch=async(url,init)=>{if(String(url).endsWith('/preview'))return response({ok:true,data:preview});sent.push(JSON.parse(String(init?.body)));if(sent.length===1)throw Error('lost response');return response({ok:true,data:{batch_id:'batch-test',commands:[{command_id:'c',peer_id:'peer1',status:'pending',text:'x'}]}})}
 await vm.requestPreview();await vm.confirm();assert.ok(vm.preview.value);assert.match(vm.formError.value,/提交结果未确认/);await vm.confirm();assert.deepEqual(sent[0],sent[1]);scope.stop()
})
test('改方向和当前账号都作废授权，空估值不会按0预填',async()=>{
 const {vm,scope}=setup();globalThis.fetch=async()=>response({ok:true,data:preview})
 await vm.requestPreview();vm.drafts.value[0].our_side='SELL';assert.equal(vm.preview.value,null)
 vm.drafts.value[0].our_side='BUY';await vm.requestPreview();imLinks.value=[{id:'link2',active:true,tested:true,account_uid:'different'}] as any;assert.equal(vm.preview.value,null)
 const d=vm.drafts.value[0];d.fields.cnbd='';d.opening_yield_pct='';d.limit_yield_pct='';vm.prefillFromSaved(d);assert.equal(d.opening_yield_pct,'');assert.equal(d.limit_yield_pct,'');scope.stop()
})
test('本人已绑定但通道离线仍可生成零外发预览',async()=>{
 const {vm,scope}=setup();imLinks.value=[{id:'link1',active:true,tested:false,catalog_stale:true,account_uid:'owner-account',workbench_id:'wb1'}] as any
 vm.drafts.value[0].uins=['peer1'];let previewCalls=0
 globalThis.fetch=async(url)=>{if(String(url).endsWith('/preview'))previewCalls++;return response({ok:true,data:preview})}
 assert.equal(vm.canPreview.value,true);await vm.requestPreview();assert.equal(previewCalls,1);scope.stop()
})

test('50人上限按不同对手计数，同一人多券不重复',()=>{
 const {vm,scope}=setup()
 const draft=vm.drafts.value[0]
 const people=Array.from({length:50},(_,i)=>'synthetic-peer-'+i)
 vm.drafts.value=[{...draft,uins:[...people]},{...draft,code:'SYN-B',uins:[...people]}]
 assert.equal(vm.outgoingCount.value,50)
 assert.equal(vm.validationError(),'')
 vm.drafts.value[1].uins.push('synthetic-51')
 assert.equal(vm.outgoingCount.value,51)
 assert.match(vm.validationError(),/50个不同对手/)
 scope.stop()
})
test('账号改变后迟到人数摘要不能覆盖新账号',async()=>{
 let first!:(r:Response)=>void
 let calls=0
 globalThis.fetch=async(url)=>{
  if(!String(url).endsWith('/negotiation/capacity'))return response({ok:true,data:{}})
  calls++
  if(calls===1)return new Promise(r=>{first=r})
  return response({ok:true,data:{active:0,limit:50,available:50,unit:'distinct_counterparties',paused_counts:true}})
 }
 const {vm,scope}=setup()
 assert.equal(calls,1)
 imLinks.value=[{id:'link-capacity-new',active:true,tested:true,account_uid:'new-account',workbench_id:'wb-new'}] as any
 await nextTick();await new Promise(r=>setTimeout(r,0))
 assert.equal(vm.capacity.value?.active,0)
 first(response({ok:true,data:{active:50,limit:50,available:0,unit:'distinct_counterparties',paused_counts:true}}))
 await new Promise(r=>setTimeout(r,0))
 assert.equal(vm.capacity.value?.active,0)
 scope.stop()
})


test('直接发送不请求预览，原样提交起始价且排队不能报已发送',async()=>{
 const {vm,scope,events}=setup();const calls:any[]=[]
 vm.drafts.value[0].opening_yield_pct='1.10';vm.drafts.value[0].limit_yield_pct='2.00'
 assert.equal(vm.validationError(),'')
 globalThis.fetch=async(url,init)=>{calls.push({url:String(url),body:JSON.parse(String(init?.body))});return response({ok:true,data:{batch_id:'direct-batch',commands:[{command_id:'direct-cmd',peer_id:'peer1',status:'queued',text:'generated by service'}]}})}
 await vm.sendDirect()
 assert.equal(calls.length,1);assert.equal(calls[0].url,'/api/im/rfq/send-direct')
 assert.equal(calls[0].body.items[0].opening_yield_pct,'1.10')
 assert.equal(calls[0].body.items[0].text,undefined)
 assert.equal(vm.preview.value,null);assert.equal(vm.submission.value.batch_id,'direct-batch')
 assert.equal(events.some(e=>e[0]==='sent'),false);assert.equal(events.some(e=>e[0]==='pending'),true)
 scope.stop()
})
test('直接发送响应丢失保持冻结参数和幂等编号，重试不生成新请求',async()=>{
 const {vm,scope}=setup();const calls:any[]=[]
 globalThis.fetch=async(url,init)=>{calls.push(JSON.parse(String(init?.body)));if(calls.length===1)throw Error('lost response');return response({ok:true,data:{batch_id:'direct-batch',commands:[{command_id:'direct-cmd',peer_id:'peer1',status:'pending'}]}})}
 await vm.sendDirect();assert.equal(vm.editingLocked.value,true);assert.match(vm.formError.value,/提交结果未确认/)
 await vm.sendDirect();assert.equal(calls.length,2);assert.deepEqual(calls[0],calls[1]);scope.stop()
})
test('直接发送双击只提交一次且账户切换不会套用旧响应',async()=>{
 const {vm,scope,events}=setup();let finish!:(r:Response)=>void;let calls=0
 mockBusinessFetch(async()=>{calls++;return new Promise(resolve=>{finish=resolve})})
 const pending=vm.sendDirect();await vm.sendDirect();assert.equal(calls,1)
 imLinks.value=[{id:'different',active:true,tested:true,account_uid:'other-account',workbench_id:'other-wb'}] as any
 finish(response({ok:true,data:{batch_id:'old',commands:[{command_id:'old-cmd',peer_id:'peer1',status:'sent'}]}}));await pending
 assert.equal(vm.submission.value,null);assert.equal(events.some(e=>e[0]==='sent'),false);scope.stop()
})

const contactsPath = '/api/im/contacts'
const friends = Array.from({length:17}, (_, i) => ({uin:String(i+1),name:'联系人'+i,remark:''}))
const unreported = {org_state:'unreported', org:{}, contacts:friends}
const ready = {org_state:'ready', org:{departments:[{id:'dept',name:'部门'}]}, contacts:friends}
const settle = () => new Promise<void>(resolve => setImmediate(resolve))

function openBookFixture(reply:(url:string)=>Promise<Response>) {
 const calls:string[]=[]
 globalThis.fetch=async url=>{
  if (!String(url).startsWith(contactsPath)) return response({ok:true,data:{}})
  calls.push(String(url))
  return reply(String(url))
 }
 imLinks.value=[{id:'book',active:true,tested:true,account_uid:'first',workbench_id:'wb'}] as any
 imContacts.value=friends
 imOrg.value={departments:[],members:[]}
 imOrgStatus.value={org_state:'unreported'}
 const scope=effectScope()
 const props=reactive({open:false,bonds:[]})
 const vm:any=scope.run(()=>(Rfq as any).setup(props,{expose(){},emit(){}}))
 props.open=true
 return {scope,props,vm,calls}
}

test('17位好友且工作台未收到组织时先读缓存，只刷新一次，第十二秒读到组织', async t=>{
 t.mock.timers.enable({apis:['setTimeout']})
 let reads=0
 const {scope,vm,calls}=openBookFixture(async()=>response({ok:true,data:++reads===8?ready:unreported}))
 try {
  await settle()
  assert.deepEqual(calls,[contactsPath,contactsPath+'?refresh=1'])
  for(let i=0;i<6;i++){
   assert.equal(vm.bookEmpty.value,false)
   assert.equal(imContacts.value.length,17)
   t.mock.timers.tick(2000)
   await settle()
  }
  assert.deepEqual(calls.slice(2),Array(6).fill(contactsPath))
  assert.equal(imOrg.value.departments.length,1)
  assert.equal(vm.reading.value,false)
 } finally {scope.stop()}
})

test('有界轮询结束后可重试，缓存空组织及权威空好友终止恢复', async t=>{
 t.mock.timers.enable({apis:['setTimeout']})
 let received=false
 const {scope,vm,calls}=openBookFixture(async()=>response({ok:true,data:received
  ? {org_state:'empty',org:{},contacts:[],friends_updated_at:123}
  : {...unreported,contacts:[],friends_updated_at:null}}))
 try{
  await settle()
  for(let i=0;i<16;i++){t.mock.timers.tick(2000);await settle()}
  assert.equal(vm.retryBook.value,true)
  assert.equal(imContacts.value.length,17)
  assert.equal(calls.filter(url=>url.includes('?')).length,1)
  const count=calls.length
  received=true
  await vm.readBook()
  assert.deepEqual(calls.slice(count),[contactsPath])
  assert.equal(imContacts.value.length,0)
  assert.deepEqual(imOrg.value,{departments:[],members:[]})
  assert.equal(vm.retryBook.value,false)
 }finally{scope.stop()}
})

test('关闭后换号重开，旧组织响应不能覆盖新账号，错误缓存可手动刷新',async()=>{
 let finish!:(r:Response)=>void
 let reads=0
 const {scope,props,vm,calls}=openBookFixture(async url=>{
  if(++reads===1)return new Promise(resolve=>{finish=resolve})
  return response({ok:true,data:url.includes('?')?ready:{...ready,org_state:'error'}})
 })
 try{
  await settle()
  props.open=false
  imLinks.value=[{id:'next',active:true,tested:true,account_uid:'second',workbench_id:'wb'}] as any
  props.open=true
  await settle()
  assert.equal(vm.retryBook.value,true)
  assert.equal(imOrg.value.departments[0]?.id,'dept')
  finish(response({ok:true,data:{org_state:'empty',org:{},contacts:[]}}))
  await settle()
  assert.equal(imOrgStatus.value.org_state,'error')
  await vm.readBook()
  assert.equal(imOrgStatus.value.org_state,'ready')
  assert.deepEqual(calls,[contactsPath,contactsPath,contactsPath,contactsPath+'?refresh=1'])
 }finally{scope.stop()}
})

test('组织未收到时也接受清空好友的快照，关闭后迟到的同账号刷新不能覆盖它',async()=>{
 let finish!:(r:Response)=>void
 const {scope,props,vm,calls}=openBookFixture(async url=>{
  if(url.includes('?'))return new Promise(resolve=>{finish=resolve})
  return response({ok:true,data:{...unreported,contacts:[],friends_updated_at:123}})
 })
 try{
  await settle()
  assert.equal(imContacts.value.length,0)
  props.open=false
  finish(response({ok:true,data:ready}))
  await settle()
  assert.equal(imContacts.value.length,0)
  assert.equal(imOrg.value.departments.length,0)
  assert.equal(vm.reading.value,false)
  assert.deepEqual(calls,[contactsPath,contactsPath+'?refresh=1'])
 }finally{scope.stop()}
})

test('手动重试后旧 error 连续返回，超过首个窗口的成功快照可在再次读取时恢复',async t=>{
 t.mock.timers.enable({apis:['setTimeout']})
 let arrived=false
 const {scope,vm,calls}=openBookFixture(async()=>response({ok:true,data:arrived?ready:{...ready,org_state:'error'}}))
 try{
  await settle()
  assert.equal(vm.retryBook.value,true)
  const retry=vm.readBook()
  await settle()
  assert.equal(vm.reading.value,true)
  for(let i=0;i<15;i++){t.mock.timers.tick(2000);await settle()}
  await retry
  assert.equal(vm.retryBook.value,true)
  assert.equal(calls.filter(url=>url.includes('?')).length,1)
  assert.equal(calls.slice(-15).every(url=>url===contactsPath),true)
  const count=calls.length
  arrived=true
  await vm.readBook()
  assert.deepEqual(calls.slice(count),[contactsPath])
  assert.equal(imOrgStatus.value.org_state,'ready')
  assert.equal(vm.retryBook.value,false)
 }finally{scope.stop()}
})

for(const state of ['ready','empty'] as const){
 test('重新打开时校验已有 '+state+' 缓存，旧组织版本在新版本到达前保留',async t=>{
  t.mock.timers.enable({apis:['setTimeout']})
  const old=Math.floor(Date.now()/1000)-90000
  const cached={...ready,org:state==='ready'?ready.org:{},org_state:state,org_updated_at:old}
  let published=false
  const {scope,vm,calls}=openBookFixture(async()=>response({ok:true,data:published
   ? {...ready,org_updated_at:Math.floor(Date.now()/1000)}:cached}))
  try{
   imOrgStatus.value={org_state:state,org_updated_at:old}
   imOrg.value={departments:state==='ready'?[{id:'dept',parent_id:'',name:'部门',order:0}]:[],members:[]}
   await settle()
   assert.deepEqual(calls,[contactsPath,contactsPath+'?refresh=1'])
   assert.equal(vm.reading.value,true)
   assert.equal(imOrg.value.departments.length,state==='ready'?1:0)
   published=true
   t.mock.timers.tick(2000);await settle()
   assert.deepEqual(calls,[contactsPath,contactsPath+'?refresh=1',contactsPath])
   assert.equal(vm.reading.value,false)
   assert.equal(imOrgStatus.value.org_state,'ready')
  }finally{scope.stop()}
 })
}
