<script setup lang="ts">
import {computed,ref,onMounted} from 'vue'
import {type ReturnDesk,type ReturnRow,receiveRequest,floorCase,grams,meaning,localTime,floorError} from './floor'

const props=defineProps<{focusId?:string,evidence?:string}>()
const emit=defineEmits<{(event:'capture',rid:string):void}>()
const rows=ref<ReturnRow[]>([]),data=ref<ReturnDesk>(),busy=ref(false),err=ref(''),msg=ref('')
const rid=ref(props.focusId||''),eid=ref(props.evidence||''),next=ref(''),after=ref('')
const states:Record<string,string>={CLOSED:'已办结',CANCELLED:'已撤销',DECIDED:'已有意见',NEED_INFO:'待补证',IN_REVIEW:'复核中',WAIT_RETURN:'待收件'}
const scopes:Record<string,string>={UNKNOWN:'范围未知',FULL:'整箱',PARTIAL:'部分退回',MIXED:'混装'}
const selected=computed(()=>data.value?.lots.find(lot=>lot.id===eid.value))
const open=(row:ReturnRow)=>['WAIT_RETURN','IN_REVIEW','NEED_INFO'].includes(row.status)
const options=computed(()=>data.value&&!rows.value.some(r=>r.return_id===data.value!.return_id)?[data.value,...rows.value]:rows.value)
const slot=ref(''),batch=ref(''),tracking=ref(''),seal=ref(''),notes=ref(''),extent=ref('UNKNOWN'),revise=ref(false)
type Submission={path:string,key:string,kind:'receipts'|'inspections',payload:object,ticket:string}
const pending=ref<Submission>()
const locked=computed(()=>busy.value||!!pending.value)
function reset(){
 slot.value=selected.value?.custody?.slot||'';batch.value=selected.value?.custody?.hand_off_id||''
 tracking.value='';seal.value='';notes.value='';extent.value='UNKNOWN';revise.value=false
}
async function load(useEvidence=false){
 data.value=undefined
 const result:{items:ReturnRow[],next:string|null}=await receiveRequest('/floor/returns?'+new URLSearchParams({after:after.value}))
 rows.value=result.items;next.value=result.next||''
 if(!rid.value)rid.value=(rows.value.find(open)||rows.value[0])?.return_id||''
 if(useEvidence&&eid.value){
  data.value=await receiveRequest('/floor/returns?'+new URLSearchParams({eid:eid.value})) as ReturnDesk
  rid.value=data.value.return_id
 }else if(rid.value)data.value=await floorCase(rid.value)
 if(!selected.value&&!useEvidence){
  const current=data.value?.lots||[]
  eid.value=(current.find(l=>!l.intake)||current[0])?.id||''
 }
 reset()
}
async function run(fn:()=>Promise<void>){
 if(busy.value)return
 busy.value=true;err.value='';msg.value=''
 try{await fn()}catch(e){err.value=floorError(e)}
 finally{busy.value=false}
}
function choose(cursor:string){
 after.value=cursor;rid.value='';eid.value=''
 void run(load)
}
async function write(kind:'receipts'|'inspections'){
 if(pending.value)return
 const row=data.value!,lot=selected.value!
 const common={case_version:row.version,evidence_id:lot.id}
 const payload=kind==='receipts'?{...common,local_ticket_id:lot.ticket,mapping_version:lot.mapping,
  received_at:new Date().toISOString(),storage_slot:slot.value.trim(),hand_off_id:batch.value.trim()}:
  {...common,intake_id:lot.intake,weight_version:lot.weight,input_version:1+(lot.history[0]?.revision||0),
   asset_ids:lot.assets,observed_tracking:tracking.value.trim()||null,observed_seal:seal.value.trim()||null,
   scope:extent.value,condition_notes:[notes.value.trim()]}
 pending.value={path:'/v1/returns/'+encodeURIComponent(row.return_id)+'/'+kind,key:crypto.randomUUID(),kind,payload,ticket:lot.ticket}
 await send()
}
async function send(){
 const item=pending.value
 if(!item)return
 try{await receiveRequest(item.path,item.payload,item.key)}
 catch(e){
  if(e instanceof Error&&/HTTP 4\d\d\b/.test(e.message))pending.value=undefined
  throw e
 }
 pending.value=undefined
 msg.value=item.kind==='receipts'?'交接已登记。请核对实物并填写检查记录。':'人工检查已保存。请交售后与风控复核。'
 await load()
}
onMounted(()=>run(()=>load(!!props.evidence)))
</script>

<template>
<div class="flow" data-testid="floor-inspect">
 <section class="flow">
  <div class="spread"><h2>退件交接簿</h2>
   <button :disabled="locked" @click="run(load)">刷新退件</button></div>
  <div v-if="pending&&!busy" class="warning flow" role="alert" data-testid="floor-write-uncertain">
   <div>{{pending.ticket}} 的{{pending.kind==='receipts'?'交接':'验货'}}结果尚未确认。请保留实物和当前页面。联网后用原内容查回，若尚未送达将原样补交。</div>
   <button class="solid" data-testid="floor-write-retry" @click="run(send)">按原请求查回</button>
  </div>
  <p v-if="err&&!pending" class="warning" role="alert">{{err}}</p>
  <p v-if="msg" class="notice" role="status">{{msg}}</p>
  <select v-if="options.length" v-model="rid" aria-label="选取退件" :disabled="locked" @change="eid='';run(load)">
   <option v-for="r in options" :key="r.return_id" :value="r.return_id">{{states[r.status]}} · {{r.order_id}} · 尾号 {{r.tails.join(' / ')||'待补'}} · {{r.return_id}}</option>
  </select>
  <p v-else-if="!busy&&!err">尚无退货退款申请。请先由售后受理。仅退款申请无需收件。</p>
  <div v-if="after||next" class="flexline"><button :disabled="locked||!after" @click="choose('')">第一页</button><button :disabled="locked||!next" @click="choose(next)">下一页</button></div>
  <template v-if="data">
   <div>案件 {{data.return_id}} · 版本 {{data.version}}</div>
   <p v-if="!open(data)" class="warning">案件{{states[data.status]}}，请保管实物并交主管确认处置。</p>
   <div v-else-if="!data.lots.length">
    <p>还没有已归属本站的退件材料。请先扫码、封存并核验签收。无号件由风控确认归属。</p>
    <button class="quiet-link" @click="emit('capture',data.return_id)">去收件拆箱</button>
   </div>
   <select v-if="data.lots.length" aria-label="选取交接号" v-model="eid" :disabled="locked" @change="reset();msg='';err=''">
    <option v-for="lot in data.lots" :value="lot.id" :key="lot.id">{{lot.ticket}} · {{lot.history.length?'已验货':lot.intake?'待验货':'待交接'}}</option>
   </select>
  </template>
 </section>
 <section v-if="data&&selected" class="flow" :inert="!!pending">
  <div class="spread"><h2>{{selected.ticket}} · {{selected.history.length?'已验货':selected.intake?'待验货':'待交接'}}</h2><small>{{selected.assets.length}} 件素材 · 重量版本 {{selected.weight}}</small></div>
  <div class="note-box flexline"><span>毛重 {{grams(selected.gross)}}</span><b>商品净重 {{grams(selected.net)}}</b></div>
  <p v-if="selected.missing.length" class="warning">缺项　{{selected.missing.map(meaning).join('、')}}</p>
  <p v-if="!selected.bound||selected.integrity!=='VERIFIED'" class="warning">请先核实归属和签收状态。</p>
  <template v-else-if="open(data)">
   <form v-if="!selected.intake" class="flow" @submit.prevent="run(()=>write('receipts'))">
    <div class="pair">
     <label class="field">保管库位<input v-model="slot" :disabled="busy||!!selected.custody" required></label>
     <label class="field">交接批次<input v-model="batch" :disabled="busy||!!selected.custody" required></label>
    </div>
    <button class="solid" data-testid="floor-receive" :disabled="locked||!slot.trim()||!batch.trim()">确认实物交接</button>
   </form>
   <form v-else-if="!selected.history.length||revise" class="flow" @submit.prevent="run(()=>write('inspections'))">
    <p>按实物填写，无法辨认时留空。单号与封签只记录人工观察。</p>
    <div class="pair">
     <label class="field">实见退件号<input v-model="tracking" :disabled="busy" maxlength="128"></label>
     <label class="field">实见封签<input v-model="seal" :disabled="busy" maxlength="80"></label>
    </div>
    <label class="field">退回范围<select v-model="extent" aria-label="退回范围" :disabled="busy"><option v-for="(text,key) in scopes" :key="key" :value="key">{{text}}</option></select></label>
    <label class="field">检查说明<input v-model="notes" :disabled="busy" required placeholder="请记录数量、外观、包装与复称结果"></label>
    <button class="solid" data-testid="floor-examine" :disabled="locked||!notes.trim()">{{revise?'保存新检查版本':'提交人工检查'}}</button>
   </form>
   <button v-else class="quiet-link" :disabled="busy" @click="msg='';revise=true">追加更正，保留原记录</button>
  </template>
  <div v-for="item in selected.history" :key="item.revision" class="row" data-testid="floor-revision">
   <b>检查版本 {{item.revision}} · {{scopes[item.scope]}}</b>{{localTime(item.at)}}<p>{{item.notes.join('、')}}</p>
  </div>
 </section>
</div>
</template>

<style scoped>
.pair{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}
form{margin:0}
@media(max-width:520px){.pair{grid-template-columns:minmax(0,1fr)}}
</style>
