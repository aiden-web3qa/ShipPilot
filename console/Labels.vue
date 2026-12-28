<script setup lang="ts">
import {ref,computed,onMounted} from 'vue'
import {request,type Lab} from './session'

type Box={bbox:number[],class_id:number,confidence?:number}
type Review={boxes:Box[],actor:string,reason:string,revision:number,whole:boolean,negative:boolean,at:string,state:string,proposal?:{boxes:Box[],model_version:string}}
type Frame={
 asset_id:string,revision:number,source_hash:string,source_version:number,transform_id:string,width:number,height:number,
 image:string,state:string,station:string,sku:string,batch:string,day:number,lighting:string,sample:string,
 history:Review[],can_first:boolean,can_second:boolean,policy:{enabled:boolean,revision:number},transform:{padding:number[]}
}
type Sample={asset_id:string,state:string,authorized:boolean,sample:string}
type Dataset={dataset_id:string,dataset_hash:string,counts:Record<string,number>,valid:boolean}
type Trial={exposed:number,corrected:number,audited_empty:number,missed:number,withdrawn:number,timed_edits:number,mean_ms:number|null}
type Index={trial:Trial|null,images:Sample[],datasets:Dataset[],classes:string[],guide:string}
const props=defineProps<{lab:Lab}>()
const api='/v3/labels'
const states:Record<string,string>={OPEN:'待标注',SECOND:'待独立复核',DISPUTED:'待品控裁定',APPROVED:'已通过',HELD:'待定，暂不入库',WITHDRAWN:'授权已撤回'}
const guide=[
 '只框可见疑点，先排除阴影。疑似霉斑需再次确认。',
 '沿可见凹陷或变色轮廓贴边框选，勿推断损伤时间。',
 '仅覆盖开裂、缺口或破皮区域，分离的裂口分别圈出。',
 '只标可见异物边缘，不外推被遮挡的部分。',
 '对照同批次素材。确认是表皮正常纹理时改用此类。',
 '边缘被遮挡或受强反光影响时转待定，不纳入训练。'
]
const role=ref('reviewer'),lead=computed(()=>role.value==='lead')
const auth=computed(()=>props.lab.auth[role.value])
const busy=ref(false),warn=ref(''),notice=ref(''),stale=ref<Frame>()
const info=ref<Index>(),frame=ref<Frame>(),asset=ref('')
const boxes=ref<Box[]>([]),hints=ref<Box[]>([]),hintId=ref(''),model=ref(''),selected=ref(-1),kind=ref(0)
const reason=ref(''),negative=ref(false),whole=ref(false),layers=ref(true),showHints=ref(false)
const approved=computed(()=>info.value?.images.filter(x=>x.state==='APPROVED').length||0)
const editable=computed(()=>!!frame.value&&(lead.value?frame.value.state==='DISPUTED':(frame.value.state==='OPEN'&&frame.value.can_first)||(frame.value.state==='SECOND'&&frame.value.can_second)))
const active=computed(()=>boxes.value[selected.value])
const latest=computed(()=>frame.value?.history.slice(-2)||[])
const invalid=computed(()=>boxes.value.some(({bbox:b})=>!b.every(Number.isFinite)||b[0]<0||b[1]<0||b[0]>=b[2]||b[1]>=b[3]||b[2]>frame.value!.width||b[3]>frame.value!.height))
const field=ref<HTMLDivElement>()
const drag=ref<{x:number,y:number,index:number,start:number[],mode:string,pointer:number}>()
const pending=ref<{key:string,body:string,elapsed_ms:number}>()
let opened=performance.now()
function copy(list:Box[]){return list.map(b=>({bbox:[...b.bbox],class_id:b.class_id}))}
function choose(i:number){selected.value=i;kind.value=active.value?.class_id??0}
function replace(list:Box[]){boxes.value=copy(list);negative.value=false;layers.value=true;choose(list.length-1)}
function clear(){
 frame.value=undefined;stale.value=undefined;replace([])
 reason.value='';negative.value=false;whole.value=false;showHints.value=false;hints.value=[]
 hintId.value='';model.value='';drag.value=undefined;pending.value=undefined
}
async function refresh(id=asset.value){
 clear();info.value=undefined
 const data:Index=await request(api,auth.value)
 info.value=data
 asset.value=data.images.find(i=>i.authorized&&i.asset_id===id)?.asset_id||data.images.find(i=>i.authorized)?.asset_id||''
 if(!asset.value)return
 const f:Frame=await request(api+'/'+asset.value,auth.value)
 frame.value=f;opened=performance.now()
 const last=f.history.at(-1)
 if(last&&last.revision===f.revision&&f.state!=='DISPUTED'&&f.state!=='SECOND'){
  replace(last.boxes);layers.value=false;whole.value=last.whole;negative.value=last.negative
 }
}
async function run(fn:()=>Promise<void>){
 if(busy.value)return
 busy.value=true;warn.value='';notice.value=''
 try{await fn()}catch(e){
   const text=(e as Error).message
   warn.value='操作未完成。'+text
   if(text.includes('LAYER_OFF')&&frame.value){
    layers.value=false;showHints.value=false;hints.value=[];hintId.value='';model.value='';pending.value=undefined
    whole.value=false;negative.value=false
    warn.value='机位候选策略已变更。已隐藏旧图层，请重新查看原图并人工核对草稿。'
   }
   if(text.includes('HTTP 409')&&frame.value){
    const id=frame.value.asset_id
    try{stale.value=await request(api+'/'+id,auth.value)}catch{clear()}
   }
   if(text.includes('403')||text.includes('404'))clear()
 }finally{busy.value=false}
}
async function load(){await request(api+'/samples',props.lab.auth.lead,{});await refresh()}
async function suggest(){
 const f=frame.value!
 const out=await request(api+'/'+f.asset_id+'/hints',auth.value,{revision:f.revision})
 hints.value=out.boxes;hintId.value=out.hint_id;model.value=out.model_version;showHints.value=true;layers.value=true
 if(!hints.value.length)notice.value='本图未返回候选，请继续人工查看整图。'
}
function accept(box:Box){
 if(!editable.value)return
 replace([...boxes.value,box]);showHints.value=false
}
function remove(){boxes.value.splice(selected.value,1);choose(boxes.value.length-1);negative.value=false;whole.value=false}
function adopt(review:Review){replace(review.boxes);whole.value=review.whole;negative.value=review.negative}
async function save(){
 const f=frame.value!
 const body={asset_id:f.asset_id,source_hash:f.source_hash,source_version:f.source_version,transform_id:f.transform_id,
   revision:f.revision,boxes:copy(boxes.value),action:lead.value?'RESOLVE':'SUBMIT',reason:reason.value.trim(),
   whole:whole.value,negative:negative.value,hint_id:hintId.value||null}
 const serialized=JSON.stringify(body)
 if(pending.value?.body!==serialized)pending.value={body:serialized,key:crypto.randomUUID(),elapsed_ms:Math.min(86400000,Math.round(performance.now()-opened))}
 const out=await request(api+'/'+f.asset_id+'/corrections',auth.value,{...body,elapsed_ms:pending.value.elapsed_ms},pending.value.key)
 await refresh()
 notice.value='已记录第 '+out.revision+' 版意见，'+states[out.state]+'。'
}
async function management(action:string){
 const f=frame.value!
 const paths:Record<string,string>={withdraw:f.asset_id+'/withdraw',policy:'policy',reopen:f.asset_id+'/corrections'}
 const payload=action==='policy'?{enabled:!f.policy.enabled,revision:f.policy.revision,station:f.station,sku:f.sku}:
 {revision:f.revision,action:'REOPEN'}
 await request(api+'/'+paths[action],auth.value,{...payload,reason:reason.value.trim()})
 await refresh();notice.value='设置已更新，请核对可用图层与快照。'
}
async function freeze(){
 await request(api+'/snapshots',auth.value,{})
 await refresh()
 notice.value='快照已冻结，下载前会再核对图像授权与标注版本。'
}
async function download(row:Dataset){
 const r=await fetch(api+'/snapshots/'+row.dataset_id+'.zip',{headers:auth.value,cache:'no-store'})
 if(!r.ok){await refresh();throw Error('该快照不可用，请重新核对版本与授权。')}
 const a=document.createElement('a')
 a.href=URL.createObjectURL(await r.blob());a.download='sim-labels-'+row.dataset_id+'.zip'
 a.click();window.setTimeout(()=>URL.revokeObjectURL(a.href),10000)
}
const clamp=(v:number,min:number,max:number)=>Math.min(max,Math.max(min,v))
function point(e:PointerEvent){
 const r=field.value!.getBoundingClientRect(),f=frame.value!
 return {x:clamp(Math.round((e.clientX-r.left)*f.width/r.width),0,f.width),
         y:clamp(Math.round((e.clientY-r.top)*f.height/r.height),0,f.height)}
}
function begin(e:PointerEvent,index=-1,mode='draw'){
 if(!editable.value||!layers.value||busy.value||drag.value||e.button!==0)return
 const {x,y}=point(e)
 if(index<0){
  boxes.value.push({class_id:kind.value,bbox:[x,y,x,y]})
  index=boxes.value.length-1
 }
 choose(index);negative.value=false
 drag.value={x,y,index,mode,pointer:e.pointerId,start:[...boxes.value[index].bbox]}
 field.value!.setPointerCapture(e.pointerId)
}
function move(e:PointerEvent){
 const d=drag.value
 if(!d||d.pointer!==e.pointerId)return
 const {x,y}=point(e),f=frame.value!
 const [a,b,c,k]=d.start
 let next:number[]
 if(d.mode==='draw')next=[Math.min(x,d.x),Math.min(y,d.y),Math.max(x,d.x),Math.max(y,d.y)]
 else if(d.mode==='resize')next=[a,b,clamp(x,a+1,f.width),clamp(y,b+1,f.height)]
 else{
  const dx=clamp(x-d.x,-a,f.width-c),dy=clamp(y-d.y,-b,f.height-k)
  next=[a+dx,b+dy,c+dx,k+dy]
 }
 boxes.value[d.index].bbox=next
}
function end(e:PointerEvent){
 const d=drag.value
 if(!d||d.pointer!==e.pointerId)return
 if(e.type==='pointerup')move(e)
 else boxes.value[d.index].bbox=d.start
 const [a,b,c,k]=boxes.value[d.index].bbox
 drag.value=undefined
 if(a===c||b===k)remove()
}
function style(box:Box){
 const [l,t,r,b]=box.bbox,{width:w,height:h}=frame.value!
 return {left:100*l/w+'%',top:100*t/h+'%',width:100*(r-l)/w+'%',height:100*(b-t)/h+'%'}
}
function add(){
 const {width:w,height:h}=frame.value!
 accept({class_id:kind.value,bbox:[Math.round(.3*w),Math.round(.3*h),Math.round(.6*w),Math.round(.6*h)]})
}
onMounted(()=>run(()=>refresh()))
</script>
<template>
<section class="label">
 <div class="line">
  <h2>瑕疵标注与独立复核</h2>
  <select data-testid="label-role" aria-label="标注岗位" v-model="role" :disabled="busy" @change="run(()=>refresh())">
   <option value="reviewer">审核员甲</option><option value="inspector">审核员乙</option><option value="lead">品控主管</option>
  </select>
 </div>
 <p>模拟柑橘图集。先看原图，再选择是否显示候选。标注只记录可见现象，无法据此推断发生时间、食用安全或责任。</p>
 <div v-if="info&&!info.images.length" class="actions"><button data-testid="label-init" class="solid" :disabled="busy" @click="run(load)">载入模拟图集</button></div>
 <div v-if="info?.images.length" class="actions">
  <select v-model="asset" :disabled="busy" aria-label="选择标注图片" data-testid="label-asset" @change="run(()=>refresh())">
   <option v-for="s in info.images" :key="s.asset_id" :value="s.asset_id" :disabled="!s.authorized">{{s.asset_id}} · {{s.sample}} · {{!s.authorized?'未授权':states[s.state]}}</option>
  </select>
  <button :disabled="busy" @click="run(()=>refresh())">刷新标注</button>
  <small>已通过 {{approved}} / {{info.images.length}}</small>
 </div>
 <p v-if="notice" role="status" class="notice">{{notice}}</p>
 <p v-if="warn" role="alert" class="warning">{{warn}}</p>
 <div v-if="stale&&frame" class="warning" data-testid="label-conflict">
  <strong v-if="stale.revision!==frame.revision">当前草稿基于 v{{frame.revision}}，服务端已到 v{{stale.revision}}。</strong>
  <strong v-else>标注仍为 v{{frame.revision}}，本次操作未保存。</strong>
  <p>我的边界 {{boxes.map(b=>b.bbox).join(' · ')||'无框'}}。新版本 {{states[stale.state]}}，可见边界 {{stale.history.find(e=>e.revision===stale?.revision)?.boxes.map(b=>b.bbox).join(' · ')||'无或独立复核期间隐藏'}}。</p>
  <div class="actions"><button @click="run(()=>refresh())">舍弃草稿并读取新版</button>
  <button v-if="stale.can_first&&stale.state==='OPEN'&&stale.source_hash===frame.source_hash&&stale.transform_id===frame.transform_id" @click="frame=stale;stale=undefined;hintId='';hints=[];whole=false;negative=false;layers=true;pending=undefined;warn='请逐框比对，再重新保存。'">在新版上核对我的草稿</button></div>
 </div>
</section>
<section class="label" v-if="frame&&info">
 <div class="line"><h2>{{frame.asset_id}}　<span data-testid="label-state">{{states[frame.state]}}</span></h2><small>标注 v{{frame.revision}} · {{frame.station}} · {{frame.batch}}</small></div>
 <p>{{frame.sample}} · {{frame.lighting}} · 正向原图 {{frame.width}} × {{frame.height}} px</p>
 <div class="edit-layout">
  <div>
   <div ref="field" data-testid="label-frame" class="frame" :class="{paint:editable&&layers}"
     @pointerdown.prevent="begin($event)" @pointermove="move" @pointerup="end" @pointercancel="end">
    <img :src="frame.image" alt="模拟柑橘原始图像" :draggable="false"/>
    <template v-if="layers">
     <div v-for="(box,i) in (showHints?hints:[])" :key="'h'+i" class="box hint" :style="style(box)"><b>候选 {{i+1}}</b></div>
     <div v-for="(box,i) in boxes" :key="i" class="box" :class="{selected:i===selected}" :style="style(box)" @pointerdown.stop.prevent="begin($event,i,'move')">
      <b>{{i+1}} {{info.classes[box.class_id]}}</b><span v-if="editable&&selected===i" @pointerdown.stop.prevent="begin($event,i,'resize')"></span>
     </div>
    </template>
   </div>
   <div class="actions">
    <label><input type="checkbox" v-model="layers" data-testid="label-layer"/>显示标注图层</label>
    <button v-if="!lead&&frame.can_first&&frame.state==='OPEN'&&frame.policy.enabled" data-testid="label-hints" @click="run(suggest)" :disabled="busy">查看候选</button>
    <small v-if="!frame.policy.enabled">本机位仅人工标注</small>
   </div>
   <template v-if="hints.length">
    <p>{{model}} · 候选仅供参考</p>
    <div class="actions" v-for="(box,i) in hints" :key="i">
     <span>{{i+1}}　{{info.classes[box.class_id]}} · {{box.confidence?.toFixed(3)}}</span>
     <button data-testid="label-accept" :disabled="busy||boxes.some(b=>JSON.stringify(b.bbox)===JSON.stringify(box.bbox)&&b.class_id===box.class_id)" @click="accept(box)">采纳候选</button>
     <button @click="showHints=!showHints;layers=true">{{showHints?'隐藏候选':'显示候选'}}</button>
    </div>
   </template>
   <details><summary>原图与坐标版本</summary><p>{{frame.sku}} · 图例 {{info.guide}} · 原图 v{{frame.source_version}} · 边界按左上、右下记录，右下端点不计入。</p>
    <p>缩放补边（左、上、右、下）{{frame.transform.padding.join('、')}} px</p>
    <p>原图摘要 {{frame.source_hash}}</p><p>变换编号 {{frame.transform_id}}</p>
   </details>
  </div>
  <div class="inspector">
   <template v-if="editable">
    <p v-if="frame.state==='SECOND'">独立核对全图，前一份意见和模型候选均已隐藏。出现分歧时由品控主管裁定。</p>
    <div v-if="lead" class="actions">
     <button data-testid="label-use-first" @click="adopt(latest[0])">采用初审记录</button>
     <button @click="adopt(latest[1])">采用复核记录</button>
    </div>
    <p>在图上拖动补画框，拖动框体移动，拖动右下角缩放。也可添加后输入像素坐标。</p>
    <div class="actions">
     <select v-model="kind" aria-label="外观类别" data-testid="label-kind" @change="()=>{if(active)active.class_id=kind}">
      <option v-for="(name,i) in info.classes" :key="i" :value="i">{{name}}</option>
     </select>
     <button @click="add" :disabled="busy||boxes.length>=50">添加框</button>
    </div>
    <p>{{guide[kind]}} 相连且无法分隔的区域可用单框。</p>
    <div v-if="boxes.length" class="actions">
     <button v-for="(b,i) in boxes" :key="i" :class="{solid:selected===i}" @click="choose(i);layers=true">{{i+1}} {{info.classes[b.class_id]}}</button>
    </div>
    <div v-if="active" class="coords">
     <label v-for="(name,i) in ['左','上','右','下']" :key="name">{{name}}<input type="number" v-model.number="active.bbox[i]" min="0" :max="i%2?frame.height:frame.width"/></label>
    </div>
    <p v-if="invalid" class="warning">请确认边界在图内，且左小于右、上小于下。</p>
    <button v-if="active" :disabled="busy" data-testid="label-delete" @click="remove">删除选中框</button>
    <label class="check"><input type="checkbox" data-testid="label-whole" v-model="whole" @change="()=>{if(!whole)negative=false}"/>已核对全图</label>
    <label class="check" v-if="!boxes.length"><input type="checkbox" data-testid="label-negative" :disabled="!whole" v-model="negative"/>确认整图无目标</label>
    <p v-if="!boxes.length&&!negative">删除误框后仍需核对全图。未明确确认无目标时，图片将留在待标注队列。</p>
   </template>
   <p v-else-if="!lead&&frame.state==='OPEN'&&!frame.can_first">另一名审核员已查看候选或开始初审。请在初审提交后独立核对。</p>
   <p v-else-if="!lead&&frame.state==='SECOND'">请切换至另一审核员独立复核。只有完整标注或明确确认无目标的图片才能提交复核。</p>
   <p v-else-if="!lead&&frame.state==='DISPUTED'">两名审核员的结果不同。请由品控主管查看记录并裁定。</p>
   <p v-else-if="frame.state==='APPROVED'">已完成复核，可由品控主管生成数据快照。更正前需重新开启审核。</p>
   <p v-else-if="frame.state==='HELD'">存在无法判读的区域。图片保留在待定库，可重新审查。</p>
   <p v-else>请用审核员岗位完成两次独立审核。主管可管理机位提示与图像授权。</p>
   <template v-if="lead||editable">
    <label class="note">核对或变更依据<input v-model.trim="reason" maxlength="160" placeholder="说明观察结果或修改原因" data-testid="label-reason"/></label>
    <button v-if="editable" class="solid" data-testid="label-save" :disabled="busy||!reason||invalid||!!stale||(frame.state!=='OPEN'&&(!whole||(!negative&&!boxes.length)))" @click="run(save)">{{lead?'保存裁定':(whole&&(negative||boxes.length)?'提交复核意见':'保存待核记录')}}</button>
   </template>
   <details v-if="lead"><summary>机位、版本与撤回</summary>
    <p>先在上方填写依据。重新审核和撤回授权会使引用此图的旧快照失效。撤回后本次会话不能重新启用这张图。</p>
    <div class="actions">
     <button v-if="frame.station==='RC-02'" data-testid="label-policy" :disabled="busy||!reason" @click="run(()=>management('policy'))">{{frame.policy.enabled?'停用本机位候选':'启用本机位候选'}}</button>
     <button v-if="['APPROVED','HELD','DISPUTED'].includes(frame.state)" :disabled="busy||!reason" @click="run(()=>management('reopen'))">重新审核</button>
     <button :disabled="busy||!reason" @click="run(()=>management('withdraw'))">撤回图像授权</button>
    </div>
   </details>
  </div>
 </div>
 <h3>修订记录</h3>
 <p v-if="!frame.history.length">尚无当前岗位可查阅的意见。</p>
 <article v-for="e in frame.history" :key="e.revision">
  <b>v{{e.revision}}　{{e.actor}} · {{states[e.state]}}</b>　{{e.reason}}
  <p v-if="e.proposal">当时的候选 {{e.proposal.model_version}} · {{e.proposal.boxes.map(b=>info!.classes[b.class_id]+' ['+b.bbox.join(', ')+']').join('、')||'无'}}</p>
  <p>{{e.boxes.map(b=>info!.classes[b.class_id]+' ['+b.bbox.join(', ')+']').join('、')||(e.negative?'已核实整图无目标':'无框，未确认无目标')}} · {{new Date(e.at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})}}</p>
 </article>
</section>
<section class="label" v-if="lead&&info">
 <details v-if="info.trial"><summary>查看本次标注试用记录</summary>
 <p>在已通过且有授权的图片中，查看过候选的有 {{info.trial.exposed}} 张，其中最终框或类别有变更的有 {{info.trial.corrected}} 张。候选为空的 {{info.trial.audited_empty}} 张中，人工补出目标 {{info.trial.missed}} 张。</p>
 <p>共撤回 {{info.trial.withdrawn}} 张。已通过图片中有 {{info.trial.timed_edits}} 次计时提交，平均用时 {{info.trial.mean_ms===null?'暂无记录':(info.trial.mean_ms/1000).toFixed(1)+' 秒'}}。从浏览器读图到提交计时，含等待时间，只用于联调。</p></details>
 <div class="line"><h2>冻结标注快照</h2><button data-testid="label-freeze" :disabled="busy||!approved" @click="run(freeze)">生成快照</button></div>
 <p>仅纳入授权有效且已通过的照片。互相关联的订单、批次、实物、视频和近重复图整组隔离。划分缺项时，压缩包仅供检查。</p>
 <article v-for="d in info.datasets" :key="d.dataset_id">
  <div class="line"><b>训练 {{d.counts.train}} · 验证 {{d.counts.valid}} · 测试 {{d.counts.test}} · 已确认负样本 {{d.counts.negative}}</b>
  <button data-testid="label-download" :disabled="busy||!d.valid" @click="run(()=>download(d))">{{d.valid?'下载 YOLO 数据包':'已失效'}}</button></div>
  <p>{{d.dataset_hash}}</p>
 </article>
</section>
</template>
<style scoped>
.label,.label *{overflow-wrap:anywhere;min-width:0}
.line,.actions{flex-wrap:wrap;align-items:center}
.actions{margin-top:12px;gap:9px}
.label select{max-width:100%;border:1px solid #c6d2d9;border-radius:7px;padding:9px;background:white;font:inherit;color:#192e3d}
.edit-layout{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(315px,1fr);gap:22px;margin-top:18px}
.frame{position:relative;overflow:hidden;user-select:none;border-radius:8px;background:#102636}
.frame.paint{touch-action:none;cursor:crosshair}
.frame img{display:block;width:100%;pointer-events:none}
.box{position:absolute;border:2px solid #fff;box-shadow:0 0 0 1px #173343;cursor:move}
.box b{position:absolute;left:-2px;top:-2px;transform:translateY(-100%);background:#173343;color:white;white-space:nowrap;font-size:12px;padding:2px 6px}
.box.selected{border-color:#42ffd1}.box.selected b{background:#116e60}
.box.hint{border:2px dashed #ffda65;pointer-events:none}
.box.hint b{background:#6b430a}
.box span{position:absolute;right:-8px;bottom:-8px;width:18px;height:18px;cursor:nwse-resize;border:2px solid white;background:#116e60;border-radius:50%}
.inspector{background:#f4f7f8;padding:16px;border-radius:8px}
.coords{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:10px 0}
.coords input{padding:6px 8px;width:74px}
.note{display:block;margin:12px 0}.note input{display:block;width:100%;margin-top:6px}
.check{margin-top:12px}article{border-top:1px solid var(--edge);padding-top:12px;margin-top:14px}
summary{color:var(--teal);margin-top:14px}
@media(max-width:850px){.edit-layout{grid-template-columns:minmax(0,1fr)}.label{padding:16px}}
</style>
