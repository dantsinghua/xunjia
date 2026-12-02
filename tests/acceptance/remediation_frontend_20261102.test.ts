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
const seed=(page:any,rows=[base])=>page.takePage(head(rows),'replace');
function head(rowList:any[], extra:any={}) {
 const tail=rowList.at(-1);
 return {ok:true,data:rowList,total:rowList.length,hasMore:false,nextBefore:tail?.flowId??0,
   nextUni:tail?.bondUniCode??0,source:'public',privateCombined:false,quoteConfigRevision:'public',...extra};
}
function isHead(url:string) {
 const parsed=new URL(url,'http://localhost');
 return parsed.pathname==='/api/bonds' && parsed.searchParams.get('before')==='0';
}
function slowHead() {
 let release!:(r:Response)=>void, entered!:()=>void;
 const started=new Promise<void>(done=>{entered=done});
 globalThis.fetch=async(u)=>isHead(String(u))?new Promise<Response>(done=>{release=done;entered()}):response({ok:true,data:{items:[]}});
 return {started,finish:(r:Response)=>release(r)};
}
afterEach(()=>{for(const scope of scopes.splice(0))scope.stop();for(const id of timers.splice(0))clearTimeout(id);clearImState()});

test('XCR09 newer WS public price survives slow REST while private projection advances',async()=>{
 const gate=slowHead();
 const page=setup();seed(page);const pending=page.headSync();await gate.started;
 page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:30,t:1000,bb:3.3}]]]));
 gate.finish(response(head([{...base,flowId:20,ob:2.2,status:'已报价',ib:'3.1111',hasActiveIntent:true}])));await pending;
 assert.equal(page.bonds.value[0].flowId,30);assert.equal(Number(page.bonds.value[0].ob),3.3);
 assert.equal(page.bonds.value[0].status,'已报价');assert.equal(page.bonds.value[0].ib,'3.1111');
});
test('XCR09 late filtered-out REST cannot erase an in-flight WS update',async()=>{
 const gate=slowHead();
 const page=setup();seed(page,[{...base,ib:"9.9999",status:"已报价",hasActiveIntent:true}]);const pending=page.headSync();await gate.started;
 page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:30,t:1000,bb:3.3}]]]));gate.finish(response(head([])));await pending;
 assert.equal(page.bonds.value.length,1);assert.equal(Number(page.bonds.value[0].ob),3.3);
 assert.equal(page.bonds.value[0].ib,'—');assert.equal(page.bonds.value[0].hasActiveIntent,false);
});
test('XCR10 empty first page discovers newly available members',async()=>{
 const calls:string[]=[];globalThis.fetch=async(u)=>{calls.push(String(u));return String(u).includes('/api/bonds?')?response({source:'public',ok:true,data:[base],total:1,hasMore:false}):response({ok:true,data:{items:[]}})};
 const page=setup();seed(page,[]);await page.headSync();
 assert.equal(page.bonds.value.length,1);assert.equal(page.total.value,1);assert(calls.some(u=>u.includes('/api/bonds?')));
});
test('XCR10 new head identity is prepended without moving the historical anchor',async()=>{
 const fresh={...base,code:'NEW.IB',name:'新合成券',bondUniCode:'brand-new',flowId:80};
 const anchor={...base,code:'ANCHOR.IB',bondUniCode:'anchor',flowId:9};
 const page=setup();seed(page,[base,anchor]);
 const scroller={scrollTop:51,clientHeight:200};
 page.scroller.value=scroller;page.syncViewport();
 globalThis.fetch=async(u,init)=>{
   const path=new URL(String(u),'http://localhost').pathname;
   if(isHead(String(u)))return response(head([fresh,base],{total:3,hasMore:true}));
   if(path==='/api/bonds'){
     const query=new URL(String(u),'http://localhost').searchParams;
     assert.equal(query.get('before'),'10');assert.equal(query.get('beforeUni'),base.bondUniCode);
     return response(head([anchor],{total:3}));
   }
   if(path==='/api/bonds/resolve'){
     const codes=JSON.parse(String(init?.body)).selection.windcodes;
     return response(head([fresh,base,anchor].filter(row=>codes.includes(row.code))));
   }
   return response({ok:true,data:{items:[]}});
 };
 page.onBatch(new Map([['bond-all',[{u:'brand-new',f:80,t:1000,bb:4.5}]]]));
 await page.headSync();await nextTick();
 assert.equal(page.pageIndex.value,0);
 assert.deepEqual(page.bonds.value.map((x:any)=>x.code),[fresh.code,base.code,anchor.code]);
 assert.equal(page.scrollTop.value,93);assert.equal(scroller.scrollTop,93);
 assert.equal(page.beforeUni.value,anchor.bondUniCode,'History must keep its original server cursor');
});
test('XCR11 account switch clears private overlays and open detail immediately',async()=>{
 globalThis.fetch=async()=>response({source:'public',ok:true,data:[],total:0});
 imBinding.value={account_uid:'synthetic-A',workbench_id:'wb',version:1} as any;
 const page=setup();page.serverStatus[base.code]='已报价';page.floorKind[base.code]='yield';page.floorValue[base.code]=9.99;page.modalBond.value=base;
 imBinding.value={account_uid:'synthetic-B',workbench_id:'wb',version:2} as any;await nextTick();seed(page);
 assert.equal(page.rows.value[0].status,'待询价');assert.equal(page.rows.value[0].dispIb,'—');assert.equal(page.modalBond.value,null);
});
test('XCR11 late previous-account REST is fenced after binding change',async()=>{
 const gate=slowHead();
 imBinding.value={account_uid:'synthetic-A',workbench_id:'wb',version:1} as any;
 const page=setup();seed(page);const pending=page.headSync();await gate.started;
 imBinding.value={account_uid:'synthetic-B',workbench_id:'wb',version:2} as any;await nextTick();
 gate.finish(response(head([{...base,status:'已报价',ib:'9.99'}])));await pending;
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
 let failed=true;globalThis.fetch=async(u)=>isHead(String(u))?failed?response({hint:'synthetic projection failure'},503):response(head([{...base,flowId:40,ob:4.4}])):response({ok:true,data:{items:[]}});
 const page=setup();seed(page);await page.headSync();assert.equal(Number(page.bonds.value[0].ob),2);assert.match(page.feedHint.value,/过期/);
 failed=false;await page.headSync();assert.equal(Number(page.bonds.value[0].ob),4.4);assert.equal(page.feedHint.value,'');
});
