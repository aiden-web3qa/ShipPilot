<script setup lang="ts">
import {computed,onUnmounted,ref} from 'vue'
import {client,invalidate,pollingAllowed,principal,snapshotSignal} from './identity'
import {bytes,fileLabel,type ChainRow,type RecordFile} from './chain'

const props=defineProps<{station:string,row:Pick<ChainRow,'files'|'attempt'|'parcel'>,dossier?:Record<string,string>,auth:Record<string,string>}>()
const loading=ref(''),problem=ref(''),media=ref(''),caption=ref(''),picture=ref(false)
let pending=new AbortController()
const previews=computed(()=>props.row.files
 .filter(f=>/^(?:(?:clips|intake)\/)?(?:top|side)\.ts$/.test(f.name))
 .map(f=>({name:'previews/'+(f.name.includes('intake/')?'intake-':'')+f.name.split('/').pop()!.replace('.ts','.mp4')})))
const technical=ref(false)
const files=computed(()=>props.row.files.filter(f=>f.name.endsWith('.json')===technical.value)
 .sort((a,b)=>Number(!a.name.endsWith('.ts'))-Number(!b.name.endsWith('.ts'))||Number(!a.name.startsWith('intake/'))-Number(!b.name.startsWith('intake/'))))
const image=(name:string)=>/\.(jpg|jpeg|png|webp)$/i.test(name)
function close(){
 if(media.value)URL.revokeObjectURL(media.value)
 media.value=''
}
async function open(file:Pick<RecordFile,'name'> & {bytes?:number},preview:boolean){
 if(loading.value||!pollingAllowed())return
 pending=new AbortController()
 const owner=principal.value
 const stale=()=>pending.signal.aborted||!pollingAllowed()||owner!==principal.value
 const signal=snapshotSignal()
 const stop=()=>pending.abort()
 signal.addEventListener('abort',stop,{once:true})
 problem.value=''
 loading.value=file.name
 try{
  const params=new URLSearchParams(props.dossier?{...props.dossier,name:file.name}:{station:props.station,attempt:props.row.attempt,name:file.name})
  const response=await fetch((props.dossier?'/dossier/file?':'/chain/file?')+params,{cache:'no-store',headers:{...props.auth,...client()},signal:pending.signal})
  if(stale())return
  if(response.status===401){invalidate();return}
  if(!response.ok)throw Error()
  const blob=await response.blob()
  if(stale())return
  if((file.bytes!==undefined&&blob.size!==file.bytes)||!blob.size)throw Error()
  if(preview){
   close()
   picture.value=image(file.name)
   caption.value=fileLabel(file.name)
   media.value=URL.createObjectURL(picture.value?blob:blob.slice(0,blob.size,'video/mp4'))
  }else{
   const el=document.createElement('a')
   const url=URL.createObjectURL(blob)
   el.href=url
   el.download=props.row.parcel+'-'+file.name.replaceAll('/','-')
   el.click()
   window.setTimeout(()=>URL.revokeObjectURL(url),30000)
  }
 }catch{
  if(!stale())problem.value='文件读取失败，请确认采集机在线、文件完整且当前账号仍有权限，再重试。'
 }finally{
  signal.removeEventListener('abort',stop)
  loading.value=''
 }
}
onUnmounted(()=>{pending.abort();close()})
</script>
<template>
 <div class="proof" data-testid="chain-files">
  <h3>留证文件 · {{row.files.length}}</h3>
  <p v-if="problem" role="alert">{{problem}}</p>
  <div class="actions">
   <button v-for="file in previews" :key="file.name" :data-preview="file.name" :disabled="!!loading" @click="open(file,true)">{{loading===file.name?'读取中…':fileLabel(file.name)}}</button>
  </div>
  <div v-if="media" class="player">
   <div class="line"><b>{{caption}}</b><button type="button" @click="close">关闭预览</button></div>
   <img v-if="picture" :src="media" :alt="caption" @error="problem='图片无法显示，请下载核对。'">
   <video v-else :key="media" data-testid="chain-video" :src="media" controls playsinline preload="metadata" @error="problem='当前浏览器无法播放，请下载后核对。'"></video>
  </div>
  <div class="switch" aria-label="文件分类">
   <button type="button" :aria-pressed="!technical" @click="technical=false">原片与照片</button>
   <button type="button" :aria-pressed="technical" @click="technical=true">清单与技术文件</button>
  </div>
  <div class="files">
  <div v-for="file in files" :key="file.name" class="item">
   <div class="line">
    <span>{{fileLabel(file.name)}} <small>{{bytes(file.bytes)}}</small></span>
    <div class="actions">
     <button v-if="image(file.name)||file.name.endsWith('.mp4')" :data-preview="file.name" :aria-label="'查看'+fileLabel(file.name)" :disabled="!!loading" @click="open(file,true)">{{image(file.name)?'看图':'回放'}}</button>
     <button :data-download="file.name" :aria-label="'下载'+fileLabel(file.name)" :disabled="!!loading" @click="open(file,false)">{{loading===file.name?'读取中…':'下载'}}</button>
    </div>
   </div>
   <details><summary>文件校验值</summary><code>{{file.name}} · SHA-256 {{file.sha256}}</code></details>
  </div>
  </div>
 </div>
</template>
<style scoped>
.proof{margin-top:16px;border-top:1px solid var(--edge);padding-top:14px}
h3{margin:0 0 8px;font-size:16px}
.line,.actions{display:flex;align-items:center;gap:6px;flex-wrap:wrap}
.line{justify-content:space-between}
.switch{display:flex;flex-wrap:wrap;gap:6px;margin-top:16px}
.switch button[aria-pressed=true]{color:white;background:#096b63;border-color:#096b63}
.files{max-height:364px;overflow-y:auto;overscroll-behavior:contain;padding-right:6px}
.files .item .line{gap:4px}
.files .item>details{background:none;border:0;padding:0;margin:0}
.files code{overflow-wrap:anywhere}
.item{padding:8px 0;border-bottom:1px dashed var(--edge)}
small,details{color:#516875;font-size:13px}
summary{cursor:pointer;width:fit-content}
button{background:#fff;border:1px solid #b0c8cc;border-radius:6px;padding:6px 12px;font-size:14px;color:var(--teal)}
button:hover{background:#eef8f7}
.player{margin:10px 0;background:#eff6f6;padding:12px;border-radius:8px}
video,img{display:block;max-width:100%;width:100%;max-height:360px;object-fit:contain;background:#132d3b;margin-top:8px}
[role=alert]{color:#a23521}
</style>
