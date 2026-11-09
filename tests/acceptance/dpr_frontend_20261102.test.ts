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
  page.takePage({ok:true,data:[{...base,obs:initialPrivate?'QT':'public'}],total:100,hasMore:true,nextBefore:8,nextUni:77,privateCombined:initialPrivate,quoteConfigRevision:'initial'},'replace');
  page.pageIndex.value=2;
  const calls:string[]=[];
  globalThis.fetch=async(u)=>{
    calls.push(String(u));
    return String(u).includes('/resolve')?response({ok:true,data:[{...base,ob:initialPrivate?2.2:1.8,obs:initialPrivate?'public':'QT'}],privateCombined:!initialPrivate,quoteConfigRevision:'new-mode'}):response({ok:true,data:{items:[]}});
  };
  await page.headSync();
  assert.equal(page.privateCombined.value,!initialPrivate);
  assert.equal(page.pageIndex.value,2);
  assert.equal(page.beforeUni.value,77);
  assert.deepEqual(page.bonds.value.map((r:any)=>r.code),[base.code]);
  assert(!calls.some(u=>u.includes('/api/bonds?')), 'Mode refresh must not reset historical pagination');
  page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:101,t:1000,bb:2.5,bbs:'public-stream'}]]]));
  assert.equal(Number(page.bonds.value[0].ob),initialPrivate?2.5:1.8);
});

test('DPR06 equal public flow version still applies a newly enabled private projection',async()=>{
  const page=setup();page.takePage({ok:true,data:[base],total:1,hasMore:false,nextBefore:0,privateCombined:false,quoteConfigRevision:'initial'},'replace');
  globalThis.fetch=async(u)=>String(u).includes('/resolve')?response({ok:true,data:[{...base,ob:1.8,obs:'QT'}],privateCombined:true,quoteConfigRevision:'enabled'}):response({ok:true,data:{items:[]}});
  await page.headSync();
  assert.equal(Number(page.bonds.value[0].ob),1.8);
  page.onBatch(new Map([['bond-all',[{u:base.bondUniCode,f:11,t:1000,bb:2.5}]]]));
  assert.equal(Number(page.bonds.value[0].ob),1.8);
});
