<script setup lang="ts">
import {ref, onBeforeUnmount} from 'vue'
import {request} from './session'
const props=defineProps<{kind:string,busy:boolean}>()
const emit=defineEmits<{save:[data:Record<string,unknown>],cancel:[]}>()
const canvas=ref<HTMLCanvasElement>(),stage=ref('SHIP'),cohort=ref(''),permit=ref(''),cloud=ref(false)
const ready=ref(false),masked=ref(false),consent=ref(false),preview=ref<any>(),error=ref(''),sending=ref(false)
let start:number[]|undefined,original:ImageData|undefined,epoch=0,region:Record<string,unknown>|undefined
const masks=ref<number[][]>([]),mode=ref('mask'),crop=ref<number[]>()
function invalidate(){epoch++;preview.value=undefined;region=undefined;masked.value=false;error.value=''}
onBeforeUnmount(()=>{invalidate();original=undefined})
async function load(e:Event){
  invalidate();ready.value=false;original=undefined;crop.value=undefined;masks.value=[];consent.value=false;cloud.value=false
  const input=e.target as HTMLInputElement,file=input.files?.[0],ticket=epoch
  input.value=''
  if(!file)return
  try{
    if(file.size>4194304||!['image/jpeg','image/png'].includes(file.type))throw Error()
    const pic=await createImageBitmap(file)
    try{
      if(epoch!==ticket)return
      if(pic.width*pic.height>12000000||Math.min(pic.width,pic.height)<80)throw Error()
      const c=canvas.value!,ctx=c.getContext('2d')!,scale=Math.min(1,1600/Math.max(pic.width,pic.height))
      c.width=Math.round(pic.width*scale);c.height=Math.round(pic.height*scale)
      ctx.fillStyle='#fff';ctx.fillRect(0,0,c.width,c.height);ctx.drawImage(pic,0,0,c.width,c.height)
      original=ctx.getImageData(0,0,c.width,c.height);ready.value=true
    }finally{pic.close()}
  }catch{if(epoch===ticket)error.value='请选用 4 MB 以内的 JPEG 或 PNG，最多 1200 万像素，短边至少 80 像素。'}
}
function paint(temp?:number[]){
  if(!original)return
  const c=canvas.value!,ctx=c.getContext('2d')!
  ctx.putImageData(original,0,0)
  ctx.fillStyle='#000'
  for(const [x,y,w,h] of masks.value)ctx.fillRect(x,y,w,h)
  for(const r of [crop.value,temp])if(r){
    ctx.strokeStyle='#12c2af';ctx.lineWidth=4;ctx.strokeRect(r[0],r[1],r[2],r[3])
  }
}
function point(e:PointerEvent){
  const c=canvas.value!,r=c.getBoundingClientRect()
  return [Math.max(0,Math.min(c.width,Math.round((e.clientX-r.left)*c.width/r.width))),Math.max(0,Math.min(c.height,Math.round((e.clientY-r.top)*c.height/r.height)))]
}
function begin(e:PointerEvent){
  if(sending.value||props.busy||!ready.value||!e.isPrimary)return
  invalidate();canvas.value!.setPointerCapture(e.pointerId);start=point(e)
}
function move(e:PointerEvent,done=false){
  if(!start||!e.isPrimary)return
  const [x,y]=point(e),[a,b]=start,box=[Math.min(x,a),Math.min(y,b),Math.abs(a-x),Math.abs(b-y)]
  if(!done){paint(box);return}
  start=undefined
  if(mode.value==='crop'){
    if(Math.min(box[2],box[3])>=80)crop.value=box
    else error.value='裁切范围太小，短边至少 80 像素。'
  }else if(box[2]&&box[3])masks.value.push(box)
  paint()
}
function reset(){invalidate();masks.value=[];crop.value=undefined;paint()}
async function check(){
  if(!original||sending.value||!masked.value||!consent.value||start)return
  const ticket=epoch
  sending.value=true;error.value=''
  try{
    const out=document.createElement('canvas'),[x,y,w,h]=crop.value||[0,0,original.width,original.height]
    out.width=w;out.height=h
    const ctx=out.getContext('2d')!
    ctx.putImageData(original,-x,-y)
    ctx.fillStyle='#000'
    for(const [a,b,l,t] of masks.value)ctx.fillRect(a-x,b-y,l,t)
    const body={image:out.toDataURL('image/jpeg',0.92).split(',')[1],crop:[0,0,100,100],masks:[]}
    const data=await request('/samples/preview',{},body)
    if(ticket===epoch){region=body;preview.value=data}
  }catch{if(ticket===epoch)error.value='预览失败，请确认图片尺寸、权限和网络连接。'}
  finally{sending.value=false}
}
function save(){
  if(!preview.value||!masked.value||!consent.value||!region)return
  emit('save',{region,kind:props.kind,stage:stage.value,cohort:cohort.value,permit:props.kind==='REAL'?permit.value:'DEMO',
    cloud:cloud.value,masked:true,consent:true,fingerprint:preview.value.fingerprint})
}
</script>
<template>
<form class="intake" @submit.prevent="save">
  <fieldset :disabled="busy||sending">
    <legend>录入{{kind==='REAL'?'真实':'模拟'}}样本</legend>
    <p>仅选用已获授权的静态 JPEG 或 PNG。先在本机用鼠标或手指拖出矩形，遮住人脸、地址、条码和订单号。预览时只上传处理后的区域。</p>
    <div class="controls">
      <label>作业环节<select v-model="stage"><option value="SHIP">发货</option><option value="RETURN">退货</option><option value="SERVICE">售后</option></select></label>
      <label>匿名批次<input required pattern="LOT-[A-F0-9]{10}" placeholder="LOT-0123456789" v-model.trim="cohort"></label>
      <label v-if="kind==='REAL'">授权凭证编号<input required pattern="AUTH-[A-F0-9]{10}" placeholder="AUTH-0123456789" v-model.trim="permit"></label>
    </div>
    <p>编号后缀为 10 位数字或大写 A 至 F。同批实物的不同视角请用同一批次，避免跨组。请勿填写真实单号。</p>
    <input aria-label="选择图片" type="file" accept="image/jpeg,image/png" @change="load">
    <div v-if="ready" class="controls">
      <label><input type="radio" value="mask" v-model="mode">涂黑隐私</label>
      <label><input type="radio" value="crop" v-model="mode">裁切取景</label>
      <button type="button" @click="reset">重置选区</button><span>已遮挡 {{masks.length}} 处</span>
    </div>
    <canvas v-show="ready" ref="canvas" @pointerdown="begin" @pointermove="move($event)" @pointerup="move($event,true)" @pointercancel="start=undefined;paint()"/>
    <label><input type="checkbox" v-model="consent">已核实来源、入库授权和样本类型</label>
    <label><input type="checkbox" v-model="masked">已检查图中无可识别的个人信息和单据编号</label>
    <label><input type="checkbox" v-model="cloud">另有授权允许将脱敏图发往云端 AI（入库后仍须单独确认）</label>
    <p v-if="error" role="alert">{{error}}</p>
    <div v-if="preview"><b>入库预览</b><img :src="'data:image/jpeg;base64,'+preview.image" alt="待入库区域"></div>
    <div class="controls">
      <button type="button" @click="emit('cancel')">取消录入</button>
      <button v-if="!preview" type="button" :disabled="!masked||!consent||!ready" @click="check">预览脱敏图</button>
      <button v-else class="primary" :disabled="!masked||!consent">确认入库</button>
    </div>
  </fieldset>
</form>
</template>
<style scoped>
fieldset{min-width:0;margin:0;padding:16px;border:1px solid #adcbc7;border-radius:12px;background:white}
legend{font-size:17px;font-weight:650;color:#125954}label{display:block;margin:8px 0}
.controls{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
canvas,img{display:block;max-width:100%;max-height:420px;margin:10px auto;touch-action:none;cursor:crosshair}
input,select{max-width:100%;box-sizing:border-box}input[type=checkbox],input[type=radio]{width:auto;margin-right:6px}
.controls input:not([type=radio]),.controls select{display:block;margin-top:4px}
[role=alert]{color:#93371e}
</style>
