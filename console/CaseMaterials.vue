<script setup lang="ts">
import {can,client,secure} from './identity'
import {ref,onUnmounted} from 'vue'
import {type Lab,request} from './session'
import {type Detail,type Asset,type Material,gram,explain,name,path} from './caseDesk'
const props=defineProps<{lab:Lab,item:Detail,risk:boolean,locked:boolean}>()
const emit=defineEmits<{busy:[value:boolean]}>()
type Export={export_id:string,version:number,status:string,blocking_reasons:string[]}
const busy=ref(false),error=ref(''),notice=ref(''),job=ref<Export>()
const reason=ref(''),recipient=ref('内部复核组'),topic=ref('核对称量范围与缺失材料')
const role=()=>props.lab.auth[props.risk?'inspector':'reviewer']
const assetLabels:Record<string,string>={RETURN_OPEN:'开箱画面',FRAME:'定格图',SEAL:'封签',VIDEO:'录像',TRACE:'称量轨迹'}
const states:Record<string,string>={READY:'可内部下载',QUEUED:'排队中',BUILDING:'正在生成',PREVIEW_ONLY:'仅供预览',BLOCKED:'已阻止',REVOKED:'已撤回',FAILED:'生成失败',EXPIRED:'已过期'}
let live=true,url=''
onUnmounted(()=>{live=false;if(url)URL.revokeObjectURL(url);if(busy.value)emit('busy',false)})
async function run(fn:()=>Promise<void>){
 if(busy.value||props.locked)return
 busy.value=true;emit('busy',true);error.value='';notice.value=''
 try{await fn()}catch(e){error.value=explain(e)}
 finally{busy.value=false;if(live)emit('busy',false)}
}
async function save(id:string,title:string,headers:Record<string,string>){
 if(!live)return
 const response=await fetch('/v1/downloads/'+id,{headers:{...headers,...client()},cache:'no-store'})
 if(!response.ok)throw Error('读取被拒绝 · HTTP '+response.status)
 const data=await response.blob()
 if(!live)return
 if(url)URL.revokeObjectURL(url)
 url=URL.createObjectURL(data)
 const a=document.createElement('a');a.href=url;a.download=title;a.click()
 notice.value='已读取 '+title+'，请妥善保管本地副本。'
}
async function view(m:Material,a:Asset){
 const auth=role()
 const grant=await request(path(props.item.return_id)+'/view-grants',auth,{case_version:props.item.version,evidence_id:m.evidence_id,asset_id:a.asset_id,asset_version:a.asset_version,purpose:'REVIEW'})
 await save(grant.grant_id,'原件-'+a.role+'-'+a.asset_id.slice(-6)+({VIDEO:'.ts',TRACE:'.json'}[a.role]||'.jpg'),auth)
}
async function build(){
 job.value=await request('/v1/exports',props.lab.auth.lead,{return_id:props.item.return_id,case_version:props.item.version,purpose:'INTERNAL',platform:'GENERIC',template_version:'DEMO-PREVIEW-1',dispute:topic.value.trim(),evidence_ids:props.item.materials.items.map(m=>m.evidence_id),redaction_version:'DEMO-1',approval_id:null})
}
async function act(action:string){
 const j=job.value!,base='/v1/exports/'+j.export_id,auth=props.lab.auth.lead
 const body={export_version:j.version,reason:reason.value.trim()}
 if(action==='get')job.value=await request(base,auth)
 if(action==='revoke')job.value=await request(base+'/revocations',auth,body)
 if(action==='save'){
   const g=await request(base+'/grants',auth,{...body,purpose:'INTERNAL',recipient_ref:recipient.value.trim()})
   await save(g.grant_id,'内部核对材料.zip',auth)
 }
}
</script>
<template>
<section data-testid="case-materials">
 <h2>原件与称量记录 · {{item.materials.items.length}}</h2>
 <p v-if="!item.materials.items.length">尚无关联原件，请核对封存签收和包裹归属。</p>
 <div v-for="m in item.materials.items" :key="m.evidence_id" class="row">
   <b>{{m.purpose==='SHIPMENT'?'发货':'退货'}}</b><code>{{m.evidence_id}}</code>
   <div class="weights"><span>毛重 <strong>{{gram(m.gross_g)}}</strong></span><span>净重 <strong>{{gram(m.net_g)}}</strong></span></div>
   <p>包装 {{gram(m.packaging_g)}}　冰袋 {{gram(m.ice_g)}}　其他皮重 {{gram(m.other_tare_g)}}</p>
   <p v-if="m.missing.length" class="warning">待核对　{{m.missing.map(name).join('、')}}</p>
   <p v-if="!can('originals')">查看原件需另行授权。</p>
   <div v-else class="files">
    <button v-for="(a,i) in m.assets" :key="a.asset_id" :disabled="locked||busy||!a.available" data-testid="case-file" @click="run(()=>view(m,a))">{{a.available?'读取':'缺件'}} {{assetLabels[a.role]||name(a.role)}} {{i+1}}</button>
   </div>
 </div>
 <details v-if="can('approve')&&(secure||!risk)&&item.materials.items.length" data-testid="case-export">
   <summary>内部核对材料 · 主管</summary>
   <p>仅供内部复核。撤回后不能再次领用，已保存的副本仍须单独处置。</p>
   <label>争议事项<input v-model="topic" maxlength="180"></label>
   <button :disabled="locked||busy||!topic.trim()||!!job&&!['FAILED','BLOCKED','EXPIRED','REVOKED'].includes(job.status)" @click="run(build)">生成内部材料</button>
   <template v-if="job">
    <p data-testid="case-export-state">{{states[job.status]||job.status}}　{{job.blocking_reasons.map(name).join('、')}}</p>
    <label>领用人<input v-model="recipient" maxlength="80"></label><label>操作理由<input v-model="reason" maxlength="180"></label>
    <div class="files">
     <button :disabled="locked||busy" @click="run(()=>act('get'))">刷新材料状态</button>
     <button :disabled="locked||busy||job.status!=='READY'||!reason.trim()||!recipient.trim()" @click="run(()=>act('save'))">领用内部材料</button>
     <button :disabled="locked||busy||!reason.trim()||['EXPIRED','REVOKED'].includes(job.status)" @click="run(()=>act('revoke'))">撤回材料</button>
    </div>
   </template>
 </details>
 <p v-if="error" role="alert" class="warning">{{error}}</p>
 <p v-if="notice" class="notice" role="status">{{notice}}</p>
</section>
</template>
<style scoped>
.weights,.files{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.weights strong{font-size:18px}.files button{padding:6px 10px;font-size:13px}
label{margin:12px 0;flex-wrap:wrap}
</style>
