<script setup lang="ts">
import {computed,onMounted,ref} from 'vue'
import {request,type Site} from './session'
import {floorError,grams,localTime,meaning} from './floor'

const props=defineProps<{station:Site,highlight?:string}>()
const emit=defineEmits<{(event:'capture'):void,(event:'inspect',rid:string,eid:string):void}>()
type RecordRow={
 id:string,ticket:string,sealed:string,state:string,transfer:string,retry:string|null,offline:boolean,weight:number|null,
 frozen:boolean,verified:boolean,digest:string,parts:{id:string,seq:number,role:string,view:string,size:number,source:string|null}[],
 binding:{return_id?:string,package_id?:string},remote?:{binding:string,missing_items:string[],completeness:string},
 receipt?:{receipt_id:string,received_at:string,objects:object[]},issues:string[],gaps:string[]
}
type Report={rows:RecordRow[],recoveries:unknown[],disk:{free:number,backlog_bytes:number}}
const names:Record<string,string>={HASHED:'本地已封存',UPLOADING:'上传中',VERIFYING:'等待回读',SIGN_PENDING:'等待签名',VERIFIED:'服务端已签收',QUARANTINED:'已隔离',ABORTED:'已中止',REGISTERED:'已登记'}
const kinds:Record<string,string>={VIDEO:'录像',FRAME:'定格',TRACE:'称量轨迹',SEAL:'封签',RETURN_OPEN:'开箱'}
const info=ref<Report>(),err=ref(''),busy=ref(''),query=ref(''),pending=ref(false),recovered=ref('')
const limit=ref(12)
const needs=(r:RecordRow)=>r.state==='SEALED'&&!r.verified
const outstanding=computed(()=>info.value?.rows.filter(needs).length||0)
const filtered=computed(()=>{
 const needle=query.value.trim().toLowerCase()
 const rows=info.value?.rows.filter(r=>(!pending.value||needs(r))&&(!needle||
  [r.ticket,r.id,r.binding.return_id,r.binding.package_id,r.receipt?.receipt_id].some(v=>v?.toLowerCase().includes(needle))))||[]
 const hit=rows.findIndex(row=>row.ticket===props.highlight)
 if(hit>0)rows.unshift(...rows.splice(hit,1))
 return rows
})
const visible=computed(()=>filtered.value.slice(0,limit.value))
async function load(id=''){
 if(busy.value)return
 busy.value=id||'refresh';err.value='';recovered.value=''
 const site='?station='+props.station
 try{
  if(id)await request('/lab/archive/'+encodeURIComponent(id)+site,undefined,{})
 }catch(e){err.value=floorError(e)}
 try{
  const report:Report=await request('/lab/archive'+site)
  info.value=report
  if(id&&err.value){
   const row=report.rows.find(r=>r.id===id)
   if(row?.verified&&row.receipt){
    err.value=''
    recovered.value=row.ticket+' 已从签收簿查回验签回执，请勿重复上传。'
   }
  }
 }
 catch(e){err.value=floorError(e);info.value=undefined}
 finally{busy.value=''}
}
onMounted(()=>load())
</script>

<template>
<div class="flow" data-testid="floor-archive">
 <section class="flow">
  <div class="spread">
   <div><h2>{{station}} · 待传与待核验 {{info?outstanding:'—'}} 件</h2>
    <p v-if="info">本机可用 {{(info.disk.free/1073741824).toFixed(1)}} GiB · 本机待传 {{(info.disk.backlog_bytes/1048576).toFixed(2)}} MiB</p></div>
   <div class="flexline"><button :disabled="!!busy" @click="load()">刷新签收</button><button :disabled="!!busy" @click="emit('capture')">返回工位</button></div>
  </div>
  <div v-if="info?.rows.length" class="flexline">
   <input v-model="query" type="search" aria-label="查交接号或关联编号" placeholder="查交接号、关联编号或回执号" @input="limit=12">
   <label><input type="checkbox" v-model="pending" @change="limit=12">只看待办</label>
  </div>
  <p v-if="info?.recoveries.length" class="warning">工位有 {{info.recoveries.length}} 条启动恢复记录，请核对实物与恢复台账。</p>
  <p v-if="err" class="warning" role="alert">{{err}}</p>
  <p v-if="recovered" data-testid="floor-upload-recovered" class="notice" role="status">{{recovered}}</p>
  <p v-if="filtered.length>12" role="status">已显示 {{visible.length}} / {{filtered.length}} 件。可直接搜索所有记录。</p>
  <p v-if="info&&!visible?.length">{{info.rows.length?'没有匹配的记录，请调整查询条件。':'暂无本站封存记录。请先返回工位完成一次录制和封存。'}}</p>
 </section>
 <section v-for="r in visible" :key="r.id" class="flow" :class="{recent:r.ticket===highlight}" data-testid="floor-entry">
  <div class="spread">
   <div><small>实物交接号</small><h2 class="code">{{r.ticket}}</h2></div>
   <b :class="r.verified?'notice':'warning'">{{r.verified?'签收已验签':r.frozen?'已冻结':r.transfer==='VERIFIED'?'签收待复验':names[r.transfer||r.state]||r.state}}</b>
  </div>
  <div v-if="r.sealed" class="note-box spread">
   <span>商品净重 <b>{{grams(r.weight)}}</b></span><span>素材 <b>{{r.parts.length}} 件</b></span>
   <span>{{!r.remote?'材料待核对':r.remote.completeness==='COMPLETE'?'材料齐全':'材料有缺项'}}</span>
   <span>{{!r.remote?'归属待核对':r.remote.binding==='BOUND'?'已绑定':'待风控认领'}}</span>
  </div>
  <p v-if="r.binding.return_id||r.binding.package_id">录制时的关联候选　{{r.binding.return_id||r.binding.package_id}}</p>
  <p v-if="r.offline" class="warning">本站离线，请保留本机原件，返回工位联网复查。</p>
  <p v-if="r.remote?.missing_items.length" class="warning">需复核　{{r.remote.missing_items.map(meaning).join('、')}}</p>
  <p v-if="r.issues.length||r.gaps.length" class="warning">{{[...r.issues,...r.gaps].map(meaning).join('、')}}</p>
  <p v-if="r.retry&&!r.verified">下次重试可从 {{localTime(r.retry)}} 开始。</p>
  <div v-if="needs(r)&&!r.frozen" class="flexline">
   <button class="solid" data-testid="floor-upload" :disabled="r.offline||!!busy" @click="load(r.id)">{{busy===r.id?'正在传输与验签…':r.transfer==='HASHED'?'上传并核验':'继续传输与核验'}}</button>
   <span>核验通过前请保留本机原件。</span>
  </div>
  <div v-if="r.verified&&r.receipt" class="flow">
   <div role="status" data-testid="floor-receipt">签收回执 <span class="code">{{r.receipt.receipt_id}}</span><p>{{localTime(r.receipt.received_at)}} · 已核对 {{r.receipt.objects.length}} 件对象及清单签名。</p></div>
   <button v-if="station==='RC-02'&&r.remote?.binding==='BOUND'" class="solid" data-testid="floor-to-inspect" @click="emit('inspect',r.binding.return_id||'',r.id)">核对交接与验货</button>
   <p v-if="r.remote&&r.remote.binding!=='BOUND'" class="warning">材料已签收，归属待确认。请保留实物并交风控核对。</p>
  </div>
  <details v-if="r.sealed"><summary>封存清单 · {{localTime(r.sealed)}}</summary>
   <p>清单 SHA-256</p><code>{{r.digest}}</code>
   <div v-for="p in r.parts" :key="p.id" class="row spread">
    <span>{{p.seq}}　{{p.view==='top'?'俯视':p.view==='side'?'侧视':''}}{{kinds[p.role]||p.role}} {{p.source?'· 带字版':''}}</span>
    <span class="code">{{p.size.toLocaleString()}} B</span>
   </div>
  </details>
 </section>
 <button v-if="filtered.length>limit" data-testid="floor-more" :disabled="!!busy" @click="limit+=12">再显示 {{Math.min(12,filtered.length-limit)}} 件</button>
</div>
</template>
<style scoped>
.recent{border-left:4px solid var(--teal)}
input[type=search]{min-width:100px;flex:1}
</style>
