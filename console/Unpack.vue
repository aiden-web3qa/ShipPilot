<script setup lang="ts">
import {ref,onMounted,computed} from 'vue'
import {request,type Lab} from './session'
type Evaluation={eval_id:string,final_risk_score:number,decision:string,checks:{code:string,reason:string}[],reason_codes:string[]}
type Case={return_id:string,order_id:string,version:number,round_no:number,status:string,deadline_at:string|null,latest_eval:Evaluation|null,missing_items:string[]}
type Item={ticket:string,id:string,purpose:string,mapping:number,weight:number,gross:number|null,net:number|null,intake:string|null,assets:string[],missing:string[],integrity:string}
type Task={task_id:string,return_id:string|null,local_ticket_id:string|null,owner_id:string,version:number,due_at:string}
type Desk={case:Case|null,materials:Item[],history:{id:string,eid:string,status:string,scope:string,notes:string[],at:string,revision:number}[],tasks:{id:string,late:boolean,reason:string,slot:string}[],actions:{version:number,type:string,actor:string,reason:string}[],tracking:string[],kind:string,slots:{local_ticket_id:string,hand_off_id:string,slot:string}[],pending:{reference:string,state:string}[],comparison?:{delta:number|null,threshold:number|null,reason:string}}
const data=ref<Desk>(),list=ref<Case[]>([]),tasks=ref<Task[]>([]),rid=ref(''),eid=ref(''),error=ref(''),msg=ref(''),busy=ref(false)
const role=ref('reviewer'),slot=ref('B-03'),handoff=ref('H-01'),tracking=ref(''),seal=ref(''),scope=ref('UNKNOWN'),notes=ref(''),reason=ref(''),reference=ref(''),next=ref(''),owner=ref('lead')
const active=computed(()=>data.value?.case),evaluation=computed(()=>active.value?.latest_eval),materials=computed(()=>[...(data.value?.materials||[])].sort((a,b)=>b.purpose.localeCompare(a.purpose)))
const incoming=computed(()=>materials.value.filter(m=>m.purpose==='RETURN')),selected=computed(()=>incoming.value.find(m=>m.id===eid.value))
const revision=computed(()=>1+Math.max(0,...(data.value?.history||[]).filter(r=>r.eid===eid.value).map(h=>h.revision)))
const terminal=computed(()=>['CANCELLED','CLOSED'].includes(active.value?.status||''))
const states:Record<string,string>={CLOSED:'已办结',CANCELLED:'已撤销',DECIDED:'已有内部意见',NEED_INFO:'待补证',IN_REVIEW:'复核中',WAIT_RETURN:'等待退件'}
const labels:Record<string,string>={RETURN_OPEN:'缺少拆箱过程',GAPS:'录制有缺口',SCOPE:'非整箱或范围未定',DEADLINE:'截止时间未知',MISSING_MEDIA:'影像缺件',POLICY_UNAPPROVED:'策略未核准',WEIGHT_UNAVAILABLE:'重量不可比',SHIPMENT:'缺发货原件',FROZEN:'已冻结',UNVERIFIED:'尚未核验',INSPECTION:'待人工检查',INTAKE:'待登记交接',OVERDUE:'已逾期',UNREADABLE:'面单不可读',TRACKING_REVIEW:'退件号待核',IDENTITY_CONFLICT:'身份有争议',MULTIPLE_PARCELS:'多包裹待分项',MULTIPLE_SOURCES:'多个发货来源',MAPPING_PENDING:'归属审批中',SEAL:'封签',TRACE:'称量轨迹',FRAME:'关键帧',VIDEO_TOP:'主路原片',VIDEO_SIDE:'侧路原片'}
const describe=(codes:string[])=>codes.map(k=>labels[k]||k).join('、')
const format=(n:number|null)=>n==null?'待核实':n.toLocaleString('zh-CN')+' g'
async function send(path:string,body?:object,user=role.value){
 const lab:Lab=await request('/lab/state')
 return request('/v1/'+path,lab.auth[user],body)
}
function switchBox(){
 tracking.value='';seal.value='';notes.value='';scope.value='UNKNOWN'
 const b=data.value?.slots.find(t=>t.local_ticket_id===selected.value?.ticket)
 slot.value=b?.slot||'B-03';handoff.value=b?.hand_off_id||'H-01'
}
async function load(){
 const rows=(await send('returns?limit=100')).items as Case[]
 list.value=rows
 if(!rows.some(r=>r.return_id===rid.value))rid.value=rows.find(r=>!['CANCELLED','CLOSED'].includes(r.status))?.return_id||rows[0]?.return_id||''
 const desk=await request('/lab/desk?'+new URLSearchParams({rid:rid.value,actor:role.value})) as Desk
 data.value=desk
 if(!incoming.value.some(m=>m.id===eid.value))eid.value=incoming.value[0]?.id||''
 switchBox()
 tasks.value=(await send('work/search',{cursor:null,state:'OPEN',limit:100})).items
}
async function run(f:()=>Promise<void>){
 if(busy.value)return
 busy.value=true;error.value='';msg.value=''
 try{await f()}catch(e){
 const m=(e as Error).message
 error.value=(m.includes('409')?'案件、评估或实物条件已变化，请刷新后重新核实。':'操作未完成，请核对输入及当前身份。')+' '+m
 }finally{busy.value=false}
}
const path=()=> 'returns/'+encodeURIComponent(active.value!.return_id)
async function change(url:string,b:object,user:string,text:string){
 await send(url,b,user)
 msg.value=text
 reason.value='';reference.value='';next.value=''
 await load()
}
async function receive(){
 const m=selected.value!
 await change(path()+'/receipts',{case_version:active.value!.version,local_ticket_id:m.ticket,evidence_id:m.id,mapping_version:m.mapping,received_at:new Date().toISOString(),storage_slot:slot.value,hand_off_id:handoff.value},'RC-02','已登记交接，请核对人工观察。')
}
async function examine(){
 const m=selected.value!
 await change(path()+'/inspections',{case_version:active.value!.version,intake_id:m.intake,weight_version:m.weight,input_version:revision.value,evidence_id:m.id,asset_ids:m.assets,observed_tracking:tracking.value.trim()||null,observed_seal:seal.value.trim()||null,scope:scope.value,condition_notes:[notes.value.trim()]},'RC-02','人工检查已保存，已按封存版本重新评估。')
}
async function review(action:string){
 await change(path()+'/reviews',{case_version:active.value!.version,eval_id:evaluation.value?.eval_id??null,action,reason:reason.value,evidence_ids:materials.value.map(m=>m.id)},role.value,'内部意见已记录。')
}
async function amend(action:string){
 await change(path()+'/amendments',{case_version:active.value!.version,action,reason:reason.value,tracking_numbers:action==='REPLACE_TRACKING'?[next.value]:[],evidence_ids:action==='ADD_EVIDENCE'?[eid.value]:[]},'lead','已追加记录，旧版本保留。')
}
async function outcome(){
 await change(path()+'/outcomes',{case_version:active.value!.version,round_no:active.value!.round_no,source:'PLATFORM',outcome_code:'NO_REFUND',reference:reference.value.trim(),occurred_at:new Date().toISOString()},'source','模拟结果已登记，请核对回执状态。')
}
async function move(t:Task){
 await change('work/'+t.task_id+'/actions',{version:t.version,action:'REASSIGN',owner_id:owner.value,due_at:new Date(Date.now()+3600000).toISOString(),reason:reason.value},'lead','负责人已变更，处理时限为一小时。')
}
onMounted(()=>run(load))
</script>
<template>
<section class="desk">
<div class="line"><h2>退件队列</h2><button @click="run(load)" :disabled="busy">刷新案件</button></div>
<div class="actions"><button v-for="user in ['reviewer','lead']" :key="user" :class="{solid:role===user}" :disabled="busy" @click="run(async()=>{role=user;reason='';await load()})">{{user==='lead'?'主管甲':'审核员'}}</button></div>
<select v-if="list.length" v-model="rid" aria-label="选择案件" :disabled="busy" @change="run(async()=>{data=undefined;reason='';await load()})">
<option v-for="r in list" :key="r.return_id" :value="r.return_id">{{states[r.status]}} · {{r.return_id}}</option></select>
<p v-else>先到「售后受理」登记一笔申请。</p>
<p v-if="active">{{active.order_id}}　·　第 {{active.round_no}} 轮　·　案件版本 {{active.version}}　·　{{states[active.status]}}</p>
<p v-if="active">截止时间 {{active.deadline_at?new Date(active.deadline_at).toLocaleString():'未提供，请优先核实'}}</p>
<p v-if="msg" role="status" class="notice">{{msg}}</p><p v-if="error" role="alert" class="warning">{{error}}</p>
</section>
<section class="desk" v-if="active&&data">
<h2>实物与材料</h2>
<div class="compare">
<div v-for="m in materials" :key="m.id" class="box">
<small>{{m.purpose==='RETURN'?'退件':'发货'}}　·　{{m.ticket}}</small>
<strong>净重 {{format(m.net)}}</strong>
毛重 {{format(m.gross)}} · 重量版本 {{m.weight}}<br>{{m.assets.length}} 件材料 · {{m.integrity==='VERIFIED'?'已签收':'待核验'}}
<p v-if="m.missing.length" class="bad">缺项 {{describe(m.missing)}}</p>
</div></div>
<p v-if="data.kind==='REFUND_ONLY'">仅退款申请直接审核，不登记拆箱。</p>
<p v-else-if="!incoming.length">尚无已归属的退件。请在收货台上传材料，或为无号件提交认领。</p>
<template v-else-if="selected&&!terminal">
<select aria-label="退件交接号" v-model="eid" @change="switchBox"><option v-for="m in incoming" :key="m.id" :value="m.id">{{m.ticket}} · {{m.intake?'已交接':'待交接'}}</option></select>
<form v-if="!selected.intake" @submit.prevent="run(receive)">
<label>保管库位<input v-model="slot" required></label><label>交接批次<input v-model="handoff" required></label><button :disabled="busy" class="solid">登记实物交接</button></form>
<form v-else @submit.prevent="run(examine)">
<p>预期退件号 {{data.tracking.join('、')||'未提供'}}，无法辨认时留空。检查只采用已封存的称量版本。</p>
<label>实见退件号<input v-model="tracking"></label><label>实见封签<input v-model="seal"></label>
<select v-model="scope" aria-label="退回范围"><option value="UNKNOWN">范围未知</option><option value="FULL">整箱退回</option><option value="PARTIAL">部分退回</option><option value="MIXED">混装</option></select>
<label>检查说明<input v-model="notes" required></label><button class="solid" :disabled="busy||!notes.trim()">提交人工检查</button>
</form>
</template>
<div v-for="h in data.history" :key="h.id" class="row"><b>检查版本 {{h.revision}} · {{h.status==='SUPERSEDED'?'已替换':'人工检查'}}</b><p>{{h.at}}　{{h.notes.join('、')}}</p></div>
</section>
<section class="desk" v-if="active&&data">
<h2>复核依据</h2>
<template v-if="evaluation">
<div class="score"><strong>{{evaluation.final_risk_score}} 分</strong>　{{evaluation.decision==='MANUAL_REVIEW'?'人工复核':evaluation.decision==='INSPECT_FIRST'?'先验货':'建议通过'}}　·　仅供内部复核</div>
<p v-if="data.comparison">净重减少 {{format(data.comparison.delta)}}　·　阈值 {{format(data.comparison.threshold)}}　·　{{data.comparison.reason}}</p>
<p class="warning" v-if="evaluation.reason_codes.length">限制条件　{{describe(evaluation.reason_codes)}}</p>
<details><summary>查看逐条规则</summary><p v-for="c in evaluation.checks" :key="c.code">{{c.code}}　{{c.reason}}</p></details>
</template><p v-else>暂无可用评估，不允许批准。</p>
<label>处理说明<input v-model="reason" placeholder="填写采信依据和理由"></label>
<template v-if="!terminal">
<div class="actions">
<button class="solid" :disabled="busy||!reason.trim()" @click="run(()=>review('REQUEST_INFO'))">请求补证</button>
<button :disabled="busy||!reason.trim()" @click="run(()=>review('ESCALATE'))">升级复核</button>
<button :disabled="busy||!reason.trim()||role!=='lead'||evaluation?.decision!=='AUTO_APPROVE'||!!evaluation?.reason_codes.length" @click="run(()=>review('APPROVE'))">批准内部意见</button>
<button :disabled="busy||!reason.trim()" @click="run(()=>review('CANCEL'))">撤销并释放占用</button></div>
<details v-if="role==='lead'"><summary>更换退件号、补证或登记模拟结果</summary>
<form @submit.prevent="run(()=>amend('REPLACE_TRACKING'))"><input v-model="next" aria-label="新退件号" required><button :disabled="busy||!reason.trim()">更新退件号</button></form>
<button v-if="eid" :disabled="busy||!reason.trim()" @click="run(()=>amend('ADD_EVIDENCE'))">追加当前退件材料</button>
<form @submit.prevent="run(outcome)"><input required aria-label="外部回执引用" v-model="reference" placeholder="模拟回执引用"><button :disabled="busy||!reference.trim()">登记平台未退款结果</button></form>
<p>仅写入演练数据库，不向外部平台发起退款。涉及履约数量的回执需另做逐行确认。</p>
</details></template>
<button v-else-if="active.status==='CLOSED'&&role==='lead'" :disabled="busy||!reason.trim()" @click="run(()=>amend('REOPEN'))">主管重开案件</button>
<p v-for="o in data.pending" :key="o.reference">{{o.reference}} · {{o.state}}</p>
<details v-if="data.actions.length"><summary>查看处理记录</summary><p v-for="a in data.actions" :key="a.version">版本 {{a.version}} · {{a.actor}} · {{a.type}}　{{a.reason}}</p></details>
</section>
<section class="desk" v-if="data"><h2>待办 · {{tasks.length}}</h2>
<label v-if="role==='lead'">改派给<select v-model="owner"><option value="reviewer">审核员</option><option value="lead">主管甲</option></select></label>
<div class="row" v-for="t in tasks" :key="t.task_id"><b>{{data.tasks.find(a=>a.id===t.task_id)?.reason}}　{{t.local_ticket_id}}　{{data.tasks.find(a=>a.id===t.task_id)?.slot}}</b>
<button v-if="t.return_id" :disabled="busy" @click="run(async()=>{rid=t.return_id!;reason='';await load()})">回到案件</button><p>{{t.return_id}} · {{t.owner_id}} · {{new Date(t.due_at).toLocaleString()}} <span class="bad" v-if="data.tasks.find(a=>a.id===t.task_id)?.late">已到期</span></p>
<button v-if="role==='lead'" :disabled="busy||!reason.trim()" @click="run(()=>move(t))">改派待办</button></div>
</section>
</template>
<style scoped>
.desk{overflow-wrap:anywhere}.actions,.desk select,.desk label,details,form{margin-top:12px}.desk input,.desk select{width:100%;max-width:100%;min-width:0;flex:1;font:inherit;color:#19394b;border:1px solid #c6d2d9;border-radius:7px;padding:9px;background:white}
form{display:grid;grid-template-columns:minmax(0,1fr)}form label,form select{margin-top:0!important}
.compare{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:12px 0}.box{background:#eef5f7;border-radius:8px;padding:14px;font-size:13px;line-height:1.9}.box strong{display:block;font-size:18px}
.score{padding:12px 16px;background:#e4f4ee;color:#12594e;margin:14px 0;border-radius:8px}.score strong{font-size:24px}
@media(max-width:500px){.compare{grid-template-columns:1fr}}
</style>
