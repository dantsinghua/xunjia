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
const frame=(row:any=base,revision='same-revision')=>({ok:true,data:[row],total:150,hasMore:true,nextBefore:10,nextUni:77,source:'public',privateCombined:false,quoteConfigRevision:revision});
afterEach(()=>{for(const scope of scopes.splice(0))scope.stop();for(const id of timers.splice(0))clearTimeout(id);clearImState()});

for(const privateCombined of [false,true])test('DPR06 actual API normalizers preserve quoteConfigRevision with privateCombined='+privateCombined,async()=>{
  globalThis.fetch=async()=>response({...frame(),source:privateCombined?'public_with_private_qt':'public',privateCombined});
  const listed:any=await api.bonds(0,50);
  const resolved:any=await api.resolveBonds({windcodes:[base.code]});
  for(const value of [listed,resolved]){
    assert.equal(value.quoteConfigRevision,'same-revision');
    assert.equal(value.privateCombined,privateCombined);
    assert.equal(value.data[0].code,base.code);
  }
});

async function unchangedRevisionRace(page:any, historyRows:any[]=[]){
  let release:any;
  globalThis.fetch=async(u,init)=>{
    const path=new URL(String(u),'http://localhost').pathname;
    if(path==='/api/bonds')return new Promise(r=>release=r);
    if(path==='/api/bonds/resolve'){
      const selected=JSON.parse(String(init?.body)).selection.windcodes;
      const rows=[{...base,status:'已报价',ib:3.1},...historyRows];
      return response({...frame(),data:rows.filter(row=>selected.includes(row.code))});
    }
    return response({ok:true,data:{items:[]}});
  };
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

test('DPR06 historical append preserves anchor and composite cursor across QT revision changes',async()=>{
  const history={...base,code:'HISTORY.IB',bondUniCode:'hist-uni',flowId:8};
  const oldest={...base,code:'OLDEST.IB',bondUniCode:'last-uni',flowId:6};
  let revision='old-revision';
  const cursors:Array<[string,string]>=[];
  globalThis.fetch=async(u)=>{
    const url=new URL(String(u),'http://localhost');
    if(url.pathname==='/api/bonds'){
      const before=url.searchParams.get('before')!;
      const uni=url.searchParams.get('beforeUni') || '';
      cursors.push([before,uni]);
      if(before==='0')return response({...frame(base,revision),total:3,nextBefore:10,nextUni:base.bondUniCode});
      if(before==='10' && uni===base.bondUniCode)return response({...frame(history,revision),total:3,nextBefore:8,nextUni:history.bondUniCode});
      if(before==='8' && uni===history.bondUniCode)return response({...frame(oldest,revision),total:3,hasMore:false,nextBefore:6,nextUni:oldest.bondUniCode});
      throw new Error('Unexpected history cursor: '+before+'/'+uni);
    }
    if(url.pathname==='/api/bonds/resolve')return response({...frame(base,revision),data:[base,history,oldest]});
    return response({ok:true,data:{items:[]}});
  };
  const page=setup();await page.loadFirst();await page.loadMore();
  const scroller={scrollTop:51,clientHeight:200};
  page.scroller.value=scroller;page.syncViewport();
  revision='same-revision';cursors.length=0;
  await page.headSync();
  assert.equal(page.pageIndex.value,1);
  assert.equal(page.beforeUni.value,history.bondUniCode);
  assert.equal(page.bonds.value[1].code,history.code);
  assert.equal(scroller.scrollTop,51);
  assert(cursors.some(([before])=>before==='0'),'Refresh must read the new head projection');
  await page.loadMore();
  assert.deepEqual(cursors.filter(([before])=>before!=='0'),[['8',history.bondUniCode]]);
  assert.equal(page.pageIndex.value,2);
  assert.equal(scroller.scrollTop,51);
  assert.deepEqual(page.bonds.value.map((row:any)=>row.code),[base.code,history.code,oldest.code]);
  assert.equal(page.beforeUni.value,oldest.bondUniCode);
  assert.equal(page.hasMore.value,false);
  await unchangedRevisionRace(page,[history,oldest]);
  assert.equal(page.pageIndex.value,2);
  assert.equal(scroller.scrollTop,51);
  assert.deepEqual(page.bonds.value.map((row:any)=>row.code),[base.code,history.code,oldest.code]);
  assert.equal(page.beforeUni.value,oldest.bondUniCode);
  // Only explicit return-to-top starts a new first page and resets the viewport.
  const returnReads:string[]=[];
  globalThis.fetch=async(u)=>{
    const url=new URL(String(u),'http://localhost');
    if(url.pathname!=='/api/bonds')return response({ok:true,data:{items:[]}});
    returnReads.push(url.searchParams.get('before')!);
    return response({...frame(base,revision),nextUni:base.bondUniCode});
  };
  await page.refreshLatest();
  assert.deepEqual(returnReads,['0']);
  assert.equal(page.pageIndex.value,0);
  assert.equal(scroller.scrollTop,0);
  assert.equal(page.scrollTop.value,0);
  assert.equal(page.beforeUni.value,base.bondUniCode);
  assert.deepEqual(page.bonds.value.map((row:any)=>row.code),[base.code]);
});
