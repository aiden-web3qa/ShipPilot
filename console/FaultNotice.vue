<script setup lang="ts">
import {computed,onMounted,onUnmounted,ref,watch} from 'vue'
import {request} from './session'
import {can} from './identity'
import {go,route} from './workbench'
import {group,known,type Notice} from './fault'
import {stamp} from './storage'

const props=defineProps<{desk:'risk'|'service',panel:string}>()
const current=ref<Notice>(),failed=ref(false),busy=ref(false)
const manual=computed(()=>props.desk==='risk'?'triage':'docket')
const canReview=computed(()=>props.desk==='risk'?(can('risk')||can('approve')):can('service'))
let timer=0,live=true
async function refresh(){
 if(!live||busy.value)return
 busy.value=true
 try{
  const data:Notice=await request('/fault/status')
  if(!live)return
  if(data?.simulated!==true||!known(data.isolated)||typeof data.assist_paused!=='boolean')throw Error()
  current.value=data
  failed.value=false
 }catch{
  if(live){failed.value=true;current.value=undefined}
 }finally{busy.value=false}
}
function visible(){if(!document.hidden)void refresh()}
watch(()=>[props.panel,props.desk],()=>void refresh())
onMounted(()=>{
 void refresh()
 timer=window.setInterval(visible,15000)
 document.addEventListener('visibilitychange',visible)
})
onUnmounted(()=>{live=false;clearInterval(timer);document.removeEventListener('visibilitychange',visible)})
</script>

<template>
<div v-if="failed||current&&(current.isolated.length||current.assist_paused)" class="manual" data-testid="fault-banner" role="status">
 <div>
  <b v-if="failed">暂时无法核实辅助组件状态，请核对原件并联系值班人员。</b>
  <template v-else-if="current">
   <b v-if="current.isolated.length">已隔离{{group(current.isolated)}}。</b>
   <b v-if="current.assist_paused">辅助分析另受升级与回滚限制。</b>
   <span>{{stamp(current.now).slice(11)}} 更新（北京）</span>
   <p v-if="current.isolated.includes('stamp')">尚未签时的材料请核对原签收凭证，勿标注为已签时。</p>
   <p v-if="current.isolated.includes('graph')">关系查询已切回原有路径，请用原始记录核实线索。</p>
  </template>
  <p v-if="canReview">请在「{{desk==='risk'?'风险复核':'案件与补证'}}」按时限人工核对，核实已有处理记录后再提交，避免重复操作。</p>
  <p v-else>请与售后人员核对原始材料及处理记录，避免重复提交。</p>
 </div>
 <div class="choices">
  <button v-if="canReview&&panel!==manual" data-testid="fault-manual" @click="go(desk,manual,route?.focusId)">前往{{desk==='risk'?'风险复核':'案件与补证'}}</button>
  <button data-testid="fault-recheck" :disabled="busy" @click="refresh">刷新状态</button>
 </div>
</div>
</template>

<style scoped>
.manual{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px 16px;background:#fff7e8;border:1px solid #eed6a7;border-left:4px solid #b7641c;border-radius:8px;padding:14px 16px;font-size:14px;color:#804120;margin-bottom:16px;overflow-wrap:anywhere}
.manual p{margin:3px 0 0;color:#77451a}
.manual span{display:inline-block;font-size:12px;margin-left:5px}
.choices{display:flex;gap:8px;flex-wrap:wrap}
.choices button{font-size:14px;padding:8px 12px}
</style>
