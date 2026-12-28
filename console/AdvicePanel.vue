<script setup lang="ts">
import {computed,onUnmounted,ref} from 'vue'
import {request} from './session'
import {principal} from './identity'
import {formatTime} from './chain'
import {preview,names,explain,type Overview,type Scope,type Shot} from './advice'

const props=defineProps<{scope:Scope}>()
const scope={...props.scope}
const data=ref<Overview>(),busy=ref(false),error=ref(''),notice=ref(''),expanded=ref(false)
const mode=ref('DEMO'),agree=ref(false),picks=ref<Shot[]>([]),focus=ref(''),reveal=ref(false)
const choice=ref(''),area=ref([0,0,100,100]),note=ref(''),opinion=ref(''),selected=ref('')
const pending=ref<{command_id:string,action:string,[k:string]:unknown}>()
const entry=computed(()=>data.value?.jobs.find(row=>row.id===selected.value)||data.value?.jobs[0])
const reading=computed(()=>data.value?.jobs.some(row=>row.pending))
const measures=computed(()=>data.value?.measures)
const locked=computed(()=>busy.value||!!pending.value)
const canStart=computed(()=>data.value?.available&&picks.value.length&&!locked.value&&!reading.value&&
 (mode.value==='DEMO'||(agree.value&&data.value.policy.authorized&&data.value.policy.enabled&&data.value.policy.used<data.value.policy.limit)))
const gm=(n:number|null)=>n==null?'暂无':n+' 克'
const img=(i:number)=>picks.value[i]
const visible=computed(()=>entry.value?.phase==='DONE'||(entry.value?.phase==='TIMEOUT'&&reveal.value))
const scopeURL=new URLSearchParams(scope).toString()
const zoom=ref<Shot>(),zoomIndex=ref(0)
let live=true,timer=0,readingId=0
function closeZoom(){
 if(zoom.value)URL.revokeObjectURL(zoom.value.url)
 zoom.value=undefined
}
async function inspect(i:number){
 const row=entry.value,s=row?.sources[i],q=data.value
 if(!row||!s||!q||locked.value)return
 closeZoom()
 busy.value=true;error.value=''
 try{
  const shot=await preview(scope,q.basis,s,s.area)
  if(!live||!expanded.value||entry.value?.id!==row.id||data.value?.basis!==q.basis||shot.hash!==s.sent_hash){
   URL.revokeObjectURL(shot.url)
   if(live&&expanded.value)error.value=explain('AI_PREVIEW')
   return
  }
  zoom.value=shot;zoomIndex.value=i
 }catch(e){fail(e)}finally{busy.value=false}
}
function clearPhotos(){
 closeZoom()
 picks.value.forEach(p=>URL.revokeObjectURL(p.url))
 picks.value=[];agree.value=false;focus.value='';choice.value='';area.value=[0,0,100,100]
}
function switchJob(id:string){
 closeZoom()
 selected.value=id;reveal.value=false;note.value='';opinion.value='';focus.value=''
}
function fail(e:unknown){
 const msg=e instanceof Error?e.message:''
 error.value=explain(msg)
 return msg.includes('HTTP 4')
}
async function load(){
 clearTimeout(timer)
 const id=++readingId
 const q=await request('/advice/state?'+scopeURL) as Overview
 if(!live||id!==readingId)return
 if(!q.available&&data.value?.available)clearPhotos()
 if(data.value&&q.basis!==data.value.basis){
  clearPhotos();switchJob('')
  notice.value='单据或证据有更新，请重新核对。'
 }
 data.value=q
 if(!reading.value&&notice.value.startsWith('已受理'))notice.value=''
 if(!choice.value)choice.value=q.photos[0]?.id||''
 if(reading.value&&expanded.value)timer=window.setTimeout(()=>void refresh(true),750)
}
async function refresh(poll=false){
 if(!live)return
 if(busy.value){if(poll&&expanded.value)timer=window.setTimeout(()=>void refresh(true),750);return}
 if(!poll){busy.value=true;error.value=''}
 try{await load()}catch(e){fail(e)}finally{if(!poll)busy.value=false}
}
function toggle(ev:Event){
 expanded.value=(ev.target as HTMLDetailsElement).open
 if(expanded.value)void refresh()
 else{clearTimeout(timer);clearPhotos();reveal.value=false}
}
function remove(i:number){
 const row=img(i);URL.revokeObjectURL(row.url);picks.value.splice(i,1);agree.value=false;focus.value=''
}
async function add(){
 const q=data.value,p=q?.photos.find(x=>x.id===choice.value)
 if(!p||!q||locked.value||picks.value.length>=4)return
 busy.value=true;error.value='';agree.value=false
 try{
  const shot=await preview(scope,q.basis,p,[...area.value])
  if(!live||!expanded.value||q.basis!==data.value?.basis){URL.revokeObjectURL(shot.url);return}
  const i=picks.value.findIndex(v=>v.photo.id===p.id)
  if(i>=0)remove(i)
  picks.value.push(shot)
  focus.value=shot.url
  area.value=[0,0,100,100]
  choice.value=q.photos.find(v=>!picks.value.some(t=>t.photo.id===v.id))?.id||p.id
 }catch(e){fail(e)}finally{busy.value=false}
}
function submit(action:string){
 if(!data.value||locked.value)return
 const body=action==='start'?{mode:mode.value,confirm:mode.value==='CLOUD'&&agree.value,
  selection:picks.value.map(p=>({id:p.photo.id,area:p.area})),hashes:picks.value.map(p=>p.hash)}
  :{job:entry.value?.id,...(action==='feedback'?{opinion:opinion.value,note:note.value}:{})}
 pending.value={...scope,action,basis:data.value.basis,command_id:crypto.randomUUID(),...body}
 void send()
}
async function send(){
 const b=pending.value
 if(!b||busy.value)return
 ++readingId
 busy.value=true;error.value='';notice.value=''
 try{
  const result=await request('/advice/actions',{},b,b.command_id)
  if(!live)return
  pending.value=undefined;switchJob(result.job)
  notice.value=b.action==='start'?'已受理，等待超过 5 秒请先人工复核。':b.action==='cancel'?'已取消，不再采用返回内容。':'已记录核对意见，售后结论保持不变。'
  agree.value=false
  await load()
 }catch(e){if(fail(e))pending.value=undefined}
 finally{busy.value=false}
}
onUnmounted(()=>{live=false;clearTimeout(timer);clearPhotos()})
</script>

<template>
<details class="vision-check" data-testid="ai-panel" @toggle="toggle">
 <summary data-testid="ai-open">AI 辅助核对 <span>看图识别与风险提示</span></summary>
 <p v-if="error" class="bad" role="alert">{{error}}</p>
 <p v-if="notice" class="good" role="status" data-testid="ai-notice">{{notice}}</p>
 <p v-if="pending&&!busy">提交待确认。<button @click="send">原编号重试</button></p>
 <p v-if="!data&&busy" role="status">读取本单材料…</p>
 <div v-if="data&&measures" class="vision-box" data-testid="ai-body">
  <div class="vision-row"><h3>本机核对 · {{measures.priority}}</h3><button :disabled="locked" data-testid="ai-refresh" @click="refresh()">刷新记录</button></div>
  <p data-testid="ai-weight">账面发货 {{gm(measures.sent)}}　退回 {{measures.physical?gm(measures.received):'无需收件'}}
   <strong v-if="measures.delta!=null">　{{measures.delta>0?'少':measures.delta<0?'多':'相差'}} {{Math.abs(measures.delta)}} 克</strong>
  </p>
  <p v-if="measures.captured.some(n=>n!=null)" data-testid="ai-captured">工位采集　发货 {{gm(measures.captured[0])}}　退货 {{gm(measures.captured[1])}}</p>
  <p v-if="measures.comparable&&!measures.calibrated" class="origin">本单没有核准的损耗率和误差余量。仅显示登记差值，不计分。</p>
  <p v-if="measures.other!=null">申请前 30 天内，另有 {{measures.other}} 张订单申请过售后。</p>
  <ul v-if="measures.reasons.length"><li v-for="text in measures.reasons" :key="text">{{text}}</li></ul>
  <p v-if="measures.missing.length" class="gaps" data-testid="ai-missing">待补齐　{{measures.missing.join('、')}}</p>
  <p class="origin">提示仅供人工查验。识别和反馈不会触发退款、判责或写入申诉包。</p>
  <p v-if="!data.available" class="gaps">分析已暂停，原人工流程仍可使用。</p>
  <p v-else-if="!data.photos.length" data-testid="ai-empty">暂时没有可核对的图片。请补交售后附图，或由有权限的主管核对已归档的工位照片。</p>
  <template v-else>
   <div class="vision-row">
    <label>识别方式<select v-model="mode" data-testid="ai-mode" :disabled="locked||reading" @change="agree=false">
     <option value="DEMO">本机模拟</option>
     <option v-if="data.policy.authorized" value="CLOUD" :disabled="!data.policy.enabled">云端识别 · 6.3Astra</option>
    </select></label>
    <small v-if="data.policy.authorized">{{data.policy.enabled?'今日云端已受理 '+data.policy.used+' / '+data.policy.limit+' 次':'云端未启用或额度不足'}}</small>
   </div>
   <p v-if="mode==='DEMO'" class="origin" data-testid="ai-demo">仅核对亮度和演练条码，不调用云端模型，也不判断品类和瑕疵。</p>
   <p v-else class="origin">使用 {{data.policy.model}}，推理等级极高。仅发送下方预览图，云端调用可能产生费用。请裁掉姓名、电话、地址、人脸和真实面单。</p>
   <label>本笔材料<select v-model="choice" data-testid="ai-photo" :disabled="locked||reading" @change="area=[0,0,100,100]">
    <option v-for="p in data.photos" :value="p.id" :key="p.id">{{names[p.origin]}} · {{p.label}} · 记录 {{p.version}}</option>
   </select></label>
   <details class="vision-crop">
    <summary>裁剪局部画面</summary>
    <p>按原图百分比调整。左右、上下范围不得超出图像。再次预览同一张图会替换选区。</p>
    <div class="vision-row">
     <label v-for="(s,i) in ['左边距','上边距','宽度','高度']" :key="s">{{s}} %
      <input type="number" :data-testid="'ai-area-'+i" :min="i<2?0:10" :max="i<2?90:100" step="1" v-model.number="area[i]" :disabled="locked||reading">
     </label>
    </div>
    <div class="vision-row"><button @click="area=[20,12,60,76]" data-testid="ai-center">取中央区域</button><button @click="area=[0,0,100,100]">恢复全图</button></div>
   </details>
   <div class="vision-row"><button @click="add" data-testid="ai-add" :disabled="locked||reading||!choice||picks.length>=4">加入预览</button><small>已选 {{picks.length}} / 4 张</small></div>
   <div class="vision-images" v-if="picks.length">
    <figure v-for="(shot,i) in picks" :key="shot.url">
     <button class="vision-thumb" @click="focus=focus===shot.url?'':shot.url" :aria-pressed="focus===shot.url"><img :src="shot.url" :alt="shot.photo.label"></button>
     <figcaption>图 {{i+1}}　{{shot.photo.label}}<br><button @click="remove(i)" data-testid="ai-remove" :disabled="locked||reading">移除</button></figcaption>
    </figure>
   </div>
   <img v-if="focus" class="vision-focus" :src="focus" alt="当前预览图" data-testid="ai-image">
   <label v-if="mode==='CLOUD'" class="vision-consent"><input v-model="agree" type="checkbox" data-testid="ai-consent" :disabled="locked||reading">我已逐图确认不含个人信息，授权本次发送这些预览图给 6.3Astra。</label>
   <div class="vision-row">
    <button class="primary" data-testid="ai-start" :disabled="!canStart" @click="submit('start')">{{mode==='DEMO'?'开始本机模拟':'发送已确认图片'}}</button>
    <span v-if="busy" role="status">正在核对…</span>
   </div>
  </template>
  <section class="vision-record" v-if="entry">
   <label>本笔识别记录<select data-testid="ai-jobs" :value="entry.id" :disabled="locked" @change="switchJob(($event.target as HTMLSelectElement).value)">
    <option v-for="job in data.jobs" :key="job.id" :value="job.id">{{formatTime(job.at)}} · {{names[job.mode]}}</option>
   </select></label>
   <div class="vision-row">
    <b data-testid="ai-phase" :data-phase="entry.phase" role="status">{{names[entry.phase]}}</b>
    <small>{{entry.actor}} · {{entry.result?.model||entry.model}}</small>
   </div>
   <p v-if="entry.issue" class="bad">{{explain(entry.issue)}}</p>
   <div v-if="entry.pending">
    <p v-if="entry.mode==='CLOUD'">正在请求 6.3 Astra，推理等级极高。预计最晚 {{formatTime(entry.deadline)}} 更新等待状态。切换页面不会再次发送。</p>
    <p>无需等待，可直接人工核实。取消后丢弃结果，已发出的图片无法收回。</p>
    <button v-if="entry.actor===principal?.username||data.policy.authorized" @click="submit('cancel')" :disabled="locked">取消本次分析</button>
   </div>
   <button v-if="entry.phase==='TIMEOUT'&&entry.result&&!reveal" data-testid="ai-reveal" @click="reveal=true">主动查看迟到结果</button>
   <template v-if="entry.result&&visible">
    <p v-if="entry.mode==='DEMO'">模拟结果，未调用云端模型。</p>
    <p v-else-if="entry.result.elapsed_ms!=null">6.3 Astra · 极高推理{{entry.result.effort_echoed?'已回显':'已请求，供应商未回显等级'}} · {{(entry.result.elapsed_ms/1000).toFixed(1)}} 秒。件数只表示选区内可见的商品，请勿跨图相加。</p>
    <article v-for="(f,i) in entry.result.frames" :key="entry.id+i" class="vision-frame" data-testid="ai-frame">
     <h4>图 {{f.slot}}　{{names[entry.sources[i].origin]}} · {{entry.sources[i].label}}　记录 {{entry.sources[i].version}}</h4>
     <p>画面 {{names[f.quality]}}　模型自评把握 {{names[f.confidence]}}</p>
     <template v-if="entry.mode==='CLOUD'">
      <p v-if="f.confidence!=='HIGH'||f.quality!=='CLEAR'" class="bad">请补拍或放大原片核实。当前画面或把握不足，已隐藏云端读码和件数。</p>
      <p>候选品类 {{names[f.product]}}　可数件数 {{f.count??'无法判断'}}</p>
      <p>表面 {{names[f.mark]}}{{f.zone!=='UNKNOWN'?'（'+names[f.zone]+'）':''}}　包装 {{names[f.package]}}</p>
      <p>可能原因 {{names[f.defect]}}　云端读码 {{f.code||'未可靠读出'}}</p>
     </template>
     <p>服务端条码 {{f.barcode||(f.scan==='MULTIPLE'?'多个条码，请裁剪':f.scan==='UNSUPPORTED'?'不支持此格式':'未可靠读出')}}</p>
     <button type="button" data-testid="ai-inspect" v-if="data.available&&data.photos.some(p=>p.id===entry?.sources[i].id)" @click="inspect(i)" :disabled="locked">核对图 {{i+1}} 的选区</button>
     <template v-if="zoom&&zoomIndex===i">
      <img class="vision-focus" :src="zoom.url" data-testid="ai-zoom" alt="当次识别所用的选区">
      <button type="button" @click="closeZoom">收起选区</button>
     </template>
    </article>
    <ul v-if="entry.result.findings.length" data-testid="ai-findings"><li v-for="text in entry.result.findings" :key="text">{{text}}</li></ul>
    <details><summary>识别依据与版本</summary>
     <small>{{entry.version}}　用量 {{entry.result.tokens??'未返回'}} tokens<br>提示词摘要 {{entry.prompt}}</small>
     <p v-for="(s,i) in entry.sources" :key="s.id">图 {{i+1}}　选区 {{s.area.join(' / ')}} %<br>预览摘要 {{s.sent_hash}}</p>
    </details>
    <p v-if="entry.feedback" data-testid="ai-reviewed">{{names[entry.feedback.opinion]}} · {{entry.feedback.actor}} · {{formatTime(entry.feedback.at)}}<br>{{entry.feedback.note}}</p>
    <div v-else-if="data.available" class="vision-feedback">
     <label>核对这次识别<select data-testid="ai-opinion" v-model="opinion" :disabled="locked">
      <option value="">请选择核对结果</option>
      <option v-for="key in ['USE','CORRECT','DISMISS']" :value="key" :key="key">{{names[key]}}</option>
     </select></label>
     <label>依据或纠正内容<input v-model="note" data-testid="ai-note" :disabled="locked" maxlength="240" placeholder="请记录图号和可见现象，至少 4 字"></label>
     <button @click="submit('feedback')" data-testid="ai-save" :disabled="locked||!opinion||note.trim().length<4">保存核对意见</button>
    </div>
   </template>
  </section>
 </div>
</details>
</template>
<style src="./advice.css"></style>
