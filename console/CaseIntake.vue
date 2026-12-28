<script lang="ts">
import {computed, ref, watch} from 'vue'
import {request,type Lab} from './session'

type Application={id:string,refund:boolean,order:string}
type Accepted=Application&{lines:{package_line_id:string,quantity:number}[]}
type Submission=Application&{key:string,body:{kind:string,reason_code:string,expected_tracking:string[],
  lines:{package_line_id:string,quantity:number}[],[field:string]:unknown},hours:number}
function intakeState(){
 return {pending:ref<Submission>(),receipt:ref<Accepted>(),busy:ref(false),error:ref('')}
}
// The root replaces its Lab snapshot on sign-out. No request payload is written to web storage.
const bySession=new WeakMap<Lab,ReturnType<typeof intakeState>>()
</script>
<script setup lang="ts">
import {explain,name,trackingIssue,type Index} from './caseDesk'

const props=defineProps<{lab:Lab,index:Index,loading:boolean,focusOrder?:string}>()
const emit=defineEmits<{refresh:[id?:string],show:[id:string]}>()
const state=bySession.get(props.lab)??intakeState()
bySession.set(props.lab,state)
const {pending,receipt,busy,error}=state
const previous=pending.value
const order=ref(previous?.order||props.focusOrder||receipt.value?.order||'O-2601')
const counts=ref<Record<string,number>>({})
const lines=computed(()=>props.index.lines.filter(l=>l.order_id===order.value))
const choices=computed(()=>[...new Set(props.index.lines.map(l=>l.order_id))])
const kind=ref(previous?.body.kind||'RETURN_REFUND'),reason=ref(previous?.body.reason_code||'QUANTITY')
const tracking=ref(previous?previous.body.expected_tracking.join(', '):order.value==='O-2601'&&!receipt.value?'IN-9016':'')
const hours=ref(previous?.hours??24)
const locked=computed(()=>props.loading||busy.value||!!pending.value)
const accepted=computed(()=>!!receipt.value&&order.value===receipt.value.order)
const requested=computed(()=>lines.value.map(l=>({package_line_id:l.package_line_id,quantity:counts.value[l.package_line_id]})).filter(l=>l.quantity>0))
const codes=computed(()=>tracking.value.split(/[，,\s]+/).filter(Boolean))
const issue=computed(()=>{
 if(!lines.value.length)return '请先选择有可退余量的订单。'
 for(const l of lines.value){
  const n=counts.value[l.package_line_id]
  if(!Number.isInteger(n)||n<0||n>l.available)return l.package_line_id+' 申请数量须为 0 至 '+l.available+' 的整数，请核对最新余量。'
 }
 if(!lines.value.some(l=>l.available>0))return '该订单已无可退数量，请核对已受理的申请。'
 if(!requested.value.length)return '请至少填写一行大于 0 的申请数量。'
 return kind.value==='RETURN_REFUND'?trackingIssue(codes.value):''
})
function resetCounts(preserve=false){
 const sent=pending.value?.body.lines||(accepted.value?receipt.value?.lines:undefined)
 if(sent){
   const posted=Object.fromEntries(sent.map(l=>[l.package_line_id,l.quantity]))
   counts.value=Object.fromEntries(lines.value.map(l=>[l.package_line_id,posted[l.package_line_id]??0]))
   return
 }
 if(preserve&&Object.keys(counts.value).length){
   // A refreshed quota is not an operator instruction to change the application.
   for(const l of lines.value)counts.value[l.package_line_id]??=0
   return
 }
 const first=lines.value.find(l=>l.available>0)
 counts.value=Object.fromEntries(lines.value.map(l=>[l.package_line_id,l===first?1:0]))
}
function resetForm(){
 kind.value='RETURN_REFUND';reason.value='QUANTITY';tracking.value='';hours.value=24
 receipt.value=undefined;error.value=''
 resetCounts()
}
watch(order,resetForm,{flush:'sync'})
watch(receipt,value=>{if(value)emit('refresh',value.id)})
let locating=!!props.focusOrder||!!previous
watch(()=>props.index.lines,()=>{
 if(locating&&choices.value.includes(order.value))locating=false
 if(!locating&&!pending.value&&!receipt.value&&!Object.keys(counts.value).length&&!choices.value.includes(order.value)&&choices.value.length)order.value=choices.value[0]
 resetCounts(true)
},{immediate:true})
async function seed(){
 if(locked.value)return
 busy.value=true;error.value=''
 try{
  const data=JSON.parse(JSON.stringify(props.lab.sample))
  if(choices.value.includes('O-2601')){
    const code=crypto.randomUUID().slice(0,8).toUpperCase()
    data.order_id='O-'+code;data.external_order_no='EXT-'+code;data.event_id=crypto.randomUUID()
    const parcel=data.packages[0]
    parcel.package_id='P-'+code;parcel.tracking_no='OUT-'+code;parcel.lines[0].package_line_id='L-'+code
  }
  await request('/v1/orders/events',props.lab.auth.source,data)
  locating=false;order.value=data.order_id;resetForm()
  tracking.value=data.order_id==='O-2601'?'IN-9016':'IN-'+data.order_id.slice(2)
  emit('refresh')
 }catch(e){error.value=explain(e)}finally{busy.value=false}
}
async function submit(){
 if(busy.value||props.loading||accepted.value||issue.value&&!pending.value)return
 error.value='';receipt.value=undefined;busy.value=true
 let posting=false
 try{
   if(!pending.value){
     const sid=crypto.randomUUID(),id='R-'+sid.slice(0,12).toUpperCase()
     const now=Date.now(),refund=kind.value==='REFUND_ONLY'
     pending.value={id,key:crypto.randomUUID(),order:order.value,refund,hours:hours.value,body:{
       return_id:id,external_return_no:'EXT-'+sid,shop_id:'SHOP-A',order_id:order.value,platform:'DEMO',
       event_id:crypto.randomUUID(),occurred_at:new Date(now).toISOString(),
       deadline_at:hours.value?new Date(now+hours.value*3600000).toISOString():null,
       kind:kind.value,reason_code:reason.value,expected_tracking:refund?[]:codes.value,lines:requested.value
     }}
   }else{
     const job=pending.value
     const latest:Index=await request('/workbench/cases',props.lab.auth.reviewer)
     const existing=latest.rows.find(r=>r.return_id===job.id)
     if(existing){
       if(existing.order_id!==job.order||existing.kind!==job.body.kind||existing.reason_code!==job.body.reason_code)
         throw Error('受理结果与原申请不一致，请联系主管核对。')
       receipt.value={id:job.id,refund:job.refund,order:job.order,lines:job.body.lines}
       pending.value=undefined
       return
     }
   }
   const job=pending.value
   posting=true
   const result=await request('/v1/returns',props.lab.auth.source,job.body,job.key)
   if(result.return_id!==job.id)throw Error('受理回执与申请不一致，请核查案件列表。')
   receipt.value={id:job.id,refund:job.refund,order:job.order,lines:job.body.lines}
   pending.value=undefined
 }catch(e){
   error.value=e instanceof TypeError?'连接中断，尚未确认受理结果。':explain(e)
   if(posting&&/HTTP (400|403|409|422)/.test(error.value))pending.value=undefined
 }finally{busy.value=false}
}
</script>
<template>
<div class="intake">
 <div class="receipt" v-if="receipt&&accepted" role="status" data-testid="case-created">
  <div><b>已受理 · {{receipt.id}}</b>
    <p>{{receipt.order}}　{{receipt.refund?'仅退款无需收件，转到案件列表核对申请材料。':'待退件到仓后，在退货工作台扫描登记的退件号。'}}</p></div>
  <button class="solid" @click="emit('show',receipt.id)">查看此案</button>
  <button v-if="lines.some(l=>l.available>0)" data-testid="case-another" :disabled="locked" @click="resetForm">同单另行申请</button>
 </div>
 <div class="warning" v-if="error||pending" role="alert">{{error}}
   <p v-if="pending">订单 {{pending.order}} 的申请仍待核对。请先查回原申请，勿刷新页面或重复受理。</p>
   <button v-if="pending" data-testid="case-recover" :disabled="busy||loading" @click="submit">按原请求查回 {{pending.id}}</button>
 </div>
 <section>
  <div class="line"><h2>核对原订单</h2><button :disabled="locked" @click="emit('refresh')">刷新余量</button></div>
  <template v-if="choices.length">
   <p v-if="!choices.includes(order)" role="alert" class="warning">交接订单未找到，请核对单号或重新选择。</p>
   <label class="field">原订单号<select v-model="order" :disabled="locked"><option v-for="o in choices" :key="o">{{o}}</option></select></label>
   <div v-for="l in lines" class="quota" :key="l.package_line_id">
    <div><b>{{l.package_id}} · {{l.sku_id}}</b>
     <p>订购 {{l.qty}}　占用 {{l.reserved}}　履约 {{l.consumed}}</p>
     <strong>可退 {{l.available}} {{l.unit==='BOX'?'盒':l.unit}}</strong>
    </div>
    <label>{{accepted?'已受理数量':'本次申请'}}<input v-model.number="counts[l.package_line_id]" required type="number" :min="0" :max="accepted?undefined:l.available" step="1" :disabled="locked||accepted||(!l.available&&counts[l.package_line_id]===0)" :aria-label="l.package_line_id+' 申请数量'"></label>
   </div>
   <p>同一订单可同时选多行。不涉及的商品填 0，已占用或已履约的数量不能重复申请。</p>
  </template>
  <div v-else class="vacant"><b>还没有可受理的订单</b><p>可先在发货工作台登记包裹，或在此导入模拟订单 O-2601，随后补齐发货凭证。</p></div>
  <button class="seed" :class="{solid:!choices.length}" data-testid="case-seed" :disabled="locked" @click="seed">{{choices.includes('O-2601')?'另建模拟订单':'导入模拟首单'}}</button>
 </section>
 <section>
  <h2>登记售后申请</h2>
  <p v-if="accepted">{{lines.some(l=>l.available>0)?'本次申请已登记。如确需新增申请，请先核对余量，再选择「同单另行申请」。':'本次申请已登记，当前订单暂无可退余量。'}}</p>
  <template v-else>
  <div class="switch" aria-label="申请类型">
    <button v-for="k in ['RETURN_REFUND','REFUND_ONLY']" :key="k" :disabled="locked" :aria-pressed="k===kind" @click="kind=k">{{name(k)}}</button>
  </div>
  <label class="field">申请原因<select v-model="reason" :disabled="locked"><option v-for="r in ['QUANTITY','WEIGHT','QUALITY','DAMAGE','OTHER']" :value="r" :key="r">{{name(r)}}</option></select></label>
  <label class="field" v-if="kind==='RETURN_REFUND'">退件号<input aria-label="退件号" v-model.trim="tracking" :disabled="locked" placeholder="多个号码用逗号分隔"></label>
  <p v-else data-testid="case-refund">仅退款不登记退件号，无需拆箱或复称。</p>
  <p v-if="kind==='RETURN_REFUND'">可用逗号分隔多个号码。请检查是否有空号或重复号码。</p>
  <label class="field">模拟处理期限<select v-model="hours" :disabled="locked"><option :value="1">1 小时内</option><option :value="24">24 小时内</option><option :value="48">48 小时内</option><option :value="0">未知，创建核实待办</option></select></label>
  <p v-if="!locked&&issue" class="warning" role="status" data-testid="case-intake-issue">{{issue}}</p>
  <button data-testid="case-open" class="solid commit" :disabled="locked||!!issue" @click="submit">受理申请</button>
  <p>由模拟订单来源提交，受理后占用可退数量。刷新页面或退出登录不会释放占用。</p>
  </template>
 </section>
</div>
</template>
<style scoped>
.intake{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:20px}
.receipt,.warning{grid-column:1/-1}
.line,.quota,.receipt{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px}
.receipt{padding:18px 20px;background:#e4f5ec;color:#07564e;border-left:4px solid #076b62;border-radius:6px}
.quota{padding:18px 0;border-bottom:1px solid #d9e3e7}
.quota strong{display:block;margin-top:2px;color:#06685f}
.quota input{width:72px}
.field,.quota label{display:grid;gap:5px;font-size:14px;color:#405d70}
.field{margin-top:16px}
.field select,.field input{width:100%}
.commit,.seed,.switch{margin-top:20px}
.commit{width:100%}
.switch{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px}
.switch [aria-pressed=true]{color:#065e56;font-weight:700;border-color:#076b62;background:#e5f4ed}
.vacant{margin:22px 0 0;padding:22px;background:#f5f8f9;border-radius:8px}
@media(max-width:790px){.intake{grid-template-columns:minmax(0,1fr);gap:14px}}
</style>
