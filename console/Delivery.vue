<script setup lang="ts">
import {ref,onMounted} from 'vue'
import {request} from './session'
type Item={id:string,ticket:string,station:string,offline:boolean,sealed:string,state:string,transfer:string,digest:string,seal_ms:number,verified:boolean,frozen:boolean,weight:number|null,
  issues:string[],gaps:string[],retry?:string,binding:{package_id:string,return_id:string},parts:{id:string,seq:number,view:string,role:string,source:string,size:number,sha:string}[],
  remote?:{version:number,binding:string,integrity:string,completeness:string,time_proof:string,missing_items:string[]},receipt?:{receipt_id:string,received_at:string,key_id:string,objects:{version_id:string,asset_id:string}[]}}
type Archive={rows:Item[],disk:{action:string,free:number,used_percent:number,backlog_bytes:number,write_bps:number},recoveries:{station:string,reason:string}[]}
const report=ref<Archive>(),pending=ref(''),error=ref(''),tip=ref('')
const mb=(n:number)=>(n/1048576).toFixed(2)+' MiB'
const refresh=async()=>{report.value=await request('/lab/archive')}
async function run(id=''){
  if(pending.value)return
  pending.value=id||'refresh';tip.value='';error.value=''
  try{
    if(id){
      const res=await request('/lab/archive/'+id,undefined,{})
      tip.value=res.state==='VERIFIED'?'本机已核对签名、清单和对象版本。':'核验任务待完成，可稍后重试。'
    }
  }catch(e){error.value=(e as Error).message+'。请保留本地原件，核查联网和重试时间。'}
  finally{try{await refresh()}catch(e){error.value=(e as Error).message}pending.value=''}
}
onMounted(()=>run())
const missingLabels:Record<string,string>={
  RETURN_OPEN:'缺少退件拆箱过程',GAPS:'录制或定格存在缺口',VIDEO_TOP:'缺少主路原片',VIDEO_SIDE:'缺少侧路原片',
  TRACE:'缺少称量轨迹',FRAME:'缺少关键帧',SEAL:'缺少封箱定格',WEIGHT_REVIEW:'重量待复核'
}
const missingText=(code:string)=>missingLabels[code]?missingLabels[code]+'（'+code+'）':code
const mediaLabels:Record<string,string>={top:'主路',side:'侧路',TRACE:'作业轨迹',FRAME:'关键帧',SEAL:'封箱定格',RETURN_OPEN:'退件拆箱'}
function gapText(code:string){
  const [source,range,reason]=code.split(':')
  if(!range)return code
  const [from,to]=range.split('-').map(Number)
  const duration=Math.abs(to-from)
  if(!Number.isFinite(duration))return code
  if(source==='STILL')return '定格与事件相差 '+duration+' ms，超过 200 ms，请复核'
  return (mediaLabels[source]||source)+(reason==='RECONNECT'?'重连':'录制')+'缺口 '+duration+' ms'
}
const names:Record<string,string>={HASHED:'本地已封存',UPLOADING:'上传中',VERIFYING:'等待回读',SIGN_PENDING:'等待签名',VERIFIED:'服务端已签收',QUARANTINED:'已隔离',ABORTED:'已中止',NORMAL:'空间充足',CLEAR_PREVIEW:'清理预览',REQUEST_RELEASE:'待申请回收',STOP:'暂停接单',REGISTERED:'已登记'}
</script>
<template>
<section><div class="line"><h2>传输队列</h2><button :disabled="!!pending" @click="run()">刷新队列</button></div>
<template v-if="report">
<p>{{names[report.disk.action]}}　·　已用 {{report.disk.used_percent}}%　·　可用 {{(report.disk.free/1073741824).toFixed(1)}} GiB　·　待传 {{mb(report.disk.backlog_bytes)}}</p>
<p v-if="report.recoveries.length" class="warning">启动核对 {{report.recoveries.length}} 条记录，请保留实物并检查恢复台账。</p>
<p v-if="!report.rows.length">暂无封存记录。先到「工位作业」完成一次扫码、称量和封箱。</p></template>
<p v-if="tip" class="notice" role="status">{{tip}}</p><p v-if="error" class="warning" role="alert">{{error}}</p>
</section>
<section class="proof" v-for="r in report?.rows" :key="r.id">
<div class="line"><h2>{{r.ticket}}　<small>{{r.station}}</small></h2><span class="pill" :class="{ok:r.verified,stopped:r.frozen||['ABORTED','QUARANTINED'].includes(r.transfer||r.state)}">{{names[r.transfer||r.state]||r.transfer||r.state}}</span></div>
<p>{{r.id.slice(0,8)}}　·　{{r.parts.length}} 件素材　·　净重 {{r.weight==null?'待核实':r.weight+' g'}} <span v-if="r.sealed">　·　封存 {{r.seal_ms}} ms</span></p>
<p v-if="r.offline" class="warning">工位离线，保留本地文件。联网复查后可继续传输。</p>
<p v-if="r.issues.length||r.gaps.length" class="warning">{{[...r.issues,...r.gaps.map(gapText)].join('、')}}</p>
<div class="states">
<div>业务归属<b>{{r.remote?(r.remote.binding==='BOUND'?'已绑定':'待认领'):(r.binding.package_id?'候选待核':'待认领')}}</b>{{r.binding.return_id||r.binding.package_id||''}}</div>
<div>材料完整性<b :class="{incomplete:r.remote?.completeness==='PARTIAL'}">{{!r.remote?'待核对':r.remote.completeness==='COMPLETE'?'材料齐全':'材料有缺项'}}</b></div>
<div>本机复验<b>{{r.verified?'验签通过':'未确认'}}</b></div>
<div>时间证明<b>{{r.receipt?'服务端签收':'暂无签时'}}</b></div>
</div>
<p v-if="r.remote?.missing_items.length" class="warning">缺项或待复核　{{r.remote.missing_items.map(missingText).join(' · ')}}</p>
<p v-if="r.retry&&!r.verified">下次重试时间 {{r.retry}}</p>
<button v-if="r.state==='SEALED'&&!r.verified&&!r.frozen" class="solid" :disabled="!!pending||r.offline" @click="run(r.id)">{{pending===r.id?'传输与核验中…':r.transfer==='HASHED'?'上传并核验':'继续传输与复核'}}</button>
<p v-if="r.verified&&r.receipt" class="notice">回执 {{r.receipt.receipt_id}}<br>{{r.receipt.received_at}}　·　{{r.receipt.objects.length}} 件　·　{{r.receipt.key_id}}</p>
<details v-if="r.parts.length"><summary>清单与素材来源</summary>
<p>清单 SHA-256</p><code>{{r.digest}}</code>
<div v-for="p in r.parts" :key="p.id" class="row"><b>{{p.seq}}　{{mediaLabels[p.view]||p.view}}　{{p.role==='VIDEO'?(p.source?'带字版':'原片'):(mediaLabels[p.role]||p.role)}}</b>　{{p.size.toLocaleString()}} B
<p>{{p.id.slice(0,8)}} <span v-if="p.source">源自 {{p.source.slice(0,8)}}</span>　{{p.sha.slice(0,16)}}…</p></div>
</details>
</section>
</template>
<style scoped>
.proof{overflow-wrap:anywhere}.pill{background:#eff4f7;color:#344f62;font-size:13px;padding:6px 9px;border-radius:6px}.pill.ok{background:#dff5eb;color:#006454}.pill.stopped{background:#fff0dc;color:#893e04}.states b.incomplete{color:#934309}
.states{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));background:#f1f6f8;gap:15px;padding:15px;font-size:12px;color:#526573;margin:14px 0}
.states b{display:block;color:#122f41;font-size:15px;margin-top:6px}.proof details{margin-top:18px}.row p{margin:4px 0}
@media(max-width:650px){.states{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>
