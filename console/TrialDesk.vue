<script setup lang="ts">
import {computed,nextTick,onMounted,onUnmounted,ref} from 'vue'
import {can,principal} from './identity'
import {save} from './appeal'
import {stamp} from './storage'
import {request,type Site} from './session'
import {actions,closed,explain,sites,stage,trialNotice,words,type Action,type Batch,type Plan,type TrialState} from './trial'
import TrialPlan from './TrialPlan.vue'
import type {Desk} from './workbench'

const props=defineProps<{desk:Desk}>()
defineEmits<{capture:[]}>()
const user=principal.value!.username
const manager=props.desk==='manage'
const site:Site=props.desk==='shipping'?'ST-03':'RC-02'
const state=ref<TrialState>()
const selected=ref(''),planning=ref(false),proposed=ref<Plan>()
const loading=ref(false),error=ref(''),notice=ref(''),message=ref<HTMLDivElement>()
const op=ref<Exclude<Action,'report'>>(),reason=ref(''),confirmed=ref(false),input=ref<HTMLInputElement>()
const locked=computed(()=>loading.value||!!op.value||!!error.value)
const list=computed(()=>(state.value?.batches||[]).filter(b=>manager||b.station===site&&(b.primary===user||b.backup===user)))
const batch=computed(()=>list.value.find(b=>b.id===selected.value))
const active=computed(()=>list.value.filter(b=>!closed(b)))
const history=computed(()=>list.value.filter(closed))
const lane=computed(()=>state.value?.lanes[site])
const handover=computed(()=>active.value.find(b=>b.status==='HANDOVER'&&!b.early&&!b.expired))
const details=computed(()=>op.value==='create'?proposed.value:batch.value)
const timeline=computed(()=>(state.value?.events||[]).filter(e=>e.id===selected.value).sort((a,b)=>Date.parse(b.at)-Date.parse(a.at)))
const valid=computed(()=>{
 const t=reason.value.trim()
 return [...t].length>=4&&[...t].length<=200&&!/[\p{C}\p{Zl}\p{Zp}]|[^\S ]/u.test(t)
})
const buttons:Action[]=['approve','checkin','takeover','resume','handover','withdraw','reject','cancel','pause','close','report']
const available=computed(()=>buttons.filter(k=>batch.value?.actions.includes(k)))
const primaryActions:Action[]=['approve','checkin','resume','takeover','handover']
function cannot(b:Batch,k:Action){
 if(locked.value)return true
 if(k==='handover')return b.busy||b.early||b.expired
 if(k==='close')return b.busy
 if(['approve','checkin','takeover','resume'].includes(k)){
   if(b.expired||(['checkin','takeover'].includes(k)&&b.early))return true
   if(b.capacity<b.required||b.busy&&!(k==='approve'&&b.early))return true
   if(b.blockers.some(code=>!(k==='takeover'&&['TRIAL_PEOPLE','TRIAL_CHANGED'].includes(code))))return true
 }
 return false
}
let live=true
function reset(){
 op.value=undefined;proposed.value=undefined;reason.value='';confirmed.value=false
}
function review(plan:Plan){
 proposed.value=plan
 edit('create')
}
function edit(action:Action){
 if(locked.value)return
 if(action==='report'){void run('report');return}
 op.value=action;reason.value='';confirmed.value=false;notice.value=''
 void nextTick(()=>input.value?.focus())
}
function start(){
 planning.value=true;reset();notice.value=''
}
function choose(b:Batch){
 planning.value=false;reset();notice.value='';selected.value=b.id
}
function download(packet:any,s:TrialState,b:Batch){
 const doc=packet?.report,entry=doc?.batch
 if(!entry||entry.id!==b.id||entry.status!==b.status||entry.station!==b.station||entry.actor!==b.actor||
   entry.reviewer!==b.reviewer||doc.simulated!==true||doc.production_open!==false||doc.field_signed!==false||
   doc.format!=='trial/1'||!s.fingerprint||packet.fingerprint!==s.fingerprint||!packet.signature||!packet.public_key||!packet.sha256)
   throw Error('TRIAL_REPORT')
 save(new Blob([JSON.stringify(packet,null,2)],{type:'application/json'}),'trial-'+b.id+'.json')
}
async function run(action:Action|'load'){
 if(loading.value||action!=='load'&&error.value)return
 if(action!=='load'&&action!=='report'&&(op.value!==action||!valid.value||!confirmed.value))return
 loading.value=true;error.value='';notice.value=''
 try{
  const current=state.value
  const payload=action==='load'?undefined:{action,revision:current!.revision,...(action==='create'?proposed.value:{id:selected.value}),...(action==='report'?{}:{reason:reason.value.trim()})}
  const response=await request(payload?'/trial/actions':'/trial/state',undefined,payload)
  if(!live)return
  if(action==='report'){
   download(response,current!,batch.value!)
   notice.value='签名报告已下载。请在独立留存的公钥指纹下核验。'
   return
  }
  const data:TrialState=response
  if(data.simulated!==true||data.production_open!==false||data.field_signed!==false||!data.lanes||!Array.isArray(data.batches))throw Error('TRIAL_STATE')
  state.value=data
  planning.value=false
  if(action==='create')selected.value=data.batches.find(b=>!current!.batches.some(old=>old.id===b.id)&&b.actor===user)?.id||''
  if(!batch.value)selected.value=(active.value.find(b=>!b.early&&!b.expired)||active.value[0]||history.value[0])?.id||''
  if(action!=='load')notice.value=action==='create'?'已提交试点申请，等待另一位主管复核。':actions[action]+'已完成，请核对当前班次。'
 }catch(e){
  if(live)error.value=explain(e)
 }finally{
  loading.value=false;reset()
  if(live&&(error.value||notice.value))void nextTick(()=>message.value?.focus())
 }
}
onMounted(()=>void run('load'))
onUnmounted(()=>{live=false})
</script>
<template>
<div class="trial" data-testid="trial" :aria-busy="loading">
 <div class="rowline toolbar">
  <div>
   <h2>{{manager?'试点与班次':'我的班次'}}</h2>
   <p v-if="state">WH1 仓 · SHOP-A　北京时间 {{stamp(state.now)}} 更新</p>
  </div>
  <div class="buttons">
   <button v-if="!planning||error" data-testid="trial-refresh" :disabled="loading||!!op" @click="run('load')">{{planning?'清空表单并刷新':'刷新'}}</button>
   <button v-if="manager&&can('manage')&&!planning" data-testid="trial-new" class="solid" :disabled="locked||!state" @click="start">新建批次</button>
  </div>
 </div>
 <div ref="message" tabindex="-1" class="feedback" :class="{caution:error}">
  <p v-if="error" role="alert" data-testid="trial-error">{{error}} 请刷新后再操作。</p>
  <p v-else-if="loading||notice" role="status" data-testid="trial-notice">{{loading?'正在核对本机排班与作业记录…':notice}}</p>
 </div>
 <template v-if="state">
  <TrialPlan v-if="planning" :state="state" :locked="locked" @cancel="planning=false" @review="review"/>
  <template v-else>
   <div class="sites" v-if="manager">
    <div v-for="(name,id) in sites" :key="id">
     <b>{{name}}</b><span :class="{ok:state.controlled.includes(id)}">{{state.controlled.includes(id)?'已纳入试点管控':'尚未纳入试点'}}</span>
    </div>
   </div>
   <div v-else class="worker rowline" data-testid="trial-lane">
    <div>
     <b>{{sites[site]}}</b>
     <p v-if="!lane?.controlled">该工位尚未纳入试点。开录前需领取工位许可。</p>
     <p v-else-if="lane.allowed" class="ok">当班可接单，还可开录 {{lane.remaining}} 单。请核对工位许可和面单。</p>
     <p v-else-if="lane.code==='TRIAL_SHIFT'&&handover" class="warn">{{handover.backup===user?'请核对实物并确认接班，再领取本班许可。':'正在交班，请等待备用人员确认接班。'}}</p>
     <p v-else class="warn">{{trialNotice(lane.code)}}</p>
    </div>
    <button :disabled="locked" data-testid="trial-capture" @click="$emit('capture')">返回工位</button>
   </div>
   <div v-if="list.length" class="schedule">
    <section class="index">
     <h3>{{manager?'排班记录':'我的排班'}} <span>{{list.length}}</span></h3>
     <div v-for="(group,i) in [active,history]" :key="i">
      <div v-if="group.length" class="caption">{{i?'历史批次':'当前与待办'}}</div>
      <button type="button" v-for="b in group" :key="b.id" :data-trial-batch="b.id" :disabled="locked" @click="choose(b)" :aria-pressed="selected===b.id">
       <span><b>{{b.station}}</b>{{stage(b)}}</span>
       <span>{{stamp(b.start).slice(5,16)}} 至 {{stamp(b.end).slice(5,16)}}</span>
       <span>主班 {{b.primary}} · {{b.unavailable?'原库待查':'已开录 '+b.used+' / '+b.limit}}</span>
      </button>
     </div>
    </section>
    <div class="brief" v-if="batch">
     <section data-testid="trial-batch">
      <div class="rowline">
       <h2>{{sites[batch.station]}}</h2>
       <strong class="pill" :class="{amber:batch.expired&&!closed(batch)||['PAUSED','PENDING','HANDOVER'].includes(batch.status)}" data-testid="trial-status">{{stage(batch)}}</strong>
      </div>
      <p class="period">{{stamp(batch.start).slice(0,16)}} 至 {{stamp(batch.end).slice(0,16)}}（北京）</p>
      <p class="ref">批次编号 <code>{{batch.id}}</code></p>
      <p v-if="batch.unavailable" class="warn">业务库已更换，本批次失效。原开录名额与负载只能在原库核实。</p>
      <div v-else class="progress">
       <div class="rowline"><b data-testid="trial-used">已开录 {{batch.used}} / {{batch.limit}} 单</b><span>剩余名额 {{batch.remaining}} 单</span></div>
       <progress :value="batch.used" :max="batch.limit" aria-label="开录名额使用情况"></progress>
      </div>
      <dl>
       <dt>主班</dt><dd>{{batch.primary}}</dd>
       <dt>备用</dt><dd>{{batch.backup}}</dd>
       <dt>当班人</dt><dd data-testid="trial-operator">{{batch.operator||'尚未签到'}}</dd>
       <template v-if="manager">
        <dt>人工处理</dt><dd>{{batch.reviewers.join('、')}}</dd>
        <dt>白名单</dt><dd data-testid="trial-orders">{{batch.orders.join('、')}}</dd>
        <dt>申请人</dt><dd>{{batch.actor}} · {{batch.reason}}</dd>
        <dt v-if="batch.reviewer">复核人</dt><dd v-if="batch.reviewer">{{batch.reviewer}} · {{batch.approval}}</dd>
        <dt v-if="batch.paused_by">暂停人</dt><dd v-if="batch.paused_by">{{batch.paused_by}}</dd>
       </template>
      </dl>
      <div v-if="manager&&!batch.unavailable" data-testid="trial-load" class="load">
       <div class="rowline">
        <h3>人工负载</h3>
        <b :class="batch.capacity>=batch.required?'ok':'warn'">可处理 {{batch.capacity}} 件 · 需处理 {{batch.required}} 件</b>
       </div>
       <p>{{batch.reviewers.length}} 人，每件 {{batch.minutes}} 分钟，预留 {{batch.reserve}}%。需求含剩余名额及待办。</p>
       <div class="metrics">
        <div>本班到达<b>{{batch.metrics.arrived}}</b></div>
        <div>本班完成<b>{{batch.metrics.completed}}</b></div>
        <div>当前待办<b>{{batch.metrics.pending}}</b></div>
        <div>最早待办已等<b>{{batch.metrics.oldest_minutes==null?'—':batch.metrics.oldest_minutes+' 分钟'}}</b></div>
        <div>一小时内到期<b>{{batch.metrics.due_soon}}</b></div>
        <div>已超期<b :class="{warn:batch.metrics.overdue>0}">{{batch.metrics.overdue}}</b></div>
       </div>
      </div>
      <template v-if="!closed(batch)">
       <p v-if="batch.busy" class="warn">工位仍有在途作业。请先处理录像和候单，再办理交接或结束批次。过期候单由主管核对实物后在「停复工与交接」中处理。</p>
       <p v-if="batch.expired" class="warn">班次已到期，请主管核对剩余事项并结束或撤销本批。</p>
       <p v-else-if="batch.early">尚未到班，请到时刷新并签到。</p>
       <p v-if="batch.status==='PENDING'&&batch.actor===user">申请人不能自行批准，请交另一位主管复核。</p>
       <p v-if="batch.status==='HANDOVER'">交班期间暂停接单，等待 {{batch.backup}} 用本人账号确认。</p>
       <p v-if="batch.status==='PAUSED'">接单已暂停。请由未执行暂停且不在本批作业名单内的另一位主管复核恢复。</p>
       <p v-for="code in batch.blockers" :key="code" class="warn" data-testid="trial-blocker">{{trialNotice(code)}}</p>
      </template>
      <div class="buttons commands">
       <button v-for="k in available" :key="k" :data-testid="'trial-'+k" :disabled="cannot(batch,k)" @click="edit(k)"
        :class="{solid:primaryActions.includes(k),danger:k==='pause'||k==='close'}">{{actions[k]}}</button>
      </div>
      <details v-if="manager"><summary>签名公钥指纹</summary><code>{{state.fingerprint}}</code></details>
     </section>
    </div>
   </div>
   <section v-else class="blank">
    <h3>{{manager?'尚未安排试点班次':'当前账号没有该工位的排班'}}</h3>
    <p v-if="manager">先导入模拟订单，安排主班、备用和人工处理人员，再申请限定时段与数量的试点。首批获批后，该工位以后都需要有效排班才能接新单。</p>
    <p v-else>请核对岗位和登录账号。如刚完成排班，请刷新查看。</p>
   </section>
  </template>
  <form class="reviewbox" v-if="op&&details" @submit.prevent="run(op)" data-testid="trial-confirmation">
   <h3>{{actions[op]}} · {{sites[details.station]}}</h3>
   <p>{{stamp(details.start)}} 至 {{stamp(details.end)}}（北京） · 开录上限 {{details.limit}} 单</p>
   <p>主班 {{details.primary}}　备用 {{details.backup}}</p>
   <p v-if="op==='create'">订单 {{details.orders.join('、')}}　人工处理 {{details.reviewers.join('、')}}　每件 {{details.minutes}} 分钟，预留 {{details.reserve}}%。</p>
   <p class="warn">{{words[op]}}</p>
   <label class="reason">{{op==='approve'||op==='reject'||op==='resume'?'复核意见':'操作原因'}}
    <input ref="input" data-testid="trial-reason" v-model="reason" :disabled="loading" maxlength="200" placeholder="填写 4 至 200 字，勿输入个人信息" required>
   </label>
   <p v-if="reason&&!valid" class="warn">请单行填写 4 至 200 个可打印字符。</p>
   <label class="check"><input type="checkbox" v-model="confirmed" :disabled="loading" data-testid="trial-confirm">本人已核对批次、人员和操作影响</label>
   <div class="buttons"><button class="solid" :disabled="loading||!confirmed||!valid" data-testid="trial-submit">{{op==='takeover'?actions[op]:'确认'+actions[op]}}</button>
    <button type="button" :disabled="loading" @click="reset" data-testid="trial-back">返回</button>
   </div>
  </form>
  <section v-if="manager&&!planning&&timeline.length" class="events" data-testid="trial-history">
   <h3>本批操作记录</h3>
   <div v-for="(event,i) in timeline" :key="i">
    <time>{{stamp(event.at)}}</time><b>{{event.action==='restart'?'重启复验':event.action==='invalidate'?'排班失效':actions[event.action as Action]||event.action}}</b><span>{{event.actor}}</span><span>{{event.reason}}</span>
   </div>
  </section>
  <p class="footnote">仅限本机模拟。按北京时间排班，批次获批不代表正式业务放行。</p>
 </template>
</div>
</template>
<style scoped src="./trial.css"></style>
