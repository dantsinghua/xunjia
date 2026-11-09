import {test, afterEach} from 'node:test';
import assert from 'node:assert/strict';
import {effectScope} from '../../web/node_modules/vue/dist/vue.runtime.esm-bundler.js';
import Quote from '../../web/src/pages/Quote.vue';
import {api} from '../../web/src/api';
import {clearImState} from '../../web/src/lib/imLink';

const scopes:any[]=[];
const timers:any[]=[];
const nativeTimeout=globalThis.setTimeout;
globalThis.setTimeout=((fn:any,delay:any,...args:any[])=>{const id=nativeTimeout(fn,delay,...args);timers.push(id);return id}) as any;
(globalThis as any).window={};
(globalThis as any).document={removeEventListener(){},addEventListener(){}};
console.warn=()=>{};
const response=(data:any)=>new Response(JSON.stringify(data),{status:200});
const base={code:'DPR.IB',name:'合成券',bondUniCode:'uni-dpr',flowId:10,status:'待询价',tags:[],ob:2.0,oo:2.1,obs:'public',oos:'public',ib:'—',io:'—'};
const setup=()=>{const scope=effectScope();scopes.push(scope);return scope.run(()=>(Quote as any).setup({}, {expose(){},emit(){}}));};
const frame=(row:any=base,revision='same-revision')=>({ok:true,data:[row],total:150,hasMore:true,nextBefore:10,nextUni:77,privateCombined:false,quoteConfigRevision:revision});
afterEach(()=>{for(const scope of scopes.splice(0))scope.stop();for(const id of timers.splice(0))clearTimeout(id);clearImState()});

for(const privateCombined of [false,true])test('DPR06 actual API normalizers preserve quoteConfigRevision with privateCombined='+privateCombined,async()=>{
  globalThis.fetch=async()=>response({...frame(),privateCombined});
  const listed:any=await api.bonds(0,50);
  const resolved:any=await api.resolveBonds({windcodes:[base.code]});
  for(const value of [listed,resolved]){
    assert.equal(value.quoteConfigRevision,'same-revision');
    assert.equal(value.privateCombined,privateCombined);
    assert.equal(value.data[0].code,base.code);
  }
});

async function unchangedRevisionRace(page:any){
  let release:any;
  globalThis.fetch=async(u)=>String(u).includes('/resolve')?new Promise(r=>release=r):response({ok:true,data:{items:[]}});
  const refresh=page.headSync();
  page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:11,t:1000,bb:2.5}]]]));
  assert.equal(Number(page.bonds.value[0].ob),2.5);
  release(response({...frame(),data:[{...base,status:'已报价',ib:3.1}]}));
  await refresh;
  assert.equal(Number(page.bonds.value[0].ob),2.5);
  assert.equal(page.bonds.value[0].flowId,11);
  assert.equal(Number(page.bonds.value[0].ib),3.1,'Private business projection must still advance');
}

test('DPR06 first takePage initializes unchanged revision before an in-flight public WS update',async()=>{
  const page=setup();page.takePage(frame(),'replace');
  await unchangedRevisionRace(page);
});

test('DPR06 actual loadFirst and initial headSync keep newer public WS under unchanged revision',async()=>{
  globalThis.fetch=async(u)=>String(u).includes('/api/bonds?')?response(frame()):response({ok:true,data:{items:[]}});
  const page=setup();await page.loadFirst();
  assert.equal(page.bonds.value[0].code,base.code);
  await unchangedRevisionRace(page);
});

test('DPR06 cached historical page retains refreshed revision and cursor across navigation',async()=>{
  let lists=0;
  globalThis.fetch=async(u)=>{
    if(String(u).includes('/api/bonds?')){
      const index=lists++;
      const row=index===1?base:{...base,code:'OTHER-'+index,bondUniCode:'other-'+index};
      return response({...frame(row,index===1?'old-revision':'same-revision'),nextBefore:100-index,nextUni:77-index});
    }
    return String(u).includes('/resolve')?response(frame()):response({ok:true,data:{items:[]}});
  };
  const page=setup();await page.loadFirst();await page.loadMore();
  assert.equal(page.pageIndex.value,1);
  await page.headSync(); // Same mode, real revision transition must be cached.
  await page.loadMore();await page.previousPage();
  assert.equal(lists,3,'Returning to the historical page must use its cached membership');
  assert.equal(page.pageIndex.value,1);
  assert.equal(page.beforeUni.value,76);
  await unchangedRevisionRace(page);
  assert.equal(page.pageIndex.value,1);
  assert.equal(page.beforeUni.value,76);
  assert.deepEqual(page.bonds.value.map((row:any)=>row.code),[base.code]);
});
