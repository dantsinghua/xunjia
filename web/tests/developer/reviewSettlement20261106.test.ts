import { test } from 'node:test'
import assert from 'node:assert/strict'
import { api } from '../../src/api'
import { buildBonds } from './fixtures'

test('日内曲线仅绘制当前清算口径，异口径极值不参与坐标轴', async () => {
  const bond={...buildBonds()[0],clearing:'+1'}
  globalThis.fetch=async()=>new Response(JSON.stringify({ok:true,data:{bond,quotes:[],intra:{
    bid:[{t:1000,y:2,clearing:'+1'},{t:1001,y:99,clearing:'+0'}],
    ofr:[{t:1000,y:3,clearing:'+1'}], val:[],
  }}}),{headers:{'Content-Type':'application/json'}})
  const result=await api.bond(bond.code)
  assert.equal(result.data.intra.max,'3.0000')
  assert.equal(result.data.intra.min,'2.0000')
  assert.equal(result.data.intra.bid.trim().split(/\s+/).length,1)
  assert.equal((result.data.intra as any).clearing,'+1')
})

test('清算筛选中的行不被默认清算WS正文覆盖，刷新仍携带清算条件', async () => {
  const { effectScope }=await import('vue')
  const {default:Quote}=await import('../../src/pages/Quote.vue')
  const scope=effectScope()
  const vm:any=scope.run(()=>(Quote as any).setup({}, {expose(){},emit(){}}))
  const row={...buildBonds()[0],bondUniCode:'1',flowId:10,clearing:'+1',ob:'—',oo:'2.2000'}
  vm.activeChip['清算']=2
  vm.takePage({source:'public',ok:true,data:[row],total:1,hasMore:false},'replace')
  const timer=globalThis.setTimeout
  try {
    globalThis.setTimeout=((_callback:any)=>1) as any
    vm.onBatch(new Map([['bond-clearing_T1',[{u:'1',f:11,t:10,bb:1.1,bo:null,cl:'+0'}]]]))
  } finally { globalThis.setTimeout=timer }
  assert.equal(vm.bonds.value[0].clearing,'+1')
  assert.equal(vm.bonds.value[0].oo,'2.2000')
  let requested:any
  globalThis.fetch=async(url,init)=>{
    if(String(url).startsWith('/api/bonds?'))requested=JSON.parse(new URL(String(url),'http://local').searchParams.get('filter')!)
    return new Response(JSON.stringify({source:'public',ok:true,data:[{...row,flowId:11,oo:2.3}]}),{headers:{'Content-Type':'application/json'}})
  }
  try {
    await vm.headSync()
    assert.equal(requested.chips['清算'],2)
    assert.equal(vm.bonds.value[0].clearing,'+1')
    assert.equal(vm.bonds.value[0].oo,'2.3000')
  } finally {scope.stop()}
})

test('single-bond detail rejects absent and different identities', async () => {
  const { normalizeBondDetail } = await import('../../src/api/bondDetail')
  const code = 'SYN001.IB'
  assert.throws(() => normalizeBondDetail({ quotes: [] }, code), /缺少债券资料/)
  assert.throws(() => normalizeBondDetail({ bond: { code: 'SYN002.IB', name: 'QA' } }, code), /债券详情与所选券码不一致/)
})
