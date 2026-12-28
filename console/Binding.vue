<script setup lang="ts">
import {secure} from './identity'
import {ref,computed,onMounted} from 'vue'
import {request,type Lab} from './session'
type Brief={evidence_id:string,version:number,binding:string,integrity:string,local_ticket_id:string,recorded_at:string,station_id:string,scan_tail:string|null,missing_items:string[]}
type Task={binding_request_id:string,evidence_id:string,applicant_ref:string,version:number,proposed:{to_order_id:string,to_package_id:string,to_return_id:string,reason:string,evidence_version:number},affected_returns:string[],affected_exports:string[]}
type Change={id:string,old:{order_id:string,package_id:string,return_id:string},target:string,status:string,reason:string}
type Hit={package_id:string,return_id:string|null,order_id:string}
type Evidence={version:number,mapping_version:number,return_id:string|null,package_id:string|null}
const actor=ref('lead'),rows=ref<Brief[]>([]),tasks=ref<Task[]>([]),changes=ref<Change[]>([]),selected=ref<Brief>(),detail=ref<Evidence>(),hits=ref<Hit[]>([]),scan=ref('IN-9016'),note=ref(''),decision=ref(''),busy=ref(false),error=ref(''),message=ref(''),unbound=ref(true),frozen=ref<{id:string,eid:string}[]>([])
const labels:Record<string,string>={RETURN_OPEN:'缺少拆箱过程',GAPS:'录制有缺口',FRAME:'关键帧',SEAL:'封签',TRACE:'称量轨迹',VIDEO_TOP:'主路原片',VIDEO_SIDE:'侧路原片',WEIGHT_REVIEW:'重量待复核'}
const hold=computed(()=>frozen.value.find(h=>h.eid===selected.value?.evidence_id))
async function call(path:string,data?:object){
 const lab:Lab=await request('/lab/state')
 return request('/v1/'+path,lab.auth[actor.value],data)
}
async function load(){
 selected.value=undefined;detail.value=undefined;hits.value=[]
 const list=await call('evidence?limit=100'+(unbound.value?'&status=UNBOUND':''))
 rows.value=list.items
 tasks.value=(await call('binding-requests?limit=100')).items
 const desk=await request('/lab/desk?actor='+actor.value)
 frozen.value=desk.frozen;changes.value=desk.reviews
}
async function run(action:()=>Promise<void>){
 if(busy.value)return
 busy.value=true;error.value='';message.value=''
 try{await action()}catch(e){error.value=(e as Error).message+'。请刷新后再核对，已提交的审批不会被覆盖。'}
 finally{busy.value=false}
}
async function select(row:Brief){
 selected.value=row;detail.value=undefined;hits.value=[];note.value=''
 scan.value=row.station_id==='RC-02'?'IN-9016':'OUT-0081'
 if(row.binding==='BOUND')detail.value=await call('evidence/'+row.evidence_id)
}
async function lookup(){
 hits.value=(await call('parcels/lookup',{purpose:selected.value?.station_id==='RC-02'?'RETURN':'SHIPMENT',scan_value:scan.value,shop_id:null,carrier:null})).candidates
 if(!hits.value.length)message.value='未找到授权范围内的包裹，请核对方向与条码。'
}
async function apply(hit:Hit){
 const row=selected.value!
 await call('evidence/'+row.evidence_id+'/binding-requests',{from_mapping_version:detail.value?.mapping_version??null,evidence_version:row.version,to_order_id:hit.order_id,to_package_id:hit.package_id,to_return_id:hit.return_id??null,reason:note.value})
 message.value='已提交申请，等待另一名主管确认。';await load()
}
async function freeze(){
 const row=selected.value!
 await call('evidence/'+row.evidence_id+'/holds',{action:hold.value?'RELEASE':'HOLD',hold_id:hold.value?.id??null,reason:note.value,expected_version:row.version,review_at:hold.value?null:new Date(Date.now()+86400000).toISOString()})
 message.value=hold.value?'冻结已解除，回收仍须重新申请许可。':'已冻结，24 小时后复查，不自动解冻。';await load()
}
async function resolve(t:Task,approve:boolean){
 const result=await call('binding-requests/'+t.binding_request_id+'/resolution',{request_version:t.version,expected_evidence_version:t.proposed.evidence_version,action:approve?'ACCEPT':'REJECT',reason:decision.value})
 message.value=result.status==='STALE'?'影响范围已变化，需重新申请。':approve?'已更新归属，旧授权已撤销。':'已拒绝申请，归属保持不变。'
 decision.value='';await load()
}
onMounted(()=>run(load))
</script>
<template>
<section class="desk">
<div class="line"><h2>模拟主管</h2><button @click="run(load)" :disabled="busy">刷新申请</button></div>
<div v-if="!secure" class="actions"><button v-for="a in ['lead','both']" :key="a" :class="{solid:a===actor}" :disabled="busy" @click="run(async()=>{actor=a;decision='';await load()})">{{a==='lead'?'主管甲 · A 店':'主管乙 · A / B 店'}}</button></div>
<p v-if="error" class="warning" role="alert">{{error}}</p><p v-if="message" class="notice" role="status">{{message}}</p>
</section>
<section class="desk">
<div class="line"><h2>证据归属</h2><label><input type="checkbox" v-model="unbound" :disabled="busy" @change="run(load)">仅待认领</label></div>
<p v-if="!rows.length">当前没有符合条件的材料。无号件在收货台完成上传后可见。</p>
<div v-for="r in rows" :key="r.evidence_id" class="row">
<div class="line"><b>{{r.local_ticket_id}} · {{r.station_id}}</b><button :disabled="busy" @click="run(()=>select(r))">核对归属</button></div>
<p>{{r.scan_tail?'尾号 '+r.scan_tail:'面单不可读'}} · {{r.recorded_at}} · {{r.binding==='BOUND'?'已绑定':'待确认'}} · 版本 {{r.version}}</p>
<p v-if="r.missing_items.length">缺项 {{r.missing_items.map(k=>labels[k]||k).join(' · ')}}</p>
<template v-if="selected?.evidence_id===r.evidence_id">
<p>当前归属 {{detail?.package_id||'未分配'}} {{detail?.return_id||''}}</p>
<label>处理理由<input v-model="note" placeholder="填写交接依据或冻结原因"></label>
<div class="actions"><button :disabled="busy||!note.trim()" @click="run(freeze)">{{hold?'解除冻结':'冻结原件'}}</button></div>
<form @submit.prevent="run(lookup)"><input aria-label="目标条码" v-model="scan" @input="hits=[]" required><button :disabled="busy">查询目标包裹</button></form>
<div v-for="h in hits" :key="h.package_id+String(h.return_id)" class="row">
<p>{{h.order_id}} / {{h.package_id}} / {{h.return_id||'发货'}}</p>
<button class="solid" :disabled="busy||!note.trim()" @click="run(()=>apply(h))">提交变更申请</button></div>
</template></div>
</section>
<section class="desk"><h2>待审批 · {{tasks.length}}</h2>
<p>审批后，受影响的交接和评估会失效，旧授权将撤销，已外发的副本进入更正待办。</p>
<label v-if="tasks.length">审批理由<input v-model="decision"></label>
<div v-for="t in tasks" class="row" :key="t.binding_request_id">
<b>{{changes.find(c=>c.id===t.binding_request_id)?.old.package_id||'未分配'}} → {{t.proposed.to_order_id}} / {{t.proposed.to_package_id}}</b>
<p>{{t.proposed.reason}}　·　{{t.proposed.to_return_id||'发货'}}</p>
<p>影响案件 {{t.affected_returns.join('、')||'无'}}，导出 {{t.affected_exports.length}} 份</p>
<p v-if="actor===t.applicant_ref" class="warning">申请人不能审批自己的申请。</p>
<div v-else class="actions"><button class="solid" :disabled="busy||!decision.trim()" @click="run(()=>resolve(t,true))">批准变更</button><button :disabled="busy||!decision.trim()" @click="run(()=>resolve(t,false))">驳回申请</button></div>
</div>
<details class="space"><summary>归属变更记录</summary><p v-for="r in changes" :key="r.id">{{r.old.package_id||'未认领'}} → {{r.target}}　{{r.status}}　{{r.reason}}</p></details>
</section>
</template>
<style scoped>.desk{overflow-wrap:anywhere}.desk label,.desk .actions,.desk form{margin-top:12px}.desk .line label{margin:0}.desk input:not([type=checkbox]){min-width:0;width:100%;flex:1}</style>
