<script setup lang="ts">
import {computed,onBeforeUnmount,ref,watch} from 'vue'
import {App} from 'ant-design-vue'
import {api,type UnknownCommand} from '../api'
import {imBoundAccount} from '../lib/imLink'
import {authUserId} from '../lib/http'
const props=defineProps<{open:boolean}>()
const emit=defineEmits<{close:[];resolved:[]}>()
const {message}=App.useApp()
const items=ref<UnknownCommand[]>([])
const selected=ref<UnknownCommand|null>(null)
const result=ref('')
const evidence=ref('')
const nativeId=ref('')
const confirmed=ref(false)
const busy=ref(false)
const loading=ref(false)
const loadError=ref('')
const saveError=ref('')
let generation=0
let loadController:AbortController|undefined
const accountScope=()=>{
  const binding=imBoundAccount.value
  return JSON.stringify([authUserId(),binding?.account_uid,binding?.workbench_id,binding?.context_id,binding?.version])
}
const canSave=computed(()=>!!selected.value?.expected_result_hash && ['sent','failed','cancelled'].includes(result.value)
  && evidence.value.trim().length>=8 && evidence.value.length<=1000 && confirmed.value && !busy.value && !loading.value
  && (result.value!=='sent' || (!!nativeId.value.trim() && nativeId.value.length<=160 && !nativeId.value.includes('\0'))))
function clearDecision(){selected.value=null;result.value='';evidence.value='';nativeId.value='';confirmed.value=false;saveError.value=''}
function choose(item:UnknownCommand){if(busy.value)return;clearDecision();selected.value=item}
function diagnostic(code:string|null){
  if(code==='RETIRED_COMMAND_FROZEN_WIRE_UNAVAILABLE')return '原命令缺少可用的冻结通道，无法自动核对；请核查原账号的原生记录。'
  return code || '暂无自动核对诊断；仍须查验原始记录。'
}
async function reload(){
  if(busy.value)return
  const current=++generation,scope=accountScope()
  loadController?.abort();const controller=new AbortController();loadController=controller
  clearDecision();items.value=[];loading.value=true;loadError.value=''
  try{const response=await api.unknownCommands(controller.signal);if(current!==generation||scope!==accountScope()||controller.signal.aborted)return;if(!response.ok)throw Error(response.hint||'读取失败');items.value=response.data}
  catch(error){if(current===generation&&!controller.signal.aborted)loadError.value=error instanceof Error?error.message:'读取失败'}
  finally{if(current===generation)loading.value=false}
}
async function save(){
  if(!selected.value||!canSave.value)return
  const current=generation,scope=accountScope(),item=selected.value
  busy.value=true;saveError.value=''
  try{
    const response=await api.reconcileCommand(item.cmd_id,{status:result.value,evidence:evidence.value.trim(),
      ...(result.value==='sent'?{native_id:nativeId.value.trim()}:{}),expected_result_hash:item.expected_result_hash,confirmed:true})
    if(current!==generation||scope!==accountScope())return
    if(!response.ok)throw Error(response.hint||'核对结果未保存')
    if(response.data.needs_review)throw Error('指令仍需核对，请刷新原始证据后重新确认')
    message.success('已记录人工核对结果；未重发消息，未恢复自动谈价')
    busy.value=false
    await reload();if(props.open&&scope===accountScope())emit('resolved')
  }catch(error){if(current===generation&&scope===accountScope()){saveError.value=error instanceof Error?error.message:'保存结果未确认，请刷新证据后重新核对';confirmed.value=false;message.error(saveError.value)}}
  finally{if(current===generation)busy.value=false}
}
watch([result,evidence,nativeId],()=>{confirmed.value=false},{flush:'sync'})
watch(()=>[props.open,accountScope()],()=>{
  generation++;loadController?.abort();items.value=[];clearDecision();busy.value=false;loading.value=false;loadError.value=''
  if(props.open)void reload()
},{immediate:true,flush:'sync'})
onBeforeUnmount(()=>{generation++;loadController?.abort()})
</script>
<template>
  <a-modal :open="open" title="核对发送结果未知的指令" :footer="null" width="780px" @cancel="emit('close')">
    <p>先核对采集端原生消息或执行账本。此操作只登记核对结果，不重发，不成交，也不会自动交回机器人。</p>
    <p>这里列出本人拥有的当前与历史未决指令。历史指令按原账号、原工作台核对，不代表当前账号正在发送。</p>
    <button class="btn-ghost" type="button" :disabled="busy||loading" @click="reload">刷新核对证据</button>
    <p v-if="loading">正在读取待核对指令…</p>
    <p v-else-if="loadError" role="alert">读取失败：{{loadError}}</p>
    <p v-else-if="!items.length">当前没有待核对指令。</p>
    <div class="pending-list"><button v-for="item in items" :key="item.cmd_id" type="button" :disabled="busy" :class="{chosen:selected?.cmd_id===item.cmd_id}" @click="choose(item)">
      <b>{{item.peer_id}}</b> · {{item.conflict?'回执冲突':'结果待核对'}} · {{item.status||'状态未提供'}}
      <small>{{item.retired===true?'历史工作区（已退休）':item.retired===false?'当前工作区':'工作区状态未提供'}} · 原账号 {{item.account_uid||'未提供'}} · 原工作台 {{item.workbench_id||'未提供'}}</small>
      <span class="frozen-text">{{item.text||'冻结原文未提供'}}</span><small>{{item.cmd_id}}</small>
    </button></div>
    <form v-if="selected" @submit.prevent="save">
      <section class="review-evidence" aria-label="冻结指令与核对证据">
        <b>{{selected.retired?'历史工作区未决指令':'待核对指令'}} · {{selected.cmd_id}}</b>
        <p>原账号：{{selected.account_uid||'未提供'}} · 原工作台：{{selected.workbench_id||'未提供'}} · 原对手：{{selected.peer_id}}</p>
        <p v-if="selected.retired">已退休指令仅核对原执行结果，不转到当前账号发送。裁决后仍保持人工暂停。</p>
        <p>冻结原文</p><pre>{{selected.text||'冻结原文未提供'}}</pre>
        <p>自动核对诊断：{{diagnostic(selected.reconcile_status)}} <code v-if="selected.reconcile_status">{{selected.reconcile_status}}</code></p>
        <details><summary>查看证据标识</summary>
          <p>原通道上下文：{{selected.review_context?.original_context_id||'未提供'}}</p>
          <p>原账号轮次：{{selected.review_context?.account_epoch??'未提供'}}</p>
          <p>原文摘要：<code>{{selected.review_context?.content_hash||'未提供'}}</code></p>
          <p>本次核对版本：<code>{{selected.expected_result_hash}}</code></p>
        </details>
      </section>
      <fieldset :disabled="busy">
      <label>实际核对结果<select v-model="result" required><option value="" disabled>请选择</option><option value="sent">已查到原生发送记录</option><option value="failed">已确认发送失败</option><option value="cancelled">已确认取消且未执行</option></select></label>
      <label v-if="result==='sent'">原生消息 ID<input v-model="nativeId" name="native_id" type="text" required maxlength="160" autocomplete="off" placeholder="填写原账号原生发送记录中的消息 ID"></label>
      <label>核对凭证引用<textarea v-model="evidence" required minlength="8" maxlength="1000" placeholder="填写执行账本记录或核对凭证位置；不能代替原生消息 ID" /></label>
      <label class="checked"><input v-model="confirmed" type="checkbox">我已核对原始记录，确认以上结果</label>
      </fieldset>
      <p v-if="saveError" role="alert">{{saveError}}。可刷新核对证据后再次确认。</p>
      <button class="btn-primary" type="submit" :disabled="!canSave">保存人工核对结果</button>
    </form>
  </a-modal>
</template>
<style scoped>
.pending-list{max-height:240px;overflow:auto}.pending-list button{display:block;width:100%;text-align:left;padding:10px;margin-bottom:8px;border:1px solid #ddd;background:#faf8f5;border-radius:6px;cursor:pointer}.pending-list .chosen{border-color:#b01c24}small{display:block;color:#777}form{border-top:1px solid #eee;padding-top:14px}label{display:block;margin-bottom:12px}select,textarea,input[type=text]{display:block;width:100%;margin-top:6px;padding:8px;border:1px solid #ddd;border-radius:5px}textarea{min-height:72px}.checked{display:flex;gap:8px}fieldset{padding:0;border:0;min-width:0}.frozen-text,pre{display:block;white-space:pre-wrap;overflow-wrap:anywhere}pre{max-height:180px;overflow:auto;background:#faf8f5;padding:10px}.review-evidence{margin-bottom:14px}code{overflow-wrap:anywhere}
</style>
