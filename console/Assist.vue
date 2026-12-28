<script setup lang="ts">
import {can,client,secure} from './identity'
import {computed,onMounted,onUnmounted,ref} from 'vue'
import {request,type Lab} from './session'
import Graph from './Graph.vue'
import Compare from './Compare.vue'
const props=defineProps<{lab:Lab,focusId?:string}>()
const auth=props.lab.auth.lead
type Kind='OCR'|'COMPARE'
type Task={kind:Kind,attempts:number,task_id:string,model_version:string,status:string,case_version:number,revision:number,input_version:number,elapsed_ms:number|null,deadline_at:string,manual:any,result:any,picture:string,reason:string,source:any}
type State={invalidations:number,seq:number,case_version:number,queue:string,enabled:boolean,graph_enabled?:boolean,paused:boolean,history:Task[],OCR:Task|null,COMPARE:Task|null,server_time:string}
const options=ref<string[]>([]),rid=ref(''),state=ref<State>(),busy=ref(false),live=ref(false),warn=ref(''),connection=ref(''),archive=ref<any>()
const base=computed(()=>'/v2/returns/'+encodeURIComponent(rid.value)+'/assist')
const ocr=computed(()=>state.value?.OCR),compare=computed(()=>state.value?.COMPARE)
const tracking=ref(''),seal=ref(''),reason=ref(''),reference=ref(''),demo=ref('match'),zoom=ref(''),zoomDialog=ref<HTMLDialogElement>()
const rect=ref([10,10,90,90]),field=ref<Kind>('OCR'),local=ref(''),waiting=ref<{path:string,key:string,body:any}>()
const flags:Record<string,string>={PENDING:'已受理',READY:'已完成',FAILED:'处理失败，请看原图',MANUAL:'人工核对',AI_TIMEOUT:'超时，转人工看图',SUPERSEDED:'已被补拍替代'}
const mode:Record<string,string>={local:'本机双队列',celery:'Celery 双队列',unavailable:'队列未连接'}
const names={tracking:'退件单号',seal:'封签编号'}
const now=ref(Date.now()),graphTick=ref(0)
let draftVersion=0,archiveEpoch=0
function clearDraft(){
 local.value='';reference.value='';rect.value=[10,10,90,90];clearInput()
}
async function refreshAll(){await refresh();graphTick.value++}
let socket:WebSocket|undefined,retry=0,epoch=0,serial=0,offset=0,alive=true,poll=0,tick=0
function explain(t:Task){
 if(t.reason==='OVERLOAD')return '队列已满，直接转人工'
 if(t.status!=='PENDING')return flags[t.status]
 const ms=Date.parse(t.deadline_at)-now.value-offset
 return ms>0?'已受理 · 剩余 '+(ms/1000).toFixed(1)+' 秒':'先看原图，等待服务器确认'
}
function enlarge(src:string){zoom.value=src;zoomDialog.value?.showModal()}
async function original(t:Task){
 const r=await fetch(t.picture,{headers:{...auth,...client()},cache:'no-store'})
 if(!r.ok)throw Error('照片已变更或不可用，请刷新')
 const src=await asData(await r.blob())
 if(state.value?.[t.kind]?.task_id===t.task_id)enlarge(src)
}
function asData(file:Blob){return new Promise<string>((ok,fail)=>{const f=new FileReader();f.onload=()=>ok(String(f.result));f.onerror=()=>fail(Error('读取失败'));f.readAsDataURL(file)})}
function clearInput(){tracking.value='';seal.value='';reason.value=''}
function closePhoto(){zoomDialog.value?.close();zoom.value=''}
async function refresh(){
 if(!rid.value||!alive)return
 const version=++serial
 try{
   const next:State=await request(base.value,auth)
   if(!alive||version!==serial)return
   if(draftVersion&&draftVersion!==next.case_version){
     clearDraft()
     warn.value='案件已变更，已清除草稿。请重新核对照片和发货封签。'
   }
   draftVersion=next.case_version
   if(next.OCR?.task_id!==ocr.value?.task_id||next.case_version!==state.value?.case_version)clearInput()
   if(next.invalidations!==state.value?.invalidations||next.seq!==state.value?.seq||next.case_version!==state.value?.case_version||next.COMPARE?.result?.withdrawn!==compare.value?.result?.withdrawn){
     archiveEpoch++;archive.value=undefined;closePhoto()
   }
   offset=Date.parse(next.server_time)-Date.now();state.value=next;connection.value=''
 }catch(e){if(version===serial){connection.value='快照未更新，请核实连接。'+(e as Error).message;state.value=undefined;archiveEpoch++;archive.value=undefined;closePhoto()}}
}
function subscribe(n:number){
 if(secure.value||!rid.value||!alive||epoch!==n)return
 const ws=new WebSocket('ws://'+location.host+base.value+'/live')
 socket=ws
 ws.onopen=()=>ws.send(JSON.stringify({authorization:auth.Authorization,after:state.value?.seq||0}))
 ws.onmessage=e=>{
   if(epoch!==n)return
   live.value=true
   const event=JSON.parse(e.data)
   if(event.seq!==state.value?.seq||event.case_version!==state.value?.case_version)void refresh()
 }
 ws.onclose=()=>{if(epoch===n&&alive){live.value=false;void refresh().then(()=>{retry=window.setTimeout(()=>subscribe(n),1700)})}}
}
async function choose(id:string){
 const n=++epoch
 clearDraft();draftVersion=0;serial++;clearTimeout(retry);socket?.close();live.value=false
 state.value=undefined;archiveEpoch++;archive.value=undefined;closePhoto();clearInput();reference.value='';local.value='';rid.value=id
 await refresh();subscribe(n)
}
async function run(job:()=>Promise<void>){
 if(busy.value)return
 busy.value=true;warn.value=''
 try{await job()}catch(e){warn.value=(e as Error).message;if(navigator.onLine)await refresh()}finally{busy.value=false}
}
async function load(){
 const ids:string[]=[]
 let cursor=''
 do{
  const p=await request('/v1/returns?limit=25'+(cursor?'&cursor='+encodeURIComponent(cursor):''),auth)
  for(const row of p.items)ids.push(row.return_id)
  cursor=p.next_cursor
 }while(cursor)
 options.value=[...new Set(ids)]
 if(props.focusId&&!options.value.includes(props.focusId))throw Error('此案已不可见，请返回风险复核重新选案。')
 if(options.value.length)await choose(props.focusId||options.value[0])
}
async function create(){
 const code=crypto.randomUUID().slice(0,8).toUpperCase(),id='R-'+code
 const order=JSON.parse(JSON.stringify(props.lab.sample))
 order.order_id='O-'+code;order.external_order_no='EXT-'+code;order.event_id=crypto.randomUUID()
 const pack=order.packages[0]
 pack.package_id='P-'+code;pack.tracking_no='OUT-'+code;pack.lines[0].package_line_id='L-'+code
 const src=props.lab.auth.source
 await request('/v1/orders/events',src,order)
 await request('/v1/returns',src,{return_id:id,external_return_no:'EXT-R-'+code,shop_id:'SHOP-A',order_id:order.order_id,platform:'DEMO',event_id:crypto.randomUUID(),occurred_at:new Date().toISOString(),deadline_at:null,kind:'RETURN_REFUND',reason_code:'QUANTITY',expected_tracking:['IN-9016'],lines:[{package_line_id:'L-'+code,quantity:1}]})
 options.value.unshift(id);await choose(id);reference.value='F-28'
}
async function confirm(){
 const t=ocr.value!
 await request(base.value+'/confirm',auth,{task_id:t.task_id,revision:t.revision,tracking:tracking.value,seal:seal.value,reason:reason.value})
 await refresh()
}
async function send(){
 const w=waiting.value!
 try{
   await request(w.path,auth,w.body,w.key)
   local.value='';waiting.value=undefined
 }catch(e){
   if(/HTTP 4\d\d/.test((e as Error).message))waiting.value=undefined
   throw e
 }
 await refresh()
}
async function photo(kind:Kind,upload=false){
 const s=state.value!
 const previous=Math.max(0,s[kind]?.input_version||0,...s.history.filter(t=>t.kind===kind).map(t=>t.input_version))
 const b:any={case_version:s.case_version,kind,previous}
 if(kind==='OCR'&&reference.value.trim())b.reference_seal=reference.value.trim()
 if(upload){
  if(!navigator.onLine)throw Error('待上传，恢复网络后请再次提交')
  b.image=local.value.split(',')[1]
  if(kind==='COMPARE')b.box=rect.value.map(n=>n/100)
 }else b.demo=kind==='OCR'?demo.value:'product'
 waiting.value={path:base.value+'/photos',key:crypto.randomUUID(),body:b}
 await send()
}
async function fileChosen(e:Event){
 const input=e.target as HTMLInputElement
 const file=input.files?.[0]
 input.value='';local.value=''
 if(!file)return
 if(file.type!=='image/jpeg'||file.size>4194304)throw Error('请选用 4 MiB 以内的 JPEG 图片')
 const version=draftVersion,selected=rid.value
 const src=await asData(file)
 if(version===draftVersion&&selected===rid.value&&alive)local.value=src
}
async function control(action:string){await request('/lab/assist',undefined,{action});await refresh()}
async function history(t:Task){
 const mark=++archiveEpoch
 const record=await request(base.value+'/history/'+t.task_id,auth)
 await refresh()
 if(alive&&archiveEpoch===mark)archive.value=record
}
onMounted(()=>{
 void run(load)
 tick=window.setInterval(()=>{now.value=Date.now()},110)
 let n=0
 poll=window.setInterval(()=>{n++;if(n%15===0&&navigator.onLine)graphTick.value++;if(navigator.onLine&&!busy.value&&(!live.value||[ocr.value?.status,compare.value?.status].includes('PENDING')||n%5===0))void refresh()},1000)
})
onUnmounted(()=>{alive=false;epoch++;clearTimeout(retry);clearInterval(poll);clearInterval(tick);socket?.close()})
</script>
<template>
<section class="assist">
 <div class="line"><h2>选择退件</h2><small data-testid="live">{{!rid?'尚未选单':live?'推送已连接':'快照轮询'}}</small></div>
 <div class="actions">
 <select aria-label="退件编号" v-if="options.length" :disabled="props.focusId!==undefined||busy||!!waiting" :value="rid" @change="e=>run(()=>choose((e.target as HTMLSelectElement).value))"><option v-for="id in options" :key="id">{{id}}</option></select>
 <button v-if="props.focusId===undefined" class="solid" :disabled="busy||!!waiting" @click="run(create)">创建模拟退件</button>
 <button v-if="rid" :disabled="busy" @click="run(refreshAll)">刷新快照</button>
 </div>
 <p v-if="props.focusId!==undefined">请先核对本案原图。识别结果和关联线索仅供参考，不能直接决定退款或定性。</p>
 <p v-else>仅限模拟资料。新建示例登记的退件号为 IN-9016，发货封签为 F-28。结果仅供复核，审核与导出仍在一期办理。</p>
 <div class="actions" v-if="state&&props.focusId===undefined">
 <span>{{mode[state.queue]}} · {{state.enabled?(state.paused?'已暂停':'运行中'):'人工模式'}} · 案件 v{{state.case_version}} · 游标 {{state.seq}}</span>
 <button v-if="!secure" :disabled="busy||state.paused" @click="run(()=>control('pause'))">暂停队列</button>
 <button v-if="!secure" :disabled="busy||!state.enabled" @click="run(()=>control('manual'))">关闭分析</button>
 <button v-if="!secure" :disabled="busy||!state.paused" @click="run(()=>control('resume'))">恢复分析</button>
 </div>
 <p role="alert" v-if="warn||connection" class="warning">{{warn}} {{connection}}</p>
 <div class="warning" v-if="waiting">待确认 · 请保留页面 <button :disabled="busy" @click="run(send)">按原键查回</button></div>
</section>
<template v-if="state">
<section class="assist" v-if="can('risk')">
 <div class="line"><h2>01　采集与补拍</h2><small>每路分别保留版本</small></div>
 <div class="actions">
 <label>发货封签抄录 <input v-model="reference" maxlength="64" placeholder="缺失时留空"></label>
 <select v-model="demo" aria-label="面单场景"><option value="match">清晰面单</option><option value="mismatch">封签不同</option><option value="uncertain">易混字符</option><option value="leading">前导零</option><option value="blur">失焦</option><option value="glare">反光</option><option value="flipped">倒置</option></select>
 <button class="solid" :disabled="busy||!!waiting" @click="run(()=>photo('OCR'))">提交模拟面单</button>
 <button :disabled="busy||!!waiting" @click="run(()=>photo('COMPARE'))">提交模拟商品图</button>
 </div>
 <details :open="!!local"><summary>拍摄或选用本机模拟图</summary>
 <p>JPEG，最大 4 MiB、1000 万像素。未确认的照片只保存在本页。请勿使用真实个人资料。</p>
 <div class="actions"><select v-model="field" aria-label="上传类型"><option value="OCR">面单与封签</option><option value="COMPARE">商品</option></select>
 <label>选图 <input type="file" accept="image/jpeg" :disabled="busy||!!waiting" @change="e=>run(()=>fileChosen(e))"></label>
 <label>拍摄 <input type="file" accept="image/jpeg" capture="environment" :disabled="busy||!!waiting" @change="e=>run(()=>fileChosen(e))"></label></div>
 <div v-if="local">
 <p>待上传 · {{field==='COMPARE'?'调整绿色边框，仅保留商品及少量边缘。':'确认条码、文字与封签均可读。'}}</p>
 <div class="frame"><img :src="local" alt="待上传照片"><i v-if="field==='COMPARE'" :style="{left:rect[0]+'%',top:rect[1]+'%',width:(rect[2]-rect[0])+'%',height:(rect[3]-rect[1])+'%'}"/></div>
 <div v-if="field==='COMPARE'" class="actions"><label v-for="(label,i) in ['左','上','右','下']" :key="i">{{label}} % <input v-model.number="rect[i]" type="number" min="0" max="100"></label></div>
 <button :disabled="busy||!!waiting" @click="run(()=>photo(field,true))">确认上传</button>
 </div></details>
</section>
<section class="assist" data-testid="ocr">
 <div class="line"><h2>02　面单与封签</h2><small v-if="ocr">第 {{ocr.input_version}} 版 · {{explain(ocr)}}</small></div>
 <p v-if="!ocr">请提交面单。条码和文字将分别读取，有歧义时请看图核实。</p>
 <template v-else>
 <div class="actions"><button v-if="can('originals')&&can('risk')" @click="run(()=>original(ocr!))">查看面单原图</button>
 <span>{{ocr.source.source}} · {{ocr.model_version}} · {{ocr.elapsed_ms??'—'}} ms</span>
 <button v-if="can('approve')&&ocr.attempts&&ocr.status!=='READY'" @click="run(()=>history(ocr!))">查看分析记录</button></div>
 <div class="pair">
 <article v-for="(title,k) in names" :key="k">
 <h3>{{title}}</h3><p>{{k==='tracking'?'售后登记 · v'+ocr.source.tracking_version:ocr.source.seal_source}}　<b>{{k==='tracking'?ocr.source.tracking.join(' / ')||'未登记':ocr.source.seal||'未知'}}</b></p>
 <template v-for="row in [ocr.result?.[k]]"><template v-if="row">
 <button v-if="row.crop" class="crop" @click="enlarge(row.crop)"><img :src="row.crop" :alt="'放大'+title"></button>
 <p><strong :class="{success:row.matched===true}">{{row.matched===true?'一致':row.matched===false?'不一致':'待核对'}}</strong> · {{row.reason}}</p>
 <p>条码 {{row.barcode||'—'}}　文字 {{row.raw||'—'}}　置信度 {{row.confidence==null?'—':Number(row.confidence).toFixed(3)}}</p><p>候选 {{row.candidates.join(' / ')||'无'}} · {{row.source}}</p>
 </template></template>
 <p v-if="ocr.manual"><b>人工确认　{{ocr.manual[k]}}</b></p>
 </article>
 </div>
 <p v-if="ocr.manual" class="confirmed">{{ocr.manual.actor}} · {{ocr.manual.reason}} · {{ocr.manual.at}}</p>
 <form v-else-if="can('risk')" @submit.prevent="run(confirm)">
 <label>人工单号 <input required maxlength="64" v-model.trim="tracking"></label>
 <label>人工封签 <input required maxlength="64" v-model.trim="seal"></label>
 <label>核对原因 <input required maxlength="160" v-model.trim="reason"></label>
 <button class="solid" :disabled="busy||!!waiting">保存人工确认</button>
 </form>
 </template>
</section>
<Compare :task="compare" @original="run(()=>original(compare!))" @zoom="enlarge" @history="run(()=>history(compare!))" :label="compare?explain(compare):''" :base="base" :auth="auth" @changed="refresh"/>
<Graph v-if="state.graph_enabled??state.enabled" :key="base+'@'+state.case_version" :refresh-token="graphTick" :base="base" :auth="auth"/>
<section v-else><h2>关系线索已关闭</h2><p>请返回原始材料，按人工流程复核。</p></section>
<section v-if="can('approve')" class="assist"><h2>版本记录</h2>
 <p>历史版本与迟到分析仅供回查。补拍或案件变更后，旧结论不会自动带入新版本。</p>
 <div class="actions"><button v-for="t in state.history" :key="t.task_id" :disabled="busy" @click="run(()=>history(t))">{{t.kind==='OCR'?'面单':'商品'}} v{{t.input_version}} · {{flags[t.status]}}</button></div>
 <article v-if="archive" data-testid="history"><h3>历史分析 · {{archive.record.model_version}} · v{{archive.record.input_version}}</h3>
 <p>{{archive.analysis?.outcome||'未返回'}}　{{archive.manual?.reason}}</p>
 <pre v-if="props.focusId===undefined">{{JSON.stringify(archive,(k,v)=>['image','crop'].includes(k)?undefined:v,2)}}</pre>
 <button @click="archive=undefined">收起记录</button></article>
</section>
</template>
<dialog ref="zoomDialog" @click="closePhoto"><button @click="closePhoto">关闭大图</button><img :src="zoom" v-if="zoom" alt="放大核对"></dialog>
</template>
<style scoped>
.assist{overflow-wrap:anywhere}
select{padding:9px 12px;min-height:42px;border-radius:7px;border:1px solid #c6d2d9;color:#203746;background:white}
select:focus-visible{outline:3px solid #dd963b;outline-offset:2px}
.actions,form{align-items:center;margin-top:16px}
.actions span{font-size:14px;color:var(--sub);margin-right:auto}
details{margin-top:18px}summary{cursor:pointer;color:var(--teal)}
label{font-size:14px;min-width:0}input,select{max-width:100%;font:inherit}
input:not([type=file]){width:150px}input[type=number]{width:72px}
.pair{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(315px,100%),1fr));gap:16px;margin-top:18px}
article{padding:18px;background:#f4f7f8;border-radius:8px;min-width:0}
article p{color:#354657}strong{color:#9a4f12}.success,.confirmed{color:var(--teal)}
.crop{width:100%;height:96px;margin-top:12px;padding:6px}.crop img{width:100%;height:100%;object-fit:contain}
.frame{position:relative;margin:12px 0;width:min(100%,460px)}.frame img{width:100%;display:block}.frame i{position:absolute;border:3px solid #08a68a}
dialog{padding:18px;border:none;border-radius:12px;max-width:96vw}dialog::backdrop{background:#0c1c29b8}dialog img{display:block;margin:8px auto;max-width:89vw;max-height:78vh}
@media(max-width:600px){.line{flex-wrap:wrap}form label,form input:not([type=file]){width:100%}}
</style>
