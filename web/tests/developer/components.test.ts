import { test as nodeTest, type TestContext } from 'node:test'
import assert from 'node:assert/strict'
import { AsyncLocalStorage } from 'node:async_hooks'
import { effectScope, nextTick } from 'vue'
import Monitor from '../../src/pages/Monitor.vue'
import Quote from '../../src/pages/Quote.vue'
import Rfq from '../../src/components/RfqAssignModal.vue'
import Link from '../../src/pages/Link.vue'
import { buildBonds } from './fixtures'
const response=(data:unknown)=>new Response(JSON.stringify(data))
const idle=()=>new Promise(r=>setTimeout(r,15))
const fixtureScopes = new AsyncLocalStorage<Set<ReturnType<typeof effectScope>>>()
function setup(component:any,props:any={}) {
 const scope=effectScope()
 fixtureScopes.getStore()!.add(scope)
 const vm:any=scope.run(()=>component.setup(props,{expose(){},emit(){}}))
 return {vm,scope}
}
// Direct setup has no mounted instance. Keep its real debounce behaviour but
// retire every outstanding case-owned callback before the next fetch mock runs.
async function withFixtureTimers(t:TestContext, body:()=>unknown) {
 const scopes=new Set<ReturnType<typeof effectScope>>()
 const schedule=globalThis.setTimeout, cancel=globalThis.clearTimeout
 const pending=new Set<ReturnType<typeof setTimeout>>()
 const timer=t.mock.method(globalThis,'setTimeout',(function(this:any,fn:any,ms?:number,...args:any[]) {
   const id:ReturnType<typeof setTimeout>=schedule(function(this:any) {
     if(!pending.delete(id))return
     return fn.apply(this,args)
   },ms)
   pending.add(id)
   return id
 }) as typeof setTimeout)
 try{return await fixtureScopes.run(scopes,body)}
 finally{
   try{for(const scope of scopes)scope.stop()}
   finally{
     for(const id of pending)cancel(id)
     timer.mock.restore()
   }
 }
}
function test(name:string, body:(t:TestContext)=>unknown) {
 return nodeTest(name,t=>withFixtureTimers(t,()=>body(t)))
}

test('监控对象刷新不产生watch请求环',async()=>{
 let count=0
 globalThis.fetch=async(url)=> { count++; if(count>15)throw Error('request loop'); return response({ok:true,data:String(url).includes('counterparties')?[{id:'A',name:'A',bonds:[]}]:String(url).includes('summary')?{stats:[]}:{messages:[]}}) }
 const {vm,scope}=setup(Monitor); await vm.reloadDesk(); await idle(); scope.stop(); assert.ok(count<=8,`requests=${count}`)
})
test('delta显式null清价并更新盘面清算和时间',()=>{
 const {vm,scope}=setup(Quote); const row=buildBonds()[0]
 const out=vm.applyDelta(row,{u:row.code,f:10,t:1500,bb:null,bo:2,fm:'意向价',cl:'+1'}).row
 assert.equal(out.ob,'—');assert.equal(out.firmness,'意向价');assert.equal(out.clearing,'+1');assert.equal(out.quotedAt,1500);scope.stop()
})
test('询价空yield不得变成0写入',async()=>{
 let posted=0;globalThis.fetch=async()=>{posted++;return response({ok:true,data:{}})}
 const {vm,scope}=setup(Quote);vm.bonds.value=buildBonds().slice(0,1); vm.toggle(vm.bonds.value[0].code);vm.floorMode.value='yield';vm.yieldText.value='  ';await vm.applyBp();assert.equal(posted,0);scope.stop()
})
test('旧items正文不能绕过批次预览进入发送',async()=>{
 let posted=0;globalThis.fetch=async()=>{posted++;return response({ok:true,data:{batches:[]}})}
 const {vm,scope}=setup(Rfq,{open:false,bonds:[],floors:{'A.IB':'2'}})
 vm.drafts.value=[{code:'A.IB',text:'a'.repeat(1501),uins:['A'],fields:{}}]
 await vm.confirm();assert.equal(posted,0);scope.stop()
})
test('通道fill刷新保留测试诊断步骤',()=>{
 const {vm,scope}=setup(Link);vm.steps.value=[{name:'probe',ok:false,detail:'offline'}]
 vm.fill({id:'a',name:'a',mode:'oss',form:{},account_id:'',workbench_id:'',account_uid:''})
 assert.equal(vm.steps.value.length,1);scope.stop()
})
test('历史页逐页追加到第2050行，保留选择和虚拟窗口',async()=>{
 const {vm,scope}=setup(Quote);const base=buildBonds()[0]
 const page=(offset:number)=>({source:'public',ok:true,data:Array.from({length:50},(_,i)=>({...base,code:`${offset+i}.IB`,name:`券${offset+i}`})),total:2100,hasMore:true,nextBefore:offset+50,nextUni:0})
 vm.takePage(page(0),'replace');vm.toggle('0.IB')
 for(let n=50;n<=2000;n+=50)vm.takePage(page(n),'more')
 assert.equal(vm.bonds.value.length,2050);assert.equal(vm.bonds.value[2000].code,'2000.IB');assert.ok(vm.visRows.value.length<50);assert.equal(vm.isPicked('0.IB'),true);scope.stop()
})
test('全选绑定完整filter，切换筛选立即清选择',async()=>{
 const {vm,scope}=setup(Quote);vm.keyword.value='合成';vm.appliedKeyword.value='合成';vm.toggleAll()
 assert.equal(vm.selection().filter.keyword,'合成')
 vm.pickChip('当前状态',2);assert.equal(vm.checkedCount.value,0);scope.stop()
})
test('反转首屏请求响应只保留最新筛选',async()=>{
 const pending:Array<(r:Response)=>void>=[]
 globalThis.fetch=async()=>new Promise(r=>pending.push(r))
 const {vm,scope}=setup(Quote);const base=buildBonds()[0]
 const first=vm.loadFirst();vm.appliedKeyword.value='新';const second=vm.reloadByFilter()
 pending[1](response({source:'public',ok:true,data:[{...base,name:'新',code:'NEW.IB'}],total:1}));await second
 pending[0](response({source:'public',ok:true,data:[{...base,name:'旧',code:'OLD.IB'}],total:1}));await first
 assert.equal(vm.bonds.value[0].code,'NEW.IB');scope.stop()
})
test('发送回执期间切对手不清新输入，不拼第二份聊天',async()=>{
 let resolveReceipt!:(r:Response)=>void
 globalThis.fetch=async(url)=>String(url).includes('/receipts/')?new Promise(r=>{resolveReceipt=r}):response({ok:true,data:{cmd_id:'cmd1',status:'submitted'}})
 const {vm,scope}=setup(Monitor);vm.cps.value=[{id:'A',name:'A',bonds:[]},{id:'B',name:'B',bonds:[]}];vm.selCpId.value='A';vm.chatInput.value='first'
 const sending=vm.sendChat();await idle();vm.selCpId.value='B';vm.chatInput.value='new draft';await nextTick()
 resolveReceipt(response({ok:true,data:{status:'delivered'}}));await sending
 assert.equal(vm.chatInput.value,'new draft');assert.equal(vm.chatMsgs.value.length,0);scope.stop()
})
test('单经纪商定时刷新使用本人选定broker并替换价格',async()=>{
 const {vm,scope}=setup(Quote);vm.chanTab.value=2;vm.brokerPick.value='9';const base=buildBonds()[0];const calls:Array<{url:string;init?:RequestInit}>=[]
 vm.takePage({source:'public',ok:true,data:[base],total:1,hasMore:false,nextBefore:10,nextUni:'1'},'replace')
 globalThis.fetch=async(u,init)=>{calls.push({url:String(u),init});return response(String(u).startsWith('/api/bonds?')?{source:'public',ok:true,data:[{...base,ob:3.1}]}:{ok:true,data:{items:[]}})}
 try {
  await vm.headSync()
  const pages=calls.filter(call=>call.url.startsWith('/api/bonds?'))
  assert.equal(pages.length,1)
  const filter=JSON.parse(new URL(pages[0].url,'http://local').searchParams.get('filter')!)
  assert.equal(filter.channel,'broker');assert.equal(filter.broker,'9')
  assert.equal(vm.bonds.value[0].ob,'3.1000')
  // Aggregate worker deltas may not overwrite a specifically selected broker.
  vm.onBatch(new Map([['bond-all',[{u:base.bondUniCode||base.code,f:999999,t:1,bb:9.99}]]]))
  assert.equal(vm.bonds.value[0].ob,'3.1000')
 } finally {scope.stop()}
})
test('QT后台刷新按对话身份区分同券并携带完整筛选',async()=>{
 const {vm,scope}=setup(Quote);vm.chanTab.value=1;vm.appliedKeyword.value='合成'
 const base=buildBonds()[0];const rows=[{...base,rowId:'dialogue-a'},{...base,rowId:'dialogue-b'}]
 vm.takePage({source:'qt_private',ok:true,data:rows,total:2,hasMore:true,nextBefore:10,nextUni:'2'},'replace')
 let selection:any
 globalThis.fetch=async(u,init)=>{
  if(String(u).startsWith('/api/bonds?')) {selection=JSON.parse(new URL(String(u),'http://local').searchParams.get('filter')!);return response({source:'qt_private',ok:true,data:[{...rows[1],ob:3.2},{...rows[0],ob:3.1}]})}
  return response({ok:true,data:{items:[]}})
 }
 try {
  await vm.headSync()
  assert.equal(selection.channel,'qt');assert.equal(selection.keyword,'合成')
  assert.ok(selection.chips);assert.ok(selection.prices);assert.ok(selection.groups)
  assert.deepEqual(vm.bonds.value.map((row:any)=>[row.rowId,row.ob]),[['dialogue-b','3.2000'],['dialogue-a','3.1000']])
 } finally {scope.stop()}
})
test('服务端删除询价和底价后本地显示清除旧快照',async()=>{
 const {vm,scope}=setup(Quote);vm.serverStatus['A.IB']='询价中';vm.floorKind['A.IB']='bp';vm.floorValue['A.IB']=2
 globalThis.fetch=async()=>response({ok:true,data:{items:[]}})
 await vm.refreshBusiness();assert.equal(vm.serverStatus['A.IB'],undefined);assert.equal(vm.floorValue['A.IB'],undefined);scope.stop()
})
test('人工发送未决回执在轮询送达后收敛，不生成本地聊天副本',async()=>{
 let delivered=false
 globalThis.fetch=async(url)=>response(String(url).includes('/receipts/')?{ok:true,data:{status:delivered?'delivered':'unknown',cmd_id:'pending-1'}}:String(url).includes('/monitor/send')?{ok:true,data:{cmd_id:'pending-1',status:'submitted'}}:{ok:true,data:{messages:[]}})
 const {vm,scope}=setup(Monitor);vm.cps.value=[{id:'A',name:'A',bonds:[]}];vm.selCpId.value='A';vm.chatInput.value='awaiting'
 await vm.sendChat();assert.equal(vm.chatInput.value,'');assert.equal(vm.sendFail.value,'');delivered=true
 await vm.pollReceipts();assert.equal(vm.sendPhase.value,'delivered');assert.equal(vm.chatInput.value,'');assert.equal(vm.chatMsgs.value.length,0);scope.stop()
})
test('已有结果未知指令时人工发送仍可独立提交',async()=>{
 let sends=0
 globalThis.fetch=async(url)=>String(url).includes('/monitor/send')?(sends++,response({ok:true,data:{cmd_id:'manual-2',status:'submitted'}})):response({ok:true,data:{messages:[]}})
 const {vm,scope}=setup(Monitor);vm.cps.value=[{id:'A',name:'A',bonds:[{commandState:'UNKNOWN'}]}];vm.selCpId.value='A';vm.chatInput.value='follow-up'
 await vm.sendChat();assert.equal(sends,1);assert.equal(vm.sendPhase.value,'submitted');scope.stop()
})
test('生产sent回执使人工发送状态收敛',async()=>{
 globalThis.fetch=async(url)=>response(String(url).includes('/receipts/')?{ok:true,data:{status:'sent',cmd_id:'production-1'}}:String(url).includes('/monitor/send')?{ok:true,data:{cmd_id:'production-1',status:'pending'}}:{ok:true,data:{messages:[]}})
 const {vm,scope}=setup(Monitor);vm.cps.value=[{id:'A',name:'A',bonds:[]}];vm.selCpId.value='A';vm.chatInput.value='message';await vm.sendChat();assert.equal(vm.sendPhase.value,'delivered');scope.stop()
})
test('已有券收到静态变更即更新券种期限并移出旧筛选',()=>{
 const {vm,scope}=setup(Quote);const base={...buildBonds()[0],bondType:'中票',term:'2Y'}
 vm.activeChip['类型']=3;vm.bonds.value=[base];assert.equal(vm.rows.value.length,1)
 const out=vm.applyDelta(base,{u:base.bondUniCode||base.code,f:22,t:1000,s:{bond_uni_code:base.bondUniCode||base.code,windcode:base.code,sec_name:'更新券名',bond_type:'国债',residual_maturity:'7Y',val_yield:2.5,net_price:101,val_date:'2026-10-13'}}).row
 vm.bonds.value=[out];assert.equal(out.name,'更新券名');assert.equal(out.term,'7Y');assert.equal(out.val,'2.5/101');assert.equal(vm.rows.value.length,0);scope.stop()
})

// Private-only REST and public WebSocket ordering; real Quote SFC.
const privateProjectionSeed=()=>({...buildBonds()[0],code:'000200.IB',bondUniCode:'200',flowId:5,ib:'1.2345',ibv:'111',io:'3.4567',iov:'222',ob:'8.1000',obv:'9000',oo:'8.2000',oov:'8000',hasActiveIntent:true})
function privateProjectionSetup(){const {scope,vm}=setup(Quote);const row=privateProjectionSeed();vm.takePage({source:'public',ok:true,data:[row],total:1,hasMore:false},'replace');return {scope,vm,row}}
const privateProjectionRow=(row:any)=>({...row,flowId:-1,privateOnly:true,ob:null,obv:null,oo:null,oov:null,obs:null,oos:null,issueTime:null})

test('完成的private-only REST清空旧公开价量，保留本人的四内部值',async()=>{
 const {scope,vm,row}=privateProjectionSetup()
 globalThis.fetch=async()=>response({source:'public',ok:true,data:[privateProjectionRow(row)]})
 try {
  await vm.headSync()
  assert.equal(vm.bonds.value.length,1)
  const result=vm.bonds.value[0]
  assert.deepEqual([result.ib,result.ibv,result.io,result.iov],['1.2345','111','3.4567','222'])
  assert.deepEqual([result.ob,result.obv,result.oo,result.oov],['—','—','—','—'])
 }finally{scope.stop()}
})

test('private-only REST在途期间收到较新WS，完成时不得删掉新公开报价或内部值',async()=>{
 const {scope,vm,row}=privateProjectionSetup();let complete!:(value:Response)=>void
 globalThis.fetch=async()=>new Promise(resolve=>{complete=resolve})
 const originalWindow=globalThis.window;(globalThis as any).window={}
 try {
  const pending=vm.headSync();assert.equal(typeof complete,'function')
  vm.onBatch(new Map([['bond-all',[{u:'200',f:6,t:1800000000000,bb:9.1,bo:9.2,bbv:901,bov:902}]]]))
  complete(response({source:'public',ok:true,data:[privateProjectionRow(row)]}));await pending
  const result=vm.bonds.value[0]
  assert.equal(vm.bonds.value.length,1)
  assert.deepEqual([result.ib,result.ibv,result.io,result.iov],['1.2345','111','3.4567','222'])
  assert.deepEqual([result.ob,result.obv,result.oo,result.oov],['9.1000','901','9.2000','902'])
 }finally{scope.stop();globalThis.window=originalWindow}
})

test('滚动补读跨越三页，在途上移的未读券可补齐，历史双键原样续接',async()=>{
 const {vm,scope}=setup(Quote)
 const base=buildBonds()[0]
 const bond=(seq:number)=>({...base,code:seq+'.IB',bondUniCode:'uid-'+seq,flowId:seq})
 const original=Array.from({length:50},(_,i)=>bond(1999-i))
 const fresh=Array.from({length:150},(_,i)=>bond(2149-i))
 const data=[...fresh,...original]
 const calls:Array<[number,string]>=[]
 vm.takePage({source:'public',ok:true,data:original,total:50,hasMore:false,nextBefore:1950,nextUni:'uid-1950'},'replace')
 const el={scrollTop:420+7,clientHeight:420,scrollHeight:10000}
 vm.scroller.value=el;vm.syncViewport()
 const anchor=vm.rows.value[10].code
 globalThis.fetch=async(url,init)=>{
  const u=new URL(String(url),'http://local')
  if(u.pathname==='/api/bonds/resolve'){
   const {windcodes}=JSON.parse(String(init?.body)).selection
   assert.ok(windcodes.length<=50)
   return response({ok:true,data:data.filter(row=>windcodes.includes(row.code))})
  }
  const before=Number(u.searchParams.get('before')),uni=u.searchParams.get('beforeUni')??''
  calls.push([before,uni])
  const rest=data.filter(row=>!before || row.flowId<before || (row.flowId===before && row.bondUniCode<uni))
   .sort((a,b)=>b.flowId-a.flowId)
  const page=rest.slice(0,50),last=page.at(-1)!
  return response({source:'public',ok:true,data:page,total:data.length,hasMore:rest.length>50,nextBefore:last.flowId,nextUni:last.bondUniCode})
 }
 try {
  for(let i=0;i<4;i++){
   const n=calls.length
   await vm.headSync();await nextTick()
   assert.ok(calls.length-n<=2)
   assert.equal(vm.rows.value[Math.floor(el.scrollTop/42)].code,anchor)
   assert.equal(el.scrollTop%42,7)
   if(i===0)data.find(row=>row.flowId===2002)!.flowId=2151
  }
  assert.equal(vm.bonds.value.length,200)
  assert.equal(new Set(vm.bonds.value.map((r:any)=>r.code)).size,200)
  assert.equal(vm.bonds.value[0].code,'2002.IB')
  assert.equal(vm.beforeUni.value,'uid-1950')
  assert.ok(vm.visRows.value.length<50)
 }finally{scope.stop()}
})

test('同一轮两次头插累加像素补偿，被移除锚点用后继承接，补偿不触发历史请求',async()=>{
 const {vm,scope}=setup(Quote);const base=buildBonds()[0]
 const bond=(n:number)=>({...base,code:n+'.IB',name:'券'+n})
 const initial=Array.from({length:50},(_,i)=>bond(i))
 vm.takePage({data:initial,total:100,hasMore:true,nextBefore:111,nextUni:'broker:09/a'},'replace')
 const el={scrollTop:10*42+3,clientHeight:420,scrollHeight:1000}
 vm.scroller.value=el;vm.syncViewport()
 try{
  vm.updateAnchored([bond(-1),...vm.bonds.value])
  vm.updateAnchored([bond(-2),...vm.bonds.value])
  await nextTick()
  assert.equal(el.scrollTop,12*42+3)
  vm.updateAnchored(vm.bonds.value.filter((r:any)=>!['2.IB','3.IB','10.IB'].includes(r.code)))
  await nextTick()
  assert.equal(el.scrollTop,10*42+3)
  assert.equal(vm.rows.value[Math.floor(el.scrollTop/42)].code,'11.IB')
  el.scrollHeight=el.scrollTop+el.clientHeight
  let calls=0
  globalThis.fetch=async()=>{calls++;return response({ok:true,data:[]})}
  vm.onScroll()
  assert.equal(calls,0)
 }finally{scope.stop()}
})

nodeTest('用例结束会取消手工setup遗留的真实报价筛选防抖',async t=>{
 t.mock.timers.enable({apis:['setTimeout']})
 const seen:string[]=[]
 globalThis.fetch=async url=>{
  seen.push(new URL(String(url),'http://local').searchParams.get('filter')!)
  return response({source:'public',ok:true,data:[],total:0,hasMore:false})
 }
 await withFixtureTimers(t,()=>{
  const {vm}=setup(Quote)
  vm.appliedKeyword.value='previous'
  // No Vue unmount runs here. A queued 300ms debounce is still outstanding.
 })
 await withFixtureTimers(t,async()=>{
  const {vm}=setup(Quote)
  vm.appliedKeyword.value='current'
  t.mock.timers.tick(300)
  await new Promise<void>(done=>setImmediate(done))
  assert.deepEqual(seen.map(filter=>JSON.parse(filter).keyword),['current'])
 })
})

test('追加只推进服务端双键，翻回顶部丢弃迟到历史并保留选择',async()=>{
 const {vm,scope}=setup(Quote);const base=buildBonds()[0]
 const page=(id:string,flow:number,next:number,uni:string)=>({source:'public',ok:true,data:[{...base,code:id+'.IB',bondUniCode:id,flowId:flow}],total:4,hasMore:true,nextBefore:next,nextUni:uni})
 vm.takePage(page('a',100,100,'broker:09/z'),'replace');vm.toggle('a.IB')
 const el={scrollTop:90,clientHeight:42,scrollHeight:300}
 vm.scroller.value=el;vm.syncViewport()
 const seen:Array<[string|null,string|null]>=[]
 let finish!:(r:Response)=>void
 globalThis.fetch=async url=>{
  const q=new URL(String(url),'http://local').searchParams
  seen.push([q.get('before'),q.get('beforeUni')])
  if(seen.length===1)return response(page('b',90,90,'broker:09/k'))
  if(seen.length===2)return new Promise(resolve=>{finish=resolve})
  return response(page('new',110,110,'broker:09/new'))
 }
 try{
  await vm.loadMore()
  assert.deepEqual(vm.bonds.value.map((r:any)=>r.code),['a.IB','b.IB'])
  const late=vm.loadMore()
  el.scrollTop=0;vm.onScroll();await idle()
  finish(response(page('old',80,80,'broker:09/old')));await late
  assert.deepEqual(seen,[['100','broker:09/z'],['90','broker:09/k'],['0',null]])
  assert.deepEqual(vm.bonds.value.map((r:any)=>r.code),['new.IB'])
  assert.equal(vm.isPicked('a.IB'),true)
 }finally{scope.stop()}
})

test('顶部QT配置换版即使返回空也清除本人旧勾选',async()=>{
 const {vm,scope}=setup(Quote);const base=buildBonds()[0]
 vm.takePage({source:'public_with_private_qt',ok:true,data:[base],total:1,hasMore:false,privateCombined:true,quoteConfigRevision:'r1'},'replace')
 vm.toggle(base.code)
 globalThis.fetch=async()=>response({source:'public_with_private_qt',ok:true,data:[],total:0,privateCombined:true,quoteConfigRevision:'r2',emptyReason:'权限已变化'})
 try{await vm.headSync();assert.equal(vm.checkedCount.value,0);assert.equal(vm.bonds.value.length,0)}finally{scope.stop()}
})

test('显式勾选按单经纪商筛选解析，等业务刷新时改选则不开旧RFQ',async()=>{
 const {imLinks}=await import('../../src/lib/imLink')
 const old=imLinks.value
 imLinks.value=[{id:'local',active:true,tested:true,account_uid:'isolated',workbench_id:'local'}] as any
 const {vm,scope}=setup(Quote);const row=buildBonds()[0]
 let resolveStatus!:(r:Response)=>void
 let selection:any
 globalThis.fetch=async(url,init)=>{
  if(String(url)==='/api/bonds/resolve'){
   selection=JSON.parse(String(init?.body)).selection
   return response({ok:true,data:[row]})
  }
  if(String(url).includes('/rfq/status'))return new Promise(resolve=>{resolveStatus=resolve})
  return response({ok:true,data:{items:[]}})
 }
 try{
  vm.chanTab.value=2;vm.brokerPick.value='9';vm.toggle(row.code)
  const opening=vm.startRfq();await idle()
  assert.deepEqual(selection.windcodes,[row.code])
  assert.equal(selection.filter.channel,'broker');assert.equal(selection.filter.broker,'9')
  vm.toggle(row.code);vm.toggle('other.IB')
  resolveStatus(response({ok:true,data:{items:[]}}))
  await opening
  assert.equal(vm.rfqOpen.value,false)
 }finally{scope.stop();imLinks.value=old}
})

test('默认全部报价的显式三券只带windcodes，应用筛选后携带filter',()=>{
 const {vm,scope}=setup(Quote)
 try{
  const codes=['A.IB','B.IB','C.IB']
  for(const code of codes)vm.toggle(code)
  assert.deepEqual(vm.selection(),{windcodes:codes})
  vm.appliedKeyword.value='债'
  vm.toggle('A.IB')
  assert.equal(vm.selection().filter.keyword,'债')
 }finally{scope.stop()}
})

test('历史页同域换版分批重验；旧字段立即清空，撤权身份移除，保留历史双键和锚点',async()=>{
 const {vm,scope}=setup(Quote),base=buildBonds()[0]
 const originals=Array.from({length:64},(_,i)=>({...base,code:i+'.IB',name:'券'+i,ib:'8.8888',flowId:200-i}))
 const meta={source:'public_with_private_qt',ok:true,privateCombined:true,quoteConfigRevision:'old',total:100,hasMore:true}
 vm.takePage({...meta,data:originals.slice(0,50),nextBefore:151,nextUni:'old:first'},'replace')
 vm.takePage({...meta,data:originals.slice(50),nextBefore:137,nextUni:'opaque:tail'},'more')
 vm.pageIndex.value=1;vm.toggle('2.IB');vm.modalBond.value=originals[2]
 const el={scrollTop:42*21+7,clientHeight:420,scrollHeight:2900}
 vm.scroller.value=el;vm.syncViewport()
 let first=true,deny=false
 const sizes:number[]=[]
 let finish!:(r:Response)=>void
 const fresh={...meta,privateCombined:false,quoteConfigRevision:'new'}
 globalThis.fetch=async(url,init)=>{
  if(String(url).startsWith('/api/bonds?'))return response({...fresh,data:[originals[0]],nextBefore:199,nextUni:'new:first'})
  if(String(url)==='/api/bonds/resolve'){
   const ids=JSON.parse(String(init?.body)).selection.windcodes
   sizes.push(ids.length)
   if(first){first=false;return new Promise(resolve=>{finish=resolve})}
   if(!deny){deny=true;return response({...fresh,quoteConfigRevision:'newer',data:[]})}
   return response({...fresh,data:originals.filter(row=>ids.includes(row.code)&&row.code!=='2.IB').map(row=>({...row,ib:null}))})
  }
  return response({ok:true,data:{items:[]}})
 }
 try{
  const changing=vm.headSync();await idle()
  assert.equal(vm.bonds.value.length,0);assert.equal(vm.modalBond.value,null)
  assert.equal(vm.checkedCount.value,0);assert.equal(vm.beforeUni.value,'opaque:tail')
  vm.onBatch(new Map([['bond-all',[{u:'3.IB',f:99999,bb:8.88}]]]))
  finish(response({...fresh,data:originals.slice(0,50)}))
  await changing
  assert.equal(vm.bonds.value.length,0) // Mixed revisions never partially publish.
  assert.equal(vm.pageIndex.value,1)
  await vm.headSync()
  assert.deepEqual(sizes,[50,14,50,14])
  assert.equal(vm.bonds.value.length,63)
  assert.equal(vm.bonds.value.some((r:any)=>r.code==='2.IB'||r.ib==='8.8888'),false)
  assert.equal(vm.pageIndex.value,1);assert.equal(vm.beforeUni.value,'opaque:tail')
  assert.equal(el.scrollTop,42*20+7)
  assert.equal(vm.rows.value[Math.floor(el.scrollTop/42)].code,'21.IB')
 }finally{scope.stop()}
})

test('同域顶部迟到空页仅保留版本前进的公开券，下一次无竞态读取删除',async()=>{
 const originalWindow=globalThis.window;(globalThis as any).window={}
 const {vm,scope,row}=privateProjectionSetup()
 const other={...row,code:'000201.IB',bondUniCode:'201'}
 vm.takePage({source:'public',ok:true,data:[row,other],total:2,nextBefore:5,nextUni:'201'},'replace')
 let finish!:(r:Response)=>void
 globalThis.fetch=async()=>new Promise(resolve=>{finish=resolve})
 try{
  const pending=vm.headSync()
  vm.onBatch(new Map([['bond-all',[{u:'200',f:6,t:2,bb:9.1},{u:'201',f:5,t:1,bb:8.1}]]]))
  finish(response({source:'public',ok:true,data:[],total:0,nextBefore:0,nextUni:0}))
  await pending
  assert.deepEqual(vm.bonds.value.map((v:any)=>[v.code,v.ob,v.ib]),[[row.code,'9.1000','—']])
  assert.equal(vm.total.value,1)
  globalThis.fetch=async()=>response({source:'public',ok:true,data:[],total:0})
  await vm.headSync();assert.equal(vm.bonds.value.length,0);assert.equal(vm.total.value,0)
 }finally{scope.stop();globalThis.window=originalWindow}
})

test('部分缺行的顶部竞态仍取服务端双键、排序和50行上限，权限换版不继承缺行',async()=>{
 const originalWindow=globalThis.window;(globalThis as any).window={}
 const {vm,scope,row}=privateProjectionSetup()
 const page=(revision:string)=>({source:'public',ok:true,privateCombined:false,quoteConfigRevision:revision,total:90,hasMore:true,nextBefore:10,nextUni:'opaque:tie',
  data:Array.from({length:50},(_,i)=>({...row,code:'other'+i+'.IB',bondUniCode:String(i),flowId:59-i}))})
 let finish!:(r:Response)=>void
 globalThis.fetch=async()=>new Promise(resolve=>{finish=resolve})
 try{
  vm.takePage({...page('v1'),data:[row]},'replace')
  const pending=vm.headSync()
  vm.onBatch(new Map([['bond-all',[{u:'200',f:80,bb:9.2}]]]))
  finish(response(page('v1')));await pending
  assert.equal(vm.bonds.value.length,50);assert.equal(vm.bonds.value[0].code,row.code)
  assert.equal(vm.bonds.value.at(-1).flowId,11);assert.equal(vm.beforeUni.value,'opaque:tie')
  const changed=vm.headSync()
  vm.onBatch(new Map([['bond-all',[{u:'200',f:81,bb:9.3}]]]))
  finish(response(page('v2')));await changed
  assert.ok(vm.bonds.value.every((v:any)=>v.code!==row.code))
 }finally{scope.stop();globalThis.window=originalWindow}
})
