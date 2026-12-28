<script setup lang="ts">
import {computed,ref,onMounted,onUnmounted,watch} from 'vue'
import {request,type Lab} from './session'
import {can,principal} from './identity'
import {go,type Desk} from './workbench'
import {code,scenarios,price,type Order} from './orders'
import {conditions,formatTime} from './chain'
import ChainDesk from './ChainDesk.vue'
import AdvicePanel from './AdvicePanel.vue'
import ChainFiles from './ChainFiles.vue'
import {operation,phase,decisions,problems,download,type Step,type RecordState} from './dossier'

const props=defineProps<{source:'SIM'|'DESK',order:Order,desk:Desk,lab:Lab}>()
const emit=defineEmits<{changed:[]}>()
const scope={source:props.source,oid:String(props.order.id)}
const record=ref<RecordState>(),cid=ref(''),busy=ref(false),error=ref(''),ok=ref(''),synced=ref(false)
const pending=ref<{action:string,command_id:string,[k:string]:unknown}>()
const note=ref(''),decision=ref(''),confirmed=ref(false),image=ref(''),picker=ref<HTMLInputElement>()
const chosen=computed(()=>record.value?.cases.find(c=>c.cid===cid.value))
const active=computed(()=>props.order.cases.find(c=>String(c.id)===cid.value))
const office=can('manage')||can('risk')||can('service')
const manager=can('manage')&&can('approve')
const sim=props.source==='SIM'
const capture=props.desk==='shipping'||props.desk==='returns'
const lane=props.desk==='returns'?'returns':'shipping'
const ticket=computed(()=>lane==='returns'?cid.value:'')
const entries=computed(()=>record.value?.events.filter(e=>!e.cid||e.cid===cid.value)||[])
function leg(ref:string){
 return [...entries.value].reverse().find(e=>e.cid===ref&&['prepare','release','seal'].includes(e.action))
}
const job=computed(()=>leg(ticket.value))
const signed=computed(()=>entries.value.filter(e=>e.action==='seal'))
const supplements=computed(()=>entries.value.filter(e=>e.action==='submit'&&e.files?.length))
const stage=computed(()=>chosen.value?.stage||'')
const archive=computed(()=>[...entries.value].reverse().find(e=>['approve','export'].includes(e.action)))
const valid=computed(()=>note.value.trim().length>=4&&!busy.value&&!pending.value)
const locked=computed(()=>busy.value||!!pending.value)
const needsAck=computed(()=>!!chosen.value?.warnings?.length&&decision.value!=='MORE')
const name=(c:string)=>sim?code(Number(c),'MA-'):c
const fileParams=(e:Step)=>({...scope,version:String(e.version)})
const empty=()=>{note.value='';decision.value='';confirmed.value=false;image.value='';synced.value=false;if(picker.value)picker.value.value=''}
watch(cid,()=>{empty();ok.value='';error.value=''})
let alive=true
function fail(e:unknown){
 const reason=e instanceof Error?e.message:''
 error.value=problems[reason.split(' ')[0]]||'操作未完成，请核对网络连接和登录状态。'
 return reason.includes('HTTP 4')
}
async function read(){
 const data=await request('/dossier/state?'+new URLSearchParams(scope)) as RecordState
 if(!alive)return
 if(!data.cases.some(c=>c.cid===cid.value))cid.value=data.cases[0]?.cid||''
 record.value=data
}
async function reload(){
 if(busy.value)return
 busy.value=true;error.value='';ok.value=''
 try{await read();emit('changed')}catch(e){fail(e)}finally{busy.value=false}
}
function send(action:string,extra:Record<string,unknown>={}){
 const data=record.value
 if(!data||locked.value)return
 const laneOp=['prepare','release','seal'].includes(action)
 pending.value={...scope,cid:laneOp?ticket.value:cid.value,revision:data.revision,version:data.version,
  action,command_id:crypto.randomUUID(),...extra}
 void commit()
}
async function commit(){
 const cmd=pending.value
 if(!cmd||busy.value)return
 busy.value=true;error.value='';ok.value=''
 try{
  const result=await request('/dossier/actions',{},cmd,cmd.command_id)
  if(!alive)return
  pending.value=undefined
  ok.value=(result.replayed?'已核对原提交。':'')+operation[cmd.action]+'成功'
  empty()
  await read()
  if(['seal','judge'].includes(cmd.action))emit('changed')
 }catch(e){if(fail(e))pending.value=undefined}
 finally{busy.value=false}
}
async function save(item:Step){
 busy.value=true;error.value=''
 try{await download(scope,item);ok.value='申诉包校验通过，已开始下载。'}
 catch(e){fail(e)}finally{busy.value=false}
}
function choose(){
 const file=picker.value?.files?.[0]
 image.value='';error.value=''
 if(!file)return
 if(!['image/png','image/jpeg'].includes(file.type)||file.size>2097152){
  error.value=problems.DOSSIER_PHOTO
  if(picker.value)picker.value.value=''
  return
 }
 const reader=new FileReader(),target=cid.value
 busy.value=true
 reader.onload=()=>{if(target===cid.value)image.value=String(reader.result).split(',')[1]}
 reader.onerror=()=>{error.value=problems.DOSSIER_PHOTO}
 reader.onloadend=()=>{busy.value=false}
 reader.readAsDataURL(file)
}
onMounted(()=>void reload())
onUnmounted(()=>{alive=false})
</script>

<template>
<section class="dossier" data-testid="dossier" :aria-busy="busy">
 <header class="case-heading">
  <div><small>{{sim?'模拟经营':'工位订单'}} · 证据核对</small><h2>{{sim?code(order.id):scope.oid}}</h2></div>
  <button :disabled="locked" @click="reload" data-testid="proof-refresh">刷新证据</button>
 </header>
 <p v-if="error" role="alert" class="bad">{{error}}</p>
 <p v-if="ok" role="status" class="good" data-testid="proof-ok">{{ok}}</p>
 <p v-if="pending&&!busy" class="bad">提交结果待确认，请勿重新登记。<button @click="commit">原编号重试</button></p>
 <p v-if="busy" role="status">正在核对单据与文件…</p>
 <template v-if="record">
  <div class="case-pick" v-if="record.cases.length">
   <label>售后单<select :disabled="locked" data-testid="proof-case" v-model="cid">
    <option v-for="item in record.cases" :key="item.cid" :value="item.cid">{{name(item.cid)}} · {{item.physical?'实物退回':'仅退款'}}</option>
   </select></label>
   <div v-if="active">{{scenarios[active.scenario]||active.kind}}　{{price(active.cents)}} <b v-if="stage" data-testid="proof-stage">{{phase[stage]}}</b></div>
  </div>
  <p v-else>尚未登记售后。发货原片将供本单后续售后共同核对。</p>
  <section v-if="chosen?.existing" class="case-trail">
   <h3>工位案件 · 第 {{chosen.round_no}} 轮</h3>
   <p>原工位结论　{{chosen.decision||'暂无'}}。下方模拟复核不会改写工位判定。</p>
   <p v-for="(entry,i) in chosen.existing" :key="i">{{entry.station}}　{{entry.net?entry.net+' g':'未称重'}}　{{entry.held?'已冻结或待改绑':entry.integrity==='VERIFIED'&&entry.completeness==='COMPLETE'?'原件已核验':'材料待核实'}}</p>
  </section>
  <div class="evidence-line" aria-label="原片与称重">
   <div v-for="refId in (chosen?.physical?['',cid]:[''])" :key="refId" :class="{arrived:leg(refId)?.action==='seal'}">
    <span>{{refId?'退回':'发货'}}原片</span>
    <strong>{{leg(refId)?.action==='seal'?leg(refId)?.net_g+' g':leg(refId)?.action==='prepare'?'待归档':'待采集'}}</strong>
    <small>{{leg(refId)?.action==='seal'?'签收净重':refId?'退货工位 RC-02':'发货工位 ST-03'}}</small>
   </div>
   <div v-if="chosen&&!chosen.physical"><span>退回原片</span><strong>无需收件</strong><small>仅退款申请</small></div>
  </div>
  <p v-if="chosen?.missing?.length" class="gaps">待补齐　{{chosen.missing.join('、')}}</p>
  <p class="gaps" v-for="msg in chosen?.warnings" :key="msg">{{msg}}</p>
  <p class="origin">当前使用模拟设备。采集读数与订单账面值分别保留，补录画面仅证明本次演练过程。</p>
  <section class="capture-task" v-if="capture&&(lane==='shipping'||chosen?.physical)">
   <template v-if="!job||job.action==='release'">
    <p>系统将为{{ticket?name(ticket):'本单发货'}}分配独立采集编号。</p>
    <button class="primary" data-testid="proof-prepare" :disabled="locked" @click="send('prepare')">分配{{ticket?'退货':'发货'}}采集编号</button>
   </template>
   <template v-else-if="job.action==='prepare'&&job.parcel">
    <p>本次编号　<b data-testid="proof-parcel">{{job.parcel}}</b></p>
    <ChainDesk :key="job.parcel" :lab="lab" :desk="lane" :ticket="job.parcel" @synced="synced=$event"/>
    <button class="primary" :disabled="locked||!synced" @click="send('seal')" data-testid="proof-seal">{{sim&&order.state==='WAIT'?'归档原片并模拟发货':sim&&ticket&&active?.state==='OPEN'?'归档原片并登记收件':'核验回执并关联订单'}}</button>
    <details v-if="!synced"><summary>编号未用或采集已隔离</summary>
     <label>结束原因<input v-model="note" maxlength="240" :disabled="locked"></label>
     <button :disabled="!valid" @click="send('release',{note})">结束本次编号</button>
    </details>
   </template>
  </section>
  <details v-for="row in signed" :key="row.version" class="sealed" :data-testid="'proof-leg-'+row.station">
   <summary>{{row.station==='ST-03'?'发货录像与称重':'退货拆包与验货'}} · 已归档</summary>
   <p v-if="row.parcel">采集编号　{{row.parcel}}</p>
   <p>签收回执　{{row.receipt}}<br>入库时间　{{formatTime(row.received_at!)}}</p>
   <p v-if="row.weights">毛重 {{row.gross_g}} g，商品实称 {{row.weights.goods_g}} g，包装 {{row.weights.packaging_g}} g，冰袋 {{row.weights.ice_g}} g，其他 {{row.weights.other_g}} g</p>
   <p v-if="row.condition">验货　{{conditions[row.condition as keyof typeof conditions]}}　{{row.note}}</p>
   <ChainFiles v-if="row.files" :dossier="fileParams(row)" :auth="{}" :station="row.station!" :row="{files:row.files,parcel:row.parcel!,attempt:row.attempt!}"/>
   <p v-else>当前账号可以核对回执和称重。查看原片需具备原件读取权限。</p>
  </details>
  <template v-if="office&&chosen">
   <details v-for="row in supplements" :key="row.version">
    <summary>售后附图 · {{formatTime(row.at)}}</summary>
    <p>{{row.note}}</p>
    <ChainFiles :auth="{}" :station="'service'" :dossier="fileParams(row)" :row="{files:row.files!,parcel:'claim',attempt:String(row.version)}"/>
   </details>
   <AdvicePanel v-if="can('risk')||can('manage')" :key="cid+'-'+record.version+'-'+record.revision" :scope="{...scope,cid}"/>
   <section class="judgement">
    <h3>售后处理</h3>
    <p v-if="stage==='MORE'">风控要求补证。请按下方记录补充材料后再复核。</p>
    <p v-if="stage==='APPROVED'">申诉材料已获批准。追加证据会使原批准失效，已下载的文件不能远程收回。</p>
    <label>处理说明
     <input v-model="note" :disabled="locked" data-testid="proof-note" maxlength="240" placeholder="写明查验依据，至少 4 个字，勿填个人信息">
    </label>
    <div v-if="can('service')||can('manage')">
     <label>补拍照片（选填，模拟样本）<input ref="picker" data-testid="proof-image" :disabled="locked" type="file" accept="image/png,image/jpeg" @change="choose"></label>
     <button data-testid="proof-submit" :disabled="!valid" @click="send('submit',{note,image})">提交售后证据</button>
    </div>
    <div v-if="(can('risk')||manager)&&!['REQUESTED','APPROVED'].includes(stage)">
     <label>风控意见<select data-testid="proof-decision" :disabled="locked" v-model="decision">
      <option value="">请根据证据选择</option>
      <option v-for="(text,key) in decisions" :key="key" :value="key">{{text}}</option>
     </select></label>
     <label v-if="needsAck"><input data-testid="proof-confirm" v-model="confirmed" :disabled="locked" type="checkbox">已核对上方差异，并在处理说明中记录依据</label>
     <button class="primary" data-testid="proof-judge" :disabled="!valid||!decision||(decision!=='MORE'&&(!!chosen.missing?.length||stage==='MORE'||(needsAck&&!confirmed)))" @click="send('judge',{note,decision,confirmed})">保存风控意见</button>
    </div>
    <button v-if="stage==='JUDGED'&&(can('service')||manager||can('appeal'))" data-testid="proof-request" :disabled="!valid" class="primary" @click="send('request',{note})">申请生成申诉包</button>
    <div v-if="stage==='REQUESTED'&&manager">
     <p>申请人　{{chosen.requested_by}}。请由其他主管审批。</p>
     <button class="primary" :disabled="!valid||principal?.username===chosen.requested_by" data-testid="proof-approve" @click="send('approve',{note})">批准制包</button>
     <button :disabled="!valid||principal?.username===chosen.requested_by" @click="send('reject',{note})">退回重核</button>
    </div>
    <div v-if="stage==='APPROVED'&&manager">
     <template v-if="archive?.action==='export'">
      <button class="primary" data-testid="proof-download" :disabled="locked" @click="save(archive)">校验并下载申诉包</button>
      <details><summary>申诉包校验信息</summary>SHA-256　{{archive.sha256}}<br>公钥指纹　{{archive.pin}}</details>
     </template>
     <button v-else class="primary" data-testid="proof-export" :disabled="locked" @click="send('export')">生成内部申诉包</button>
     <button data-testid="proof-withdraw" :disabled="!valid" @click="send('withdraw',{note})">撤回下载授权</button>
    </div>
    <p class="origin">制包只用于内部核对，未向平台发送材料或执行退款。</p>
    <button v-if="!sim&&(can('appeal')||can('approve'))" @click="go('service','appeal',cid)">打开原工位申诉交付</button>
    <button v-if="!sim&&can('risk')" @click="go('risk','triage',cid)">打开工位案件</button>
   </section>
  </template>
  <div class="case-trail" v-if="entries.length">
   <h3>处理记录</h3>
   <ol><li v-for="row in [...entries].reverse()" :key="row.version">
    <b>{{operation[row.action]}} {{row.decision&&decisions[row.decision]}}</b>
    <small>{{formatTime(row.at)}}　{{row.actor}}</small>
    <div v-if="row.note">{{row.note}}</div>
   </li></ol>
  </div>
 </template>
</section>
</template>
<style src="./dossier.css"></style>
