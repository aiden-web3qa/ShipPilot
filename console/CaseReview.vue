<script setup lang="ts">
import {principal,can,secure} from './identity'
import {computed,ref,watch,onUnmounted} from 'vue'
import {type Lab,request} from './session'
import {closed,explain,local,name,path,trackingIssue,type Detail,type Task,type Fact} from './caseDesk'
import CaseMaterials from './CaseMaterials.vue'

const props=defineProps<{lab:Lab,risk:boolean,item:Detail,changed:boolean,locked:boolean}>()
const emit=defineEmits<{busy:[value:boolean],applied:[conflict:boolean],ack:[],open:[]}>()
const reason=ref(''),action=ref('REQUEST_INFO'),tracking=ref('')
const saving=ref(false),notice=ref(''),error=ref(''),confirm=ref(false)
const voidId=ref(''),uncertain=ref(false)
const factType=ref('T01'),reference=ref(''),chosen=ref<Record<string,number>>({})
const owner=ref(secure.value?props.lab.reviewers?.[0]||'':'reviewer')
const ev=computed(()=>props.item.latest_eval)
const blocked=computed(()=>props.locked||props.changed||saving.value)
const disabled=computed(()=>blocked.value||!reason.value.trim())
const root=computed(()=>path(props.item.return_id))
const ids=computed(()=>props.item.materials.items.map(m=>m.evidence_id))
const tasks=computed(()=>props.item.materials.pending)
const facts=computed(()=>props.item.facts)
const results=computed(()=>props.item.pending_outcomes||[])
const outstanding=(f:Fact)=>results.value.find(r=>r.reference===f.source_ref)
const codes=computed(()=>tracking.value.split(/[，,\s]+/).filter(Boolean))
const invalidTracking=computed(()=>action.value==='REPLACE_TRACKING'?trackingIssue(codes.value):'')
const needsConfirm=computed(()=>['CANCEL','APPROVE','REOPEN'].includes(action.value)||
  facts.value.length>0&&['REPLACE_TRACKING','ADD_EVIDENCE'].includes(action.value))
const cannotReview=computed(()=>disabled.value||!!invalidTracking.value||needsConfirm.value&&!confirm.value)
const wrongReceipt=computed(()=>factType.value==='ALLOCATION'&&results.value.length>0&&!results.value.some(r=>r.reference===reference.value))
const missingProof=(f:Fact)=>f.evidence_ids.some(id=>!ids.value.includes(id))||
  (f.code==='ALLOCATION'&&results.value.length>0&&!outstanding(f))
const resultNames={FULFILLED:'履约完成',REFUNDED:'已退款',PARTIAL:'部分履约'}
const active=computed(()=>!closed(props.item.status))
const editable=computed(()=>active.value&&props.item.status!=='DECIDED')
const marks=computed(()=>[...new Set([...props.item.missing_items,...ev.value?.reason_codes||[]])])
const options=computed(()=>{
 const list:string[]=[]
 if(editable.value)list.push('REQUEST_INFO','ESCALATE')
 if(active.value&&props.item.kind==='RETURN_REFUND')list.push('REPLACE_TRACKING')
 if(active.value&&ids.value.length)list.push('ADD_EVIDENCE')
 if(props.risk&&editable.value&&ev.value?.decision==='AUTO_APPROVE'&&!marks.value.length)list.push('APPROVE')
 if(props.risk&&editable.value&&ev.value?.decision==='INSPECT_FIRST'&&props.item.status==='WAIT_RETURN')list.push('INSPECT_FIRST')
 if(editable.value&&!results.value.length)list.push('CANCEL')
 if(props.item.status==='CLOSED')list.push('REOPEN')
 return list.filter(a=>['REOPEN','APPROVE'].includes(a)?can('approve'):can(props.risk?'risk':'service'))
})
const allocation=computed(()=>props.item.lines.map(l=>({package_line_id:l.package_line_id,quantity:chosen.value[l.package_line_id]||0})).filter(l=>l.quantity>0))
const invalidAmount=computed(()=>!allocation.value.length||props.item.lines.some(l=>{
 const n=chosen.value[l.package_line_id]||0;return !Number.isInteger(n)||n<0||n>l.reserved
}))
const cannotRecord=computed(()=>disabled.value||!reference.value||wrongReceipt.value||
 (factType.value==='ALLOCATION'?invalidAmount.value:!ids.value.length||!props.item.active_receipts.length))
function useReceipt(ref:string){
 if(blocked.value)return
 factType.value='ALLOCATION'
 reference.value=ref
 chosen.value={}
}
function acknowledge(){
 if(props.locked||saving.value)return
 uncertain.value=false;error.value=''
 emit('ack')
}
let alive=true
onUnmounted(()=>alive=false)
watch([()=>props.item.version,()=>JSON.stringify(results.value)],()=>{
 confirm.value=false
 chosen.value={}
 if(!options.value.includes(action.value))action.value=options.value[0]||''
},{immediate:true})
watch(action,()=>{confirm.value=false;tracking.value=''})
watch([reason,tracking,()=>props.changed,()=>ev.value?.eval_id],()=>{confirm.value=false;voidId.value=''})
async function save(url:string,body:object,label:string,actor='reviewer'){
 if(disabled.value)return
 saving.value=true;error.value='';notice.value='';emit('busy',true)
 try{
   await request(url,props.lab.auth[actor],body)
   if(!alive)return
   notice.value=label
   reason.value='';tracking.value='';confirm.value=false;reference.value='';action.value='REQUEST_INFO'
   emit('applied',false)
 }catch(e){
   if(!alive)return
   confirm.value=false;voidId.value=''
   error.value=explain(e)
   if(!/HTTP (400|422)\b/.test(error.value)){
    uncertain.value=!/HTTP (401|403|404|409)\b/.test(error.value)
    emit('applied',true)
   }
 }finally{if(alive){saving.value=false;emit('busy',false)}}
}
function review(){
 const a=action.value
 if(cannotReview.value||!options.value.includes(a))return
 const amend=['REPLACE_TRACKING','ADD_EVIDENCE','REOPEN'].includes(a)
 const body={action:a,reason:reason.value.trim(),case_version:props.item.version,
   evidence_ids:amend&&a!=='ADD_EVIDENCE'?[]:ids.value,
   ...(amend?{tracking_numbers:a==='REPLACE_TRACKING'?codes.value:[]}:{eval_id:ev.value?.eval_id||null})}
 void save(root.value+(amend?'/amendments':'/reviews'),body,'已记录 · '+name(a),['APPROVE','REOPEN'].includes(a)?'lead':props.risk?'inspector':'reviewer')
}
function task(t:Task,complete:boolean){
 const now=Date.now(),deadline=Date.parse(props.item.deadline_at||'')
 // Reassigning overdue work sets an internal follow-up only. It never moves the case deadline.
 const due=deadline>now?Math.min(now+3600000,deadline):now+3600000
 void save('/v1/work/'+t.task_id+'/actions',{
  version:t.version,action:complete?'COMPLETE':'REASSIGN',owner_id:complete?t.owner_id:owner.value,
  due_at:complete?t.due_at:new Date(due).toISOString(),reason:reason.value.trim()
 },complete?'待办已完成':'已转交待办','lead')
}
function fact(a:string,f?:Fact){
 if(a==='RECORD'&&cannotRecord.value||a==='CONFIRM'&&f&&missingProof(f)||a==='VOID'&&voidId.value!==f?.fact_id)return
 voidId.value=''
 const code=f?.code||factType.value
 void save(root.value+'/facts',{case_version:props.item.version,action:a,code,fact_id:f?.fact_id||null,
   source_ref:f?.source_ref||reference.value.trim(),reason:reason.value.trim(),
   lines:f?.lines||(code==='ALLOCATION'?allocation.value:[]),evidence_ids:f?.evidence_ids||ids.value
 },a==='RECORD'?'已记录，等待另一人确认':a==='CONFIRM'?'已复核事实':'已作废事实',a==='RECORD'?'inspector':'lead')
}
function settle(f:Fact){
 const receipt=outstanding(f)
 if(results.value.length&&!receipt)return
 const used=f.lines.reduce((sum,line)=>sum+line.quantity,0)
 const total=props.item.lines.reduce((sum,line)=>sum+line.reserved,0)
 void save(root.value+'/outcomes',{case_version:props.item.version,round_no:props.item.round_no,source:'PLATFORM',reference:f.source_ref,
   outcome_code:receipt?.outcome_code??(used<total?'PARTIAL':'FULFILLED'),occurred_at:receipt?.occurred_at??new Date().toISOString()},'已登记模拟履约回执，请核对办结状态','source')
}
</script>

<template>
<section class="record">
 <div class="line"><div><small>{{item.order_id}} · 第 {{item.round_no}} 轮</small><h2 data-testid="case-selected">{{item.return_id}}</h2></div><b data-testid="case-status">{{name(item.status)}} · v{{item.version}}</b></div>
 <p>{{name(item.kind)}}　{{name(item.reason_code)}}　{{local(item.deadline_at)}}</p>
 <div v-for="l in item.lines" :key="l.package_line_id" class="balance">
  <span>{{l.package_id}} · {{l.package_line_id}}</span><span>申请 {{l.qty}}</span><span>占用 {{l.reserved}}</span><span>履约 {{l.consumed}}</span><span>释放 {{l.released}}</span>
 </div>
 <p v-if="item.kind==='RETURN_REFUND'">退件号 {{item.materials.expected_tracking_masked.join('、')||'待补'}}　已收 {{item.active_receipts.length}} 件　人工验货 {{item.inspection_ids.length}} 次</p>
 <p v-else>仅退款，没有退件，拆箱与复称不适用。</p>
 <div v-for="r in results" :key="r.reference" class="warning" data-testid="case-pending-result">
  <b>平台回执待核实 · {{resultNames[r.outcome_code]}}</b>
  <p>来源凭证编号 {{r.reference}}　{{local(r.occurred_at)}}</p>
  <p>请风控人员按此编号逐行登记履约量。另一位主管确认后，风控人员须按原回执办结。核实前保留原占用。</p>
 </div>
 <p class="warning" v-if="changed" role="alert">{{uncertain?'提交结果未确认。请先核查处理记录、待办和回执，勿重复提交。':'案件信息已变化。请核对最新评估、材料、待办和回执。'}}原意见已保留。 <button data-testid="case-ack" :disabled="locked||saving" @click="acknowledge">已核对更新</button></p>
 <div class="tools"><button v-if="risk?(can('risk')||can('approve')):(can('appeal')||can('approve'))" :disabled="blocked" data-testid="case-support" @click="emit('open')">{{risk?'核对图像与关联':'查看申诉材料'}}</button>
 <span>未向外部平台发送请求</span></div>
</section>
<section v-if="risk" data-testid="case-rules">
 <div class="line"><h2>规则复核</h2><small>{{ev?name(ev.decision):'未取得当前评估'}}</small></div>
 <template v-if="ev">
  <div class="line score"><b>{{ev.final_risk_score}} 分</b><span>规则 {{ev.policy_version}}　{{local(ev.cutoff_at)}}</span></div>
  <p>分值仅累计已核实的命中项。缺资料或规则未启用时，0 分不能排除差异。此处不展示影子评分。</p>
  <div class="check" v-for="r in ev.checks" :key="r.code">
   <b>{{name(r.code)}}</b><strong>{{name(r.outcome)}}</strong>
   <span>{{r.code==='G01'?'关联线索需单独核查，不计入此项。':r.reason}}</span>
  </div>
  <p v-for="hit in ev.rule_hits" :key="hit.rule_code">{{hit.reason}}　+{{hit.score_delta}} 分</p>
 </template>
 <p v-else>暂不作分值判断，请按原件和人工检查记录核实。</p>
 <p v-if="marks.length" class="warning">待核事项　{{marks.map(name).join('、')}}</p>
</section>
<CaseMaterials :key="item.version" :lab="lab" :item="item" :risk="risk" :locked="blocked" @busy="emit('busy',$event)"/>
<section class="process">
 <h2>{{risk?'复核意见':'案件处理'}}</h2>
 <p class="notice" role="status" data-testid="case-saved" v-if="notice">{{notice}}</p>
 <p v-if="error" class="warning" role="alert">{{error}}</p>
 <template v-if="options.length||tasks.length||risk&&active">
  <label>处理理由<textarea maxlength="256" rows="2" data-testid="case-reason" v-model="reason" :disabled="saving" placeholder="填写本次复核、待办或事实核对的依据"></textarea></label>
 </template>
 <template v-if="options.length">
  <label>处理方式<select v-model="action" data-testid="case-action" :disabled="blocked"><option v-for="a in options" :key="a" :value="a">{{name(a)}}</option></select></label>
  <label v-if="action==='REPLACE_TRACKING'">新的退件号<input v-model="tracking" :disabled="blocked" placeholder="多个号码用逗号分隔"></label>
  <p v-if="invalidTracking" class="warning" role="status">{{invalidTracking}}</p>
  <p v-if="['REPLACE_TRACKING','ADD_EVIDENCE','REOPEN'].includes(action)">本次更正会使旧的核实事实失效。{{action==='ADD_EVIDENCE'?'将关联本案当前全部材料并重新评估。':''}}</p>
  <label class="accept" v-if="needsConfirm"><input type="checkbox" v-model="confirm" :disabled="blocked||!reason.trim()"> {{action==='CANCEL'?'确认撤销并释放占用数量':['REPLACE_TRACKING','ADD_EVIDENCE'].includes(action)?'确认更正并使原核实事实失效':'确认以主管身份提交'}}</label>
  <p v-if="action==='REQUEST_INFO'">请在处理理由中明确缺哪些材料，提交后将生成补证待办。</p>
  <button class="solid" data-testid="case-submit" :disabled="cannotReview" @click="review">提交{{name(action)}}</button>
 </template>
 <p v-else>当前状态无需继续审核。</p>
 <template v-if="tasks.length&&can('approve')">
  <h3>待办事项 · {{tasks.length}}</h3>
  <p>请填写理由并核实案件原期限。转交后须在 1 小时或案件期限内处理，以较早者为准。原期限已过时，请立即跟进，内部待办限时 1 小时，案件仍按原期限计时。</p>
  <label>转交给<select v-model="owner" :disabled="blocked"><option v-for="id in lab.reviewers" :value="id" :key="id">{{id}}</option><template v-if="!secure"><option value="reviewer">审核员</option><option value="inspector">复核员</option><option value="lead">主管</option></template></select></label>
  <div class="row" v-for="t in tasks" :key="t.task_id" data-testid="case-task">
   <b>{{t.reason}} · {{name(t.owner_id)}}</b><p v-if="t.local_ticket_id" data-testid="case-ticket">保管单号 {{t.local_ticket_id}}</p><p>{{local(t.due_at)}} 前</p>
   <div class="tools"><button :disabled="disabled||!!(results.length&&t.reason==='逐行核实履约数量')" @click="task(t,true)">完成待办</button><button :disabled="disabled||!owner" @click="task(t,false)">转交待办</button></div>
  </div>
 </template>
 <details v-if="item.actions.length"><summary>处理记录 · {{item.actions.length}}</summary>
  <div v-for="a in item.actions" :key="a.case_version" class="row">
   <b>v{{a.case_version}}　{{name(a.action)}} · {{name(a.actor_id)}}</b>　{{local(a.created_at)}}<p v-if="a.reason">{{a.reason}}</p>
  </div>
 </details>
 <details v-if="risk&&active" data-testid="case-facts"><summary>双人核实与履约 · {{facts.length}}</summary>
   <p>风控复核员登记依据，另一位主管复核后生效。退款与履约仅模拟平台结果，不会触发真实扣款。</p>
   <template v-if="can('risk')">
   <button v-for="r in results" :key="r.reference" :disabled="blocked" @click="useReceipt(r.reference)" data-testid="case-use-receipt">按回执 {{r.reference}} 填写履约量</button>
   <label>核实项目<select v-model="factType" :disabled="blocked"><option v-for="f in ['T01','S01','C01','ALLOCATION']" :key="f" :value="f">{{name(f)}}</option></select></label>
   <label>来源凭证编号<input v-model.trim="reference" maxlength="256" :disabled="blocked"></label>
   <template v-if="factType==='ALLOCATION'"><label v-for="l in item.lines" :key="l.package_line_id">{{l.package_line_id}} 本次履约量（最多 {{l.reserved}}）<input type="number" min="0" :max="l.reserved" :disabled="blocked" v-model.number="chosen[l.package_line_id]"></label>
   <p v-if="wrongReceipt" class="warning" role="status">凭证编号与待核回执不符，请使用本案的原回执编号。</p>
   <p v-else-if="invalidAmount" role="status">请至少登记一行履约量，数量须为整数且不超过该行占用数。</p></template>
   <p v-else>请先核对本案的收件、验货及封签凭证，提交时引用全部关联证据。{{!item.active_receipts.length?'当前没有已核实的收件凭证。':''}}</p>
   <button :disabled="cannotRecord" @click="fact('RECORD')">登记待核事实</button></template>
   <div class="row" v-for="f in facts" :key="f.fact_id">
    <b>{{name(f.code)}} · {{f.source_ref}} · {{f.valid?'已确认':'待确认'}}</b>
    <p>{{name(f.actor_id)}}　{{f.reason}}</p>
    <p v-if="f.evidence_ids.length">关联证据　{{f.evidence_ids.join('、')}}</p>
    <p class="warning" v-if="missingProof(f)">原凭证与当前材料或待核回执不符，请核查后再处理。</p>
    <p v-for="l in f.lines" :key="l.package_line_id">{{l.package_line_id}} 履约 {{l.quantity}}</p>
    <div class="tools">
     <button v-if="can('approve')&&!f.valid" :disabled="disabled||missingProof(f)||f.actor_id===(principal?.username||'lead')" @click="fact('CONFIRM',f)">主管确认</button>
     <template v-if="can('approve')">
      <button v-if="voidId!==f.fact_id" :disabled="disabled" @click="voidId=f.fact_id">作废事实</button>
      <template v-else><button :disabled="disabled" @click="fact('VOID',f)">确认作废 {{f.source_ref}}</button><button @click="voidId=''">保留事实</button></template>
     </template>
     <button v-if="can('risk')&&f.valid&&f.code==='ALLOCATION'&&(!results.length||outstanding(f))" :disabled="disabled" @click="settle(f)">{{outstanding(f)?'按原回执办结':'登记模拟履约回执'}}</button>
    </div>
   </div>
 </details>
</section>
</template>
<style scoped>
.warning,.row{overflow-wrap:anywhere}
.record .line>b{color:#076b62;background:#e8f5ee;border-radius:5px;padding:5px 10px;font-size:14px}
.record h2{font-family:Consolas,"Microsoft YaHei",sans-serif}
.balance,.check{padding:12px 0;border-bottom:1px solid #e2ebef;font-size:14px}
.balance{display:flex;flex-wrap:wrap;gap:4px 1em}
@media(max-width:480px){.balance>span:first-child{flex-basis:100%}}
.tools{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:12px}
.tools span,.score span,.check span{color:#506675;font-size:13px}
.score{margin:12px 0}
.score b{font-size:24px;font-variant-numeric:tabular-nums;color:#076b62}
.check{display:grid;grid-template-columns:8em 6em minmax(0,1fr);align-items:baseline;gap:5px}
.check strong{color:#79501c}
.process label:not(.accept){display:grid;grid-template-columns:minmax(0,1fr);gap:5px}
.process label{font-size:14px;margin:12px 0}
.process textarea{resize:vertical}
.process button.solid{margin-top:12px}
.process details{margin-top:10px}
.process summary{font-weight:600;color:#076b62}
@media(max-width:630px){.check{grid-template-columns:1fr auto}.check span{grid-column:1/-1}}
</style>
