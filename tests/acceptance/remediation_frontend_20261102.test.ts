import {test, afterEach} from 'node:test';
import assert from 'node:assert/strict';
import {effectScope, nextTick} from '../../web/node_modules/vue/dist/vue.runtime.esm-bundler.js';
import Quote from '../../web/src/pages/Quote.vue';
import {api} from '../../web/src/api';
import {imBinding,clearImState} from '../../web/src/lib/imLink';
const scopes:any[]=[];
const timers:any[]=[];
const nativeTimeout=globalThis.setTimeout;
globalThis.setTimeout=((fn:any,delay:any,...args:any[])=>{const id=nativeTimeout(fn,delay,...args);timers.push(id);return id}) as any;
(globalThis as any).window={};
(globalThis as any).document={removeEventListener(){},addEventListener(){}};
console.warn=()=>{};
const response=(data:any,status=200)=>new Response(JSON.stringify(data),{status});
const base={code:'SYNTHETIC.IB',name:'合成券',bondUniCode:'uni-test',flowId:10,status:'待询价',tags:[],ob:'2.0000',oo:'2.1000',obv:'100',oov:'100',obs:'合成',oos:'合成',ib:'—',io:'—',val:'2.05/100',term:'2Y'};
const setup=()=>{const scope=effectScope();scopes.push(scope);return scope.run(()=>(Quote as any).setup({}, {expose(){},emit(){}}));};
const seed=(page:any,rows=[base])=>page.takePage({ok:true,data:rows,total:rows.length,hasMore:false,nextBefore:0},'replace');
afterEach(()=>{for(const scope of scopes.splice(0))scope.stop();for(const id of timers.splice(0))clearTimeout(id);clearImState()});

test('XCR09 newer WS public price survives slow REST while private projection advances',async()=>{
 let held:any;globalThis.fetch=async(u)=>String(u).includes('/resolve')?new Promise(r=>held=r):response({ok:true,data:{items:[]}});
 const page=setup();seed(page);const pending=page.headSync();await Promise.resolve();
 page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:30,t:1000,bb:3.3}]]]));
 held(response({ok:true,data:[{...base,flowId:20,ob:2.2,status:'已报价',ib:'3.1111',hasActiveIntent:true}]}));await pending;
 assert.equal(page.bonds.value[0].flowId,30);assert.equal(Number(page.bonds.value[0].ob),3.3);
 assert.equal(page.bonds.value[0].status,'已报价');assert.equal(page.bonds.value[0].ib,'3.1111');
});
test('XCR09 late filtered-out REST cannot erase an in-flight WS update',async()=>{
 let held:any;globalThis.fetch=async(u)=>String(u).includes('/resolve')?new Promise(r=>held=r):response({ok:true,data:{items:[]}});
 const page=setup();seed(page);const pending=page.headSync();await Promise.resolve();
 page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:30,t:1000,bb:3.3}]]]));held(response({ok:true,data:[]}));await pending;
 assert.equal(page.bonds.value.length,1);assert.equal(Number(page.bonds.value[0].ob),3.3);
});
test('XCR10 empty first page discovers newly available members',async()=>{
 const calls:string[]=[];globalThis.fetch=async(u)=>{calls.push(String(u));return String(u).includes('/api/bonds?')?response({ok:true,data:[base],total:1,hasMore:false}):response({ok:true,data:{items:[]}})};
 const page=setup();seed(page,[]);await page.headSync();
 assert.equal(page.bonds.value.length,1);assert.equal(page.total.value,1);assert(calls.some(u=>u.includes('/api/bonds?')));
});
test('XCR10 unseen identity advertises explicit refresh without changing historical page',async()=>{
 globalThis.fetch=async(u)=>String(u).includes('/resolve')?response({ok:true,data:[base]}):response({ok:true,data:{items:[]}});
 const page=setup();seed(page);page.pageIndex.value=2;
 page.onBatch(new Map([['bond-all',[{u:'brand-new',f:80,t:1000,bb:4.5}]]]));await page.headSync();
 assert.equal(page.latestAvailable.value,true);assert.equal(page.pageIndex.value,2);
 assert.deepEqual(page.bonds.value.map((x:any)=>x.code),[base.code]);
});
test('XCR11 account switch clears private overlays and open detail immediately',async()=>{
 globalThis.fetch=async()=>response({ok:true,data:[],total:0});
 imBinding.value={account_uid:'synthetic-A',workbench_id:'wb',version:1} as any;
 const page=setup();page.serverStatus[base.code]='已报价';page.floorKind[base.code]='yield';page.floorValue[base.code]=9.99;page.modalBond.value=base;
 imBinding.value={account_uid:'synthetic-B',workbench_id:'wb',version:2} as any;await nextTick();seed(page);
 assert.equal(page.rows.value[0].status,'待询价');assert.equal(page.rows.value[0].dispIb,'—');assert.equal(page.modalBond.value,null);
});
test('XCR11 late previous-account REST is fenced after binding change',async()=>{
 let held:any;globalThis.fetch=async(u)=>String(u).includes('/resolve')?new Promise(r=>held=r):response({ok:true,data:{items:[]}});
 imBinding.value={account_uid:'synthetic-A',workbench_id:'wb',version:1} as any;
 const page=setup();seed(page);const pending=page.headSync();await Promise.resolve();
 imBinding.value={account_uid:'synthetic-B',workbench_id:'wb',version:2} as any;await nextTick();
 held(response({ok:true,data:[{...base,status:'已报价',ib:'9.99'}]}));await pending;
 assert.equal(page.bonds.value.length,0);assert.deepEqual(Object.keys(page.serverStatus),[]);
});
for(const valuation of ['2.1234/100','—','0/100'])test('XCR12 +/-2 BP remains exact with valuation '+valuation,()=>{
 const page=setup();seed(page,[{...base,val:valuation}]);page.floorKind[base.code]='bp';page.floorValue[base.code]=2;page.intentMode.value='bp';
 assert.equal(page.rows.value[0].dispIb,'估值+2.0BP');assert.equal(page.rows.value[0].dispIo,'估值−2.0BP');
});
test('XCR13 public detail survives separate private failure and private retry remains explicit',async()=>{
 let failed=true;const calls:string[]=[];
 globalThis.fetch=async(u)=>{calls.push(String(u));return String(u).includes('/counterparties')?response(failed?{ok:false,hint:'synthetic private projection unavailable'}:{ok:true,data:[]}):response({ok:true,data:{bond:base,instructions:[],trades:[]}})};
 const publicDetail=await api.bond(base.code);
 assert.equal(publicDetail.ok,true);assert.equal(publicDetail.data.bond.code,base.code);
 assert.deepEqual(calls,['/api/bond/'+base.code]);
 const privateFailure=await api.counterparties();
 assert.equal(privateFailure.ok,false);assert.match(privateFailure.hint||'',/synthetic private projection unavailable/);
 failed=false;assert.equal((await api.counterparties()).ok,true);
});
test('XCR14 market refresh failure retains last price with visible stale status and clears on recovery',async()=>{
 let failed=true;globalThis.fetch=async(u)=>String(u).includes('/resolve')?failed?response({hint:'synthetic projection failure'},503):response({ok:true,data:[{...base,flowId:40,ob:4.4}]}):response({ok:true,data:{items:[]}});
 const page=setup();seed(page);await page.headSync();assert.equal(Number(page.bonds.value[0].ob),2);assert.match(page.feedHint.value,/过期/);
 failed=false;await page.headSync();assert.equal(Number(page.bonds.value[0].ob),4.4);assert.equal(page.feedHint.value,'');
});
