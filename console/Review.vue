<script setup lang="ts">
import {ref,onMounted,onUnmounted,computed} from 'vue'
import {request,type Lab} from './session'
type Row={return_id:string,version:number,status:string,deadline_at:string|null,next_action:string}
type Asset={asset_id:string,asset_version:string,role:string,available:boolean}
type Item={evidence_id:string,assets:Asset[],missing:string[],weight_version:number|null,gross_g:number|null,net_g:number|null,packaging_g:number|null,ice_g:number|null,other_tare_g:number|null}
type Detail={case_version:number,items:Item[],expected_tracking_masked:string[],pending:{task_id:string,owner_id:string,due_at:string}[]}
type Job={export_id:string,version:number,status:string,blocking_reasons:string[],expires_at:string|null}
const rows=ref<Row[]>([]),role=ref('lead'),selected=ref(''),detail=ref<Detail>(),topic=ref('核对称量范围与缺失材料'),job=ref<Job>(),preview=ref(''),live=ref('连接中'),warn=ref(''),attention=ref(false),working=ref(false)
const reason=ref(''),recipient=ref('内部复核组'),status=ref(''),decision=ref(''),score=ref<number>(),changed=ref(false)
const closed=computed(()=>['CANCELLED','CLOSED'].includes(rows.value.find(r=>r.return_id===selected.value)?.status||''))
const mode=computed(()=>role.value==='lead')
const codes:Record<string,string>={READY:'可内部下载',QUEUED:'排队中',BUILDING:'正在生成',PREVIEW_ONLY:'仅供内部预览',BLOCKED:'已阻止',REVOKED:'已撤回',FAILED:'生成失败',EXPIRED:'已过期',MISSING_MEDIA:'影像缺件',PLATFORM_NOT_VERIFIED:'平台要求未核实',SCOPE:'退货范围待核',UNVERIFIED:'未核验',NEED_INFO:'待补证',FROZEN:'争议冻结',RETURN_OPEN:'缺开箱画面',WEIGHT_REVIEW:'称重待核实',GAPS:'录制有缺口',MAPPING:'待核归属',MULTIPLE:'多箱待逐件核对',WEIGHT:'称量待核',CLOCK:'时钟待核'}
const gram=(v:number|null)=>v===null?'待补称':v.toLocaleString()+' g'
let evaluationId:string|null=null
let epoch=0,tail='',polling=false,stopped=false,timer:number
let seen=new Set<string>()
async function api(path:string,body?:object,user=role.value){
 const s:Lab=await request('/lab/state')
 return request('/v1/'+path,s.auth[user],body)
}
function clearFiles(){
 if(preview.value)URL.revokeObjectURL(preview.value)
 preview.value='';job.value=undefined
}
function clear(){
 ++epoch;tail='';seen.clear();rows.value=[];detail.value=undefined;selected.value='';reason.value='';recipient.value='内部复核组';attention.value=false;changed.value=false;clearFiles();warn.value='';status.value='';decision.value='';score.value=undefined
}
async function inspect(id:string,keep=false){
 const seq=epoch
 const old=detail.value?.case_version
 if(!keep){reason.value='';clearFiles();detail.value=undefined;attention.value=false;changed.value=false}
 selected.value=id
 if(!id)return
 const u='returns/'+encodeURIComponent(id)
 const [item,full]=await Promise.all([api(u+'/materials'),api(u)])
 if(seq!==epoch||id!==selected.value)return
 if(item.case_version!==full.version)throw Error('版本已变化，请重新选择案件')
 if(keep&&old!==undefined&&(old!==item.case_version||evaluationId!==(full.latest_eval?.eval_id??null))){clearFiles();attention.value=!!reason.value;changed.value=true}
 evaluationId=full.latest_eval?.eval_id??null
 detail.value=item;score.value=full.latest_eval?.final_risk_score;decision.value=full.latest_eval?.decision||''
}
async function snapshot(){
 const seq=epoch
 const index=new Map<string,Row>()
 let cursor='',water=''
 do{
   const p=await api('returns?limit=25'+(cursor?'&cursor='+encodeURIComponent(cursor):''))
   if(seq!==epoch)return
   for(const row of p.items)index.set(row.return_id,row)
   cursor=p.next_cursor;water=p.resume_cursor
 }while(cursor)
 rows.value=Array.from(index.values())
 const first=rows.value.find(r=>!['CANCELLED','CLOSED'].includes(r.status))||rows.value[0]
 const id=index.has(selected.value)?selected.value:first?.return_id||''
 await inspect(id,id===selected.value&&!!id)
 if(seq===epoch){tail=water;live.value='实时同步正常'}
}
async function update(){
 if(stopped||working.value||polling)return
 polling=true
 const seq=epoch
 try{
  if(!tail){await snapshot();return}
  // Commit event IDs only after the corresponding queue and detail reload succeeds.
  const received=new Set<string>()
  let cursor=tail
  do{
    const p=await api('events?limit=50&cursor='+encodeURIComponent(cursor))
    if(seq!==epoch)return
    for(const e of p.items)if(!seen.has(e.event_id))received.add(e.event_id)
    cursor=p.resume_cursor
    if(!p.next_cursor)break
  }while(true)
  if(received.size)await snapshot()
  else tail=cursor
  if(seq!==epoch)return
  for(const id of received)seen.add(id)
  if(seen.size>1024)seen=new Set([...seen].slice(-512))
  if(job.value&& !['REVOKED','EXPIRED','BLOCKED','FAILED'].includes(job.value.status)){
   const id=job.value.export_id
   const next=await api('exports/'+id)
   if(seq===epoch&&id===job.value?.export_id){
    job.value=next
    if(['REVOKED','EXPIRED'].includes(next.status)&&preview.value){URL.revokeObjectURL(preview.value);preview.value=''}
   }
  }
  live.value='实时同步正常'
 }catch(err){
   if(seq!==epoch)return
   const message=(err as Error).message
   if(/HTTP (401|403|404)/.test(message)){clear();live.value='无权访问，已清空内容'}
   else if(message.includes('410')){clearFiles();detail.value=undefined;rows.value=[];attention.value=!!reason.value;changed.value=attention.value;tail='';live.value='正在重新获取完整队列'}
   else live.value='连接中断，保留草稿并等待重连'
 }finally{polling=false}
}
async function act(fn:()=>Promise<void>){
 if(working.value)return
 working.value=true;warn.value='';status.value=''
 try{await fn()}catch(err){
   const text=(err as Error).message
   if(text.includes('409')){attention.value=true;changed.value=true;tail=''}
   if(/HTTP (401|403|404)/.test(text))clear()
   warn.value=text
 }finally{working.value=false}
}
async function changeRole(r:string){clear();role.value=r;await snapshot()}
async function submit(){
 await api('returns/'+encodeURIComponent(selected.value)+'/reviews',{action:'REQUEST_INFO',reason:reason.value,case_version:detail.value!.case_version,eval_id:evaluationId,evidence_ids:detail.value!.items.map(i=>i.evidence_id)})
 reason.value='';await snapshot();status.value='已请求补证'
}
async function create(){
 clearFiles()
 job.value=await api('exports',{return_id:selected.value,case_version:detail.value!.case_version,purpose:'INTERNAL',platform:'GENERIC',template_version:'DEMO-PREVIEW-1',dispute:topic.value,evidence_ids:detail.value!.items.map(m=>m.evidence_id),redaction_version:'DEMO-1',approval_id:null})
}
async function file(path:string,name:string){
 const s:Lab=await request('/lab/state')
 const response=await fetch('/v1/'+path,{headers:s.auth[role.value],cache:'no-store'})
 if(!response.ok)throw Error('读取被拒绝 · HTTP '+response.status)
 const url=URL.createObjectURL(await response.blob())
 if(stopped){URL.revokeObjectURL(url);return}
 if(preview.value)URL.revokeObjectURL(preview.value)
 preview.value=url
 const a=document.createElement('a');a.href=url;a.download=name;a.click()
 status.value='已读取 '+name+'，保存的文件请妥善保管。'
}
async function view(m:Item,a:Asset){
 const g=await api('returns/'+encodeURIComponent(selected.value)+'/view-grants',{case_version:detail.value!.case_version,evidence_id:m.evidence_id,asset_id:a.asset_id,asset_version:a.asset_version,purpose:'REVIEW'})
 await file('downloads/'+g.grant_id,'原件-'+a.role+'-'+a.asset_id.slice(-6)+({VIDEO:'.ts',TRACE:'.json'}[a.role]||'.jpg'))
}
async function download(){
 const j=job.value!
 const grant=await api('exports/'+j.export_id+'/grants',{export_version:j.version,purpose:'INTERNAL',recipient_ref:recipient.value,reason:reason.value})
 await file('downloads/'+grant.grant_id,'内部核对材料.zip')
}
async function revoke(){
 const j=job.value!
 job.value=await api('exports/'+j.export_id+'/revocations',{export_version:j.version,reason:reason.value})
 if(preview.value)URL.revokeObjectURL(preview.value)
 preview.value=''
}
onMounted(()=>{void update();timer=window.setInterval(update,1800)})
onUnmounted(()=>{stopped=true;clearInterval(timer);clear()})
</script>
<template>
<section class="review">
<div class="line"><h2>按时限复核</h2><small role="status">{{live}}</small></div>
<div class="actions"><button v-for="r in ['lead','reviewer','reviewerB']" :key="r" :disabled="working" :class="{solid:r===role}" @click="act(()=>changeRole(r))">{{r==='lead'?'主管 · A 店':r==='reviewer'?'审核员 · A 店':'审核员 · B 店'}}</button>
<button :disabled="working" @click="act(snapshot)">更新列表</button></div>
<p v-if="warn" role="alert" class="warning">{{warn}}</p><p class="notice" v-if="status">{{status}}</p>
<p v-if="!rows.length">当前范围没有可见案件。</p>
<select aria-label="按时限选择案件" v-if="rows.length" :value="selected" :disabled="working" @change="act(()=>inspect(($event.target as HTMLSelectElement).value))">
<option v-for="r in rows" :value="r.return_id" :key="r.return_id">{{r.deadline_at?new Date(r.deadline_at).toLocaleString():'期限待核'}} · {{r.next_action}} · {{r.return_id}}</option></select>
</section>
<template v-if="detail">
<section class="review"><div class="line"><h2>发退材料</h2><small>案件版本 {{detail.case_version}}</small></div>
<p>逆向单号 {{detail.expected_tracking_masked.join('、')||'无预期号码'}}　·　{{score===undefined?'暂无可用评估':score+' 分，'+(decision==='MANUAL_REVIEW'?'人工复核':'请核对处理条件')}}</p>
<p v-if="!detail.items.length">尚无关联材料</p>
<div v-for="m in detail.items" :key="m.evidence_id" class="row">
<b>材料尾号 {{m.evidence_id.slice(-6)}} · 净重 {{gram(m.net_g)}}</b>
<p>毛重 {{gram(m.gross_g)}}　包材 {{gram(m.packaging_g)}}　冰袋 {{gram(m.ice_g)}}　其他 {{gram(m.other_tare_g)}}</p>
<p v-if="m.missing.length" class="bad">{{m.missing.map(k=>codes[k]||k).join('、')}}</p>
<details><summary>授权查看原件 · {{m.assets.length}} 件</summary>
<button v-for="(a,i) in m.assets" :key="a.asset_id" :disabled="working||!a.available" @click="act(()=>view(m,a))">{{i+1}} · {{a.role}} {{a.available?'':'未核验'}}</button></details>
</div>
<p v-for="t in detail.pending" :key="t.task_id">待办　{{t.owner_id}} · {{new Date(t.due_at).toLocaleString()}}</p>
</section>
<section class="review">
<h2>材料核对</h2>
<p v-if="changed" class="warning">案件已更新，请先核对新版本。{{attention?'已保留原草稿，尚未重新提交。':''}}</p>
<label>复核草稿<input v-model="reason" placeholder="填写补证、下载或撤回理由"></label>
<button v-if="attention" @click="attention=false;changed=false">已核对更新，保留草稿</button>
<div class="actions"><button :disabled="working||attention||closed||!reason.trim()" @click="act(submit)">提交补证意见</button></div>
<template v-if="mode">
<label>争点<select v-model="topic"><option>核对称量范围与缺失材料</option><option>封签核对</option><option>货品数量核对</option></select></label>
<button class="solid" :disabled="working||attention||!detail.items.length" @click="act(create)">生成内部材料</button>
<template v-if="job"><p>材料状态　{{codes[job.status]||job.status}}　{{job.blocking_reasons.map(k=>codes[k]||k).join('、')}}</p>
<div class="actions" v-if="['PREVIEW_ONLY','READY'].includes(job.status)">
<button :disabled="working" @click="act(()=>file('exports/'+job!.export_id+'/preview','内部核对单.pdf'))">查看核对单 PDF</button>
<template v-if="job.status==='READY'"><input aria-label="接收方引用" v-model="recipient"><button :disabled="working||!reason.trim()||!recipient.trim()" @click="act(download)">下载内部 ZIP</button></template>
<button :disabled="working||!reason.trim()" @click="act(revoke)">撤回材料</button></div></template>
<p>演示环境关闭正式提交。已保存的文件无法远程收回。</p>
</template>
</section>
</template></template>
<style scoped>.review{overflow-wrap:anywhere}.review input,.review select{display:block;width:100%;min-width:0;max-width:100%;box-sizing:border-box;padding:10px;margin:10px 0 14px;font:inherit;color:#19394b;background:white;border-radius:7px;border:1px solid #c6d2d9}.review details button{margin:4px}</style>
