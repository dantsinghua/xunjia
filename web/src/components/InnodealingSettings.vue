<script setup lang="ts">
import { onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { api } from '../api'
interface SourceState {
  account?: string; revision?: string; password_set?: boolean; sid_set?: boolean; cookie_set?: boolean; device_id_set?: boolean
  configured?: boolean; reader_configured?: boolean
  collector_state?: string; collector_active?: boolean; note?: string; code?: string
  stats?: { quotes_received?:number; quotes_written?:number; trades_written?:number; decode_errors?:number; last_quote_at?:number|null }
  database?: {ok:boolean;note:string}|null
  reader?: {ok:boolean;note:string;last_poll_at:number|null}
}
interface Probe {ok:boolean;wss_open:boolean;note:string;database?:{ok:boolean;note:string};saved?:boolean}
const state=ref<SourceState|null>(null)
const form=reactive({account:'',password:''})
const busy=ref(false),loading=ref(false),error=ref(''),notice=ref('')
const tested=ref<Probe|null>(null)
let timer:number|undefined,disposed=false,version=0,readId=0,actionId=0
let pendingKind='',actionController:AbortController|undefined
const requests=new Set<AbortController>()
const labels:Record<string,string>={waiting_upgrade:'等待升级完成',stopped:'已停止',starting:'正在启动',connecting:'正在连接',subscribing:'订阅待确认',subscribed:'订阅已确认，等待行情',streaming:'已收到行情',retrying:'断线重试中',auth_failed:'认证失效',error:'采集失败'}
function clearSecrets(){form.password=''}
function when(value?:number|null){return value?new Date(value*1000).toLocaleString():'尚未收到'}
async function bounded<T>(call:(signal:AbortSignal)=>Promise<T>,controller=new AbortController()):Promise<T>{
  requests.add(controller)
  let deadline:ReturnType<typeof setTimeout>|undefined
  let aborted:()=>void=()=>{}
  try{
    return await Promise.race([call(controller.signal),new Promise<never>((_,reject)=>{
      aborted=()=>reject(Error('行情请求已取消，请刷新状态后重试'))
      controller.signal.addEventListener('abort',aborted,{once:true})
      deadline=setTimeout(()=>{reject(Error('行情请求超时，请刷新状态后重试'));controller.abort()},55000)
    })])
  }finally{if(deadline!==undefined)clearTimeout(deadline);controller.signal.removeEventListener('abort',aborted);requests.delete(controller)}
}
function cancelTest(){
  if(pendingKind==='test'){++actionId;actionController?.abort();pendingKind='';busy.value=false}
}
watch(()=>[form.account,form.password],()=>{tested.value=null;cancelTest()},{flush:'sync'})
async function refresh(quiet=false){
  if(loading.value || disposed)return
  loading.value=true
  const current=++readId,epoch=version
  try{
    const response=await bounded(signal=>api.quoteSource(signal)) as unknown as {ok:boolean;data:SourceState;hint?:string}
    if(disposed || current!==readId || epoch!==version)return
    if(!response.ok || !response.data || Array.isArray(response.data))throw Error(response.hint||'行情配置读取失败')
    const changed=state.value && (state.value.revision!==response.data.revision || state.value.account!==response.data.account)
    if(!state.value || changed){
      if(changed){++version;cancelTest();tested.value=null;notice.value='共享行情配置已更新，请核对账号后重试。'}
      clearSecrets();form.account=response.data.account||''
    }
    state.value=response.data
    if(!quiet)error.value=''
  }catch(e){if(!disposed && current===readId && epoch===version)error.value=e instanceof Error?e.message:'行情配置读取失败'}
  finally{if(current===readId)loading.value=false}
}
async function act(kind:'save'|'test'|'start'|'stop'){
  if(busy.value || !state.value || disposed)return
  const current=++actionId
  ++version
  const controller=new AbortController();actionController=controller;pendingKind=kind
  busy.value=true;error.value='';notice.value='';tested.value=null
  const body={...form,expected_revision:state.value.revision||''}
  try{
    if(kind==='test'){
      const response=await bounded(signal=>api.testQuoteSource(body,signal),controller) as {ok:boolean;data?:Probe;hint?:string}
      if(disposed || current!==actionId)return
      if(!response.ok || !response.data)throw Error(response.hint||'连接测试没有返回结果')
      tested.value=response.data
      notice.value='测试不会保存新凭据，也不会启动常驻采集。'
    }else{
      const response=await bounded(signal=>kind==='save'?api.saveQuoteSource(body,signal):kind==='start'?api.startQuoteSource(body.expected_revision,signal):api.stopQuoteSource(signal),controller) as {ok:boolean;data?:SourceState;hint?:string}
      if(disposed || current!==actionId)return
      if(!response.ok || !response.data)throw Error(response.hint||'行情操作未完成')
      ++version;state.value=response.data
      if(kind==='save'){clearSecrets();form.account=response.data.account||'';notice.value='行情配置已保存。请测试连接后启动采集；保存本身不会启动。'}
      else notice.value=kind==='start'?'启动请求已接受，请查看订阅状态及真实入库计数。':'采集已停止，历史报价和账号数据保持不变。'
    }
  }catch(e){if(!disposed && current===actionId)error.value=e instanceof Error?e.message:'行情操作失败'}
  finally{if(current===actionId){busy.value=false;pendingKind='';actionController=undefined}}
}
onMounted(()=>{void refresh();timer=window.setInterval(()=>void refresh(true),3000)})
onBeforeUnmount(()=>{disposed=true;++actionId;++readId;if(timer)clearInterval(timer);for(const request of requests)request.abort();clearSecrets()})
</script>
<template>
  <section class="quote-source" aria-labelledby="inno-title" data-testid="inno-config">
    <h3 id="inno-title">Innodealing 实时报价数据源</h3>
    <p>填写 Innodealing 用户名和密码即可。服务端自行登录并维护会话，无需再粘贴 Cookie、SID 或设备标识。此处管理公共行情，与企点／QQ／微信收发通道、工作台登录密钥无关。配置和启停状态由登录用户共用，开启后关页或退出登录不停止后台采集。</p>
    <p v-if="error" role="alert" class="error">{{ error }}</p>
    <p v-if="notice" role="status">{{ notice }}</p>
    <template v-if="state">
      <div class="summary" data-testid="inno-state">
        <span>凭据：{{ state.configured ? '已保存' : '未完整配置' }}</span>
        <span>采集：{{ labels[state.collector_state||''] || '尚未启动' }}</span>
        <span>行情读取：{{ !state.reader_configured ? '未配置' : state.reader?.ok ? '正常' : '待就绪' }}</span>
      </div>
      <p>{{ state.note }}</p>
      <p v-if="!state.reader_configured" class="warning">行情读取尚未接入。服务端须配置 XUNJIA_QUOTE_SOURCE=qb、QB_MYSQL_* 和 XUNJIA_QUOTE_CACHE；连接测试通过不等于行情已进入工作台。</p>
      <form @submit.prevent="act('save')" autocomplete="off">
        <fieldset :disabled="busy || !!state.collector_active">
          <label>Innodealing 用户名<input v-model="form.account" name="inno-account" maxlength="256" autocomplete="off" /></label>
          <label>密码<input v-model="form.password" name="inno-password" type="password" autocomplete="new-password" :placeholder="state.password_set ? '已保存，留空不修改' : '填写 Innodealing 登录密码'" /></label>
        </fieldset>
        <p class="hint">用户名和密码只写入服务端受保护配置，不回显、不存入浏览器。保存时会登录并换取会话；会话失效后后台会自动重新登录。运行中修改凭据须先停止采集；测试新密码不会覆盖已保存配置。</p>
        <div class="controls settings-actions">
          <button class="btn-primary" type="submit" :disabled="busy || !!state.collector_active" data-testid="inno-save">保存配置</button>
          <button class="btn-ghost" type="button" :disabled="busy" @click="act('test')" data-testid="inno-test">测试连接</button>
          <button class="btn-primary" type="button" :disabled="busy || !!state.collector_active || !state.configured || !state.reader_configured" @click="act('start')" data-testid="inno-start">启动采集</button>
          <button class="btn-ghost" type="button" :disabled="busy || !state.collector_active" @click="act('stop')" data-testid="inno-stop">停止采集</button>
          <button class="btn-ghost" type="button" :disabled="loading" @click="refresh()">刷新行情状态</button>
        </div>
      </form>
      <div v-if="tested" class="probe" :class="{error:!tested.ok}" data-testid="inno-test-result" role="status">
        <b>{{ tested.ok ? '连接测试通过' : '连接测试未通过' }}</b>：{{ tested.note }}
        <p v-if="tested.database">数据库：{{ tested.database.note }}</p>
      </div>
      <div class="counts" v-if="state.stats">
        <span>本连接收到报价：{{ state.stats.quotes_received ?? 0 }}</span>
        <span>实际入库报价：{{ state.stats.quotes_written ?? 0 }}</span>
        <span>实际入库成交：{{ state.stats.trades_written ?? 0 }}</span>
        <span>最近报价：{{ when(state.stats.last_quote_at) }}</span>
      </div>
      <p v-if="state.database && !state.database.ok" class="error">{{ state.database.note }}</p>
      <p v-if="state.reader_configured && state.reader">{{ state.reader.note }}</p>
    </template>
    <div v-else class="settings-actions"><button class="btn-ghost" type="button" :disabled="loading" @click="refresh()">重新读取行情配置</button></div>
  </section>
</template>
<style scoped>
.quote-source{border-top:1px solid #e8e2dc;margin-top:24px;padding-top:16px}
h3{margin:8px 0 14px}p{line-height:1.7;color:#70665e}.summary,.counts{display:flex;flex-wrap:wrap;gap:14px;padding:12px;background:#faf8f5;border-radius:8px}
fieldset{display:grid;grid-template-columns:1fr 1fr;gap:16px;padding:0;border:0;margin:18px 0}
label{display:flex;flex-direction:column;gap:8px;font-weight:600}.wide{grid-column:1/-1}
input{box-sizing:border-box;width:100%;min-height:42px;border:1px solid #d9d0c8;border-radius:7px;padding:10px 12px;background:white;font:inherit;font-weight:400}input:focus{outline:2px solid #b01c24;outline-offset:1px}
.controls{display:flex;flex-wrap:wrap;gap:10px;margin:16px 0}button{min-height:36px;padding:7px 14px;border-radius:8px;font:inherit;line-height:1.5;cursor:pointer}button:disabled{opacity:.5;cursor:not-allowed}
.error{color:#a02e2e}.warning{color:#885600}.hint{font-size:13px}.probe{padding:12px;border:1px solid #ded7cf;border-radius:8px;margin:12px 0}.counts{font-size:13px}
@media(max-width:720px){fieldset{grid-template-columns:1fr}}
fieldset>label{min-width:0}p,.summary span,.counts span{overflow-wrap:anywhere}
</style>
