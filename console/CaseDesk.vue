<script setup lang="ts">
import {secure,can} from './identity'
import {computed,onMounted,onUnmounted,ref,watch} from 'vue'
import {go} from './workbench'
import {request,type Lab} from './session'
import {closed,explain,local,name,reviewState,type Detail,type Index} from './caseDesk'
import CaseIntake from './CaseIntake.vue'
import CaseReview from './CaseReview.vue'
import Appeal from './Appeal.vue'
import Assist from './Assist.vue'

const props=defineProps<{lab:Lab,desk:'service'|'risk',panel:string,focusId?:string}>()
const emit=defineEmits<{panel:[id:string],focusCase:[id:string]}>()
const index=ref<Index>({lines:[],rows:[],as_of:''})
const orderFocus=ref(props.panel==='intake'?props.focusId:undefined)
const selected=ref(props.panel==='intake'?'':props.focusId||''), detail=ref<Detail>()
const risk=computed(()=>props.desk==='risk')
const queue=computed(()=>risk.value?'triage':'docket')
const alternate=computed(()=>risk.value?'assist':'appeal')
const search=ref(''), filter=ref('all'), error=ref(''), loading=ref(false), writing=ref(false)
const active=computed(()=>props.panel===queue.value||props.panel==='intake')
const busy=computed(()=>loading.value||writing.value)
const changed=ref(false)
let epoch=0, timer=0, stopped=false
const needle=computed(()=>search.value.toLowerCase().trim())
const rows=computed(()=>index.value.rows.filter(r=>{
 const f=filter.value
 if(f==='todo'&&!r.pending)return false
 if(f==='open'&&closed(r.status))return false
 if(f==='review'&&r.decision!=='MANUAL_REVIEW')return false
 if(f==='hit'&&(!r.score||r.score<=0))return false
 if(f==='due'&&(closed(r.status)||r.deadline_at&&Date.parse(r.deadline_at)-Date.parse(index.value.as_of)>=7200000))return false
 if(!['all','open','review','hit','due','todo'].includes(f)&&r.status!==f)return false
 return !needle.value||[r.order_id,r.return_id,name(r.kind),name(r.reason_code)].some(v=>v.toLowerCase().includes(needle.value))
}))
const shown=computed(()=>rows.value.some(r=>r.return_id===selected.value))
const auth=computed(()=>props.lab.auth[risk.value?'inspector':'reviewer'])
function clearFilters(){search.value='';filter.value='all'}
async function refresh(id?:string,quiet=false){
 if(stopped||writing.value||!active.value)return
 const ticket=++epoch
 if(id){selected.value=id;clearFilters()}
 if(!quiet)loading.value=true
 try{
  const fresh:Index=await request('/workbench/cases',auth.value)
  if(ticket!==epoch)return
  index.value=fresh
  if(props.panel==='intake'){error.value='';return}
  if(!selected.value)selected.value=fresh.rows[0]?.return_id||''
  if(!selected.value){error.value='';return}
  if(!fresh.rows.some(r=>r.return_id===selected.value)){
    detail.value=undefined;throw Error('所选案件已不可见，请重新选案。')
  }
  const next:Detail=await request('/workbench/cases/'+encodeURIComponent(selected.value),auth.value)
  if(ticket!==epoch)return
  if(next.return_id!==selected.value||next.latest_eval&&next.latest_eval.is_shadow_mode!==false)throw Error('案件或评估来源不一致，请重新选案。')
  const old=detail.value
  if(old?.return_id===next.return_id&&!id&&reviewState(old)!==reviewState(next))changed.value=true
  if(id||old?.return_id!==next.return_id)changed.value=false
  error.value='';detail.value=next
 }catch(e){
  if(ticket!==epoch)return
  const msg=explain(e)
  if(/HTTP (401|403|404|503)/.test(msg)){detail.value=undefined;index.value={lines:[],rows:[],as_of:''}}
  error.value=msg
 }finally{if(ticket===epoch)loading.value=false}
}
function choose(id:string){
 if(busy.value)return
 selected.value=id;detail.value=undefined;changed.value=false;void refresh()
}
function show(id:string){
 orderFocus.value=undefined;selected.value=id;detail.value=undefined;clearFilters()
 emit('panel',queue.value)
}
function block(value:boolean){
 writing.value=value
 if(value){epoch++;loading.value=false}
}
function applied(conflict:boolean){
 block(false);changed.value=conflict
 void refresh(conflict?undefined:selected.value)
}
watch(()=>props.focusId,(id)=>{
 if(props.panel==='intake'){orderFocus.value=id;return}
 if(!id||id===selected.value)return
 clearFilters();selected.value=id;detail.value=undefined
 if(!writing.value)void refresh()
})
watch([selected,()=>props.panel],()=>{
 if(selected.value&&props.panel!=='intake')emit('focusCase',selected.value)
})
watch(()=>props.panel,()=>{
 epoch++;loading.value=false;writing.value=false;error.value='';changed.value=false
 if(active.value)void refresh()
})
onMounted(()=>{
 void refresh()
 timer=window.setInterval(()=>{
  if(props.panel===queue.value&&!busy.value&&!document.hidden)void refresh(undefined,true)
 },7500)
})
onUnmounted(()=>{stopped=true;epoch++;clearInterval(timer)})
</script>

<template>
<div class="cases">
 <p v-if="error" class="warning" role="alert">{{error}} <button :disabled="busy" @click="refresh()">重试</button></p>
 <CaseIntake v-if="panel==='intake'" :key="orderFocus" :focus-order="orderFocus" :index="index" :lab="lab" :loading="busy||!!error" @refresh="refresh" @show="show"/>
 <template v-else-if="panel===alternate">
  <div class="back">
   <button @click="emit('panel',queue)">{{risk?'返回风险复核':'返回案件列表'}}</button>
   <b v-if="selected">当前案件　{{selected}}</b>
   <span v-else>{{risk?'请先在风险复核中选案。':'未指定案件，可选择演示样例或本机案件。'}}</span>
  </div>
  <div class="support" v-if="risk&&selected"><p><span v-if="!secure">图像与关系查询使用模拟主管权限。</span>请核对原图和依据，共享地址本身不能作为认定结论。</p><Assist :lab="lab" :focus-id="selected" :key="selected"/></div>
  <div class="support" v-else-if="!risk"><Appeal :focus-id="selected" :key="selected"/></div>
 </template>
 <div class="docket" v-else-if="panel===queue">
  <section class="finder">
   <div class="line"><h2>{{risk?'待核线索':'售后案件'}} <small>{{rows.length}} / {{index.rows.length}}</small></h2><button :disabled="busy" @click="refresh()">刷新</button></div>
   <input aria-label="搜索案件" v-model="search" type="search" placeholder="订单号、案件号或原因" :disabled="writing">
   <select v-model="filter" aria-label="筛选案件" :disabled="writing">
    <option value="all">全部状态</option><option value="open">未办结</option><option value="due">缺期限或将在 2 小时内到期</option><option value="todo">有未结待办</option>
    <template v-if="risk"><option value="review">需人工复核</option><option value="hit">有规则加分</option></template>
    <option v-for="s in ['WAIT_RETURN','NEED_INFO','IN_REVIEW','DECIDED','CLOSED','CANCELLED']" :value="s" :key="s">{{name(s)}}</option>
   </select>
   <div class="list">
    <button v-for="r in rows" :key="r.return_id" :disabled="busy" :aria-pressed="selected===r.return_id" @click="choose(r.return_id)" data-testid="case-row">
     <span><b>{{r.order_id}}</b><strong>{{name(r.status)}}</strong></span>
     <code>{{r.return_id}}</code>
     <span>{{name(r.kind)}} · {{name(r.reason_code)}}</span>
     <span v-if="risk">{{r.score===null?'暂无评估':r.score+' 分 · '+name(r.decision||'')}}</span>
     <em v-if="!closed(r.status)">{{r.next_action}}</em>
     <span>{{local(r.deadline_at)}} <b v-if="r.pending">待办 {{r.pending}}</b></span>
    </button>
   </div>
   <p v-if="!rows.length&&!loading">{{index.rows.length?'没有匹配的案件。':'尚无可见案件。'}}</p>
   <p v-if="index.as_of" class="sync">同步于 {{local(index.as_of)}}（北京时间）</p>
  </section>
  <div v-if="detail&&detail.return_id===selected&&shown" class="details">
    <CaseReview :key="detail.return_id" :lab="lab" :risk="risk" :item="detail" :changed="changed" :locked="loading||!!error"
      @busy="block" @applied="applied" @ack="changed=false" @open="emit('panel',alternate)"/>
  </div>
  <section v-else class="blank">
   <h2>{{loading?'正在核对案件…':rows.length?'请在列表中选择案件':index.rows.length?'未找到匹配项':'还没有售后申请'}}</h2>
   <p v-if="!index.rows.length">请在售后受理中先登记模拟申请。退货退款可继续交给退货岗扫码收件，仅退款直接进入人工复核。</p>
   <button v-if="index.rows.length&&(search||filter!=='all')" @click="clearFilters">清除筛选</button>
   <button v-if="can('service')&&risk&&!index.rows.length&&!loading&&!error" class="solid" @click="go('service','intake')">前往售后受理</button>
   <button v-if="!risk&&!index.rows.length&&!loading" class="solid" @click="emit('panel','intake')">登记申请</button>
  </section>
 </div>
</div>
</template>

<style scoped>
.cases,.support,.details{display:grid;gap:16px;min-width:0;grid-template-columns:minmax(0,1fr);overflow-wrap:anywhere}
.cases :deep(section){min-width:0}
.cases :deep(.line){flex-wrap:wrap}
.cases :deep(input:not([type=checkbox]):not([type=radio]):not([type=file])),.cases :deep(select),.cases :deep(textarea){min-width:0;max-width:100%;font:inherit;min-height:42px;border:1px solid #b9cbd3;border-radius:6px;padding:8px 10px;background:white;color:#192f40}
.cases :deep(select:focus-visible),.cases :deep(textarea:focus-visible){outline:3px solid #dd963b;outline-offset:2px}
.back{display:flex;align-items:center;flex-wrap:wrap;gap:12px;font-size:14px}
.docket{display:grid;grid-template-columns:minmax(264px,30%) minmax(0,1fr);gap:18px;align-items:start}
.finder{padding:18px;position:sticky;top:12px}
.finder input,.finder select{display:block;width:100%;margin-top:12px;font-size:14px}
.finder .line button{padding:6px 12px}
.list{margin:12px -6px 0;max-height:55vh;overflow:auto}
.list button{display:grid;width:100%;gap:2px;padding:14px 12px;border:0;border-radius:0;border-bottom:1px solid #e3ebee;border-left:3px solid transparent;text-align:left;line-height:1.6}
.list button[aria-pressed=true]{border-left-color:#076b62;background:#e6f3ee}
.list span{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:4px;color:#486373;font-size:13px}
.list b{color:#15344a}
.list span:first-child{font-size:15px}
.list strong{font-size:13px;color:#076b62}
.list em{font-style:normal;color:#865119;font-size:13px}
.list code{font-size:13px}
.list button:focus-visible{outline-offset:-3px}
.sync{font-size:12px}
.blank{padding:30px}
.blank button{margin-top:14px}
@media(max-width:870px){.docket{grid-template-columns:minmax(0,1fr)}.finder{position:static}.list{max-height:255px}}
@media(max-width:520px){.cases :deep(.support .actions label){flex-wrap:wrap;max-width:100%}.cases :deep(.support input){max-width:100%}}
</style>
