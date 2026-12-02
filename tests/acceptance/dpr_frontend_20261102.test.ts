import {test, afterEach} from 'node:test';
import assert from 'node:assert/strict';
import {effectScope} from '../../web/node_modules/vue/dist/vue.runtime.esm-bundler.js';
import Quote from '../../web/src/pages/Quote.vue';
import {clearImState} from '../../web/src/lib/imLink';

const scopes:any[]=[];
const timers:any[]=[];
const nativeTimeout=globalThis.setTimeout;
globalThis.setTimeout=((fn:any,delay:any,...args:any[])=>{const id=nativeTimeout(fn,delay,...args);timers.push(id);return id}) as any;
(globalThis as any).window={};
(globalThis as any).document={removeEventListener(){},addEventListener(){}};
console.warn=()=>{};
const response=(data:any)=>new Response(JSON.stringify(data),{status:200});
const base={code:'SYNTHETIC.IB',name:'合成券',bondUniCode:'uni-test',flowId:10,status:'待询价',tags:[],ob:'2.0000',oo:'2.1000',obv:'100',oov:'100',obs:'public',oos:'public',ib:'—',io:'—',val:'2.05/100',term:'2Y'};
const setup=()=>{const scope=effectScope();scopes.push(scope);return scope.run(()=>(Quote as any).setup({}, {expose(){},emit(){}}));};
afterEach(()=>{for(const scope of scopes.splice(0))scope.stop();for(const id of timers.splice(0))clearTimeout(id);clearImState()});

for(const initialPrivate of [false,true])test('DPR06 current historical page handles mode switch '+initialPrivate+' -> '+!initialPrivate,async()=>{
  const page=setup();
  const sibling={...base,code:'OLDER.IB',bondUniCode:'older',flowId:9};
  let mode=initialPrivate, revision='initial';
  const revoked={...base,code:'OLD.IB',bondUniCode:'old-uni',flowId:8};
  let resolveStarted!:()=>void, finishReview!:()=>void;
  const reviewing=new Promise<void>(done=>{resolveStarted=done});
  const calls:URL[]=[];
  globalThis.fetch=async(u)=>{
    const url=new URL(String(u),'http://localhost');
    calls.push(url);
    const row={...base,ob:mode?1.8:2.2,obs:mode?'QT':'public'};
    const cursor=url.searchParams.get('before');
    if(url.pathname==='/api/bonds'){
      assert.ok(cursor==='0' || (cursor==='10' && url.searchParams.get('beforeUni')===base.bondUniCode));
      const history=cursor==='10';
      const data=history?[sibling,revoked]:[row];
      return response({ok:true,data,total:mode===initialPrivate?3:2,hasMore:!history,nextBefore:history?8:10,
        nextUni:data[data.length-1].bondUniCode,source:mode?'public_with_private_qt':'public',privateCombined:mode,quoteConfigRevision:revision});
    }
    if(url.pathname==='/api/bonds/resolve'){
      resolveStarted();await new Promise<void>(done=>{finishReview=done});
      return response({ok:true,data:[row,sibling],source:mode?'public_with_private_qt':'public',privateCombined:mode,quoteConfigRevision:revision});
    }
    return response({ok:true,data:{items:[]}});
  };
  await page.loadFirst();
  await page.loadMore();
  const scroller={scrollTop:42,clientHeight:200};
  page.scroller.value=scroller;
  page.syncViewport();
  assert.equal(page.pageIndex.value,1);
  assert.equal(page.beforeUni.value,revoked.bondUniCode);
  assert.deepEqual(page.bonds.value.map((r:any)=>r.code),[base.code,sibling.code,revoked.code]);
  mode=!mode;revision='new-mode';calls.length=0;
  const refresh=page.headSync();await reviewing;
  assert.deepEqual(page.bonds.value,[],'Old private rows must not remain visible during permission review');
  finishReview();await refresh;
  assert.equal(page.privateCombined.value,mode);
  assert.equal(page.pageIndex.value,1);
  assert.equal(page.beforeUni.value,'old-uni');
  assert.deepEqual(page.bonds.value.map((r:any)=>r.code),[base.code,sibling.code]);
  assert.equal(Number(page.bonds.value[0].ob),mode?1.8:2.2);
  assert.equal(page.scrollTop.value,42);
  assert.equal(scroller.scrollTop,42);
  assert(calls.some(u=>u.pathname==='/api/bonds' && u.searchParams.get('before')==='0'));
  page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:101,t:1000,bb:2.5,bbs:'public-stream'}]]]));
  assert.equal(Number(page.bonds.value[0].ob),initialPrivate?2.5:1.8);
});

test('DPR06 equal public flow version still applies a newly enabled private projection',async()=>{
  let enabled=false;
  globalThis.fetch=async(u)=>{
    const path=new URL(String(u),'http://localhost').pathname;
    if(path==='/api/bonds' || path==='/api/bonds/resolve')return response({
      ok:true,data:[enabled?{...base,ob:1.8,obs:'QT'}:base],total:1,hasMore:false,
      nextBefore:10,nextUni:base.bondUniCode,source:enabled?'public_with_private_qt':'public',privateCombined:enabled,quoteConfigRevision:enabled?'enabled':'initial'});
    return response({ok:true,data:{items:[]}});
  };
  const page=setup();await page.loadFirst();enabled=true;
  await page.headSync();
  assert.equal(Number(page.bonds.value[0].ob),1.8);
  page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:11,t:1000,bb:2.5}]]]));
  assert.equal(Number(page.bonds.value[0].ob),1.8);
});
