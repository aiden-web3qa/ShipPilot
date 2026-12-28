<script setup lang="ts">
import {computed,onMounted,onUnmounted,ref} from 'vue'
import {request} from './session'
import {stamp} from './storage'
import type {Notice} from './fault'

const path='/v3/timeproof'
const legacy='legacy-10'
const titles={
 INTERNAL_ONLY:'仅内部签收',QUEUED:'已提交，等待签发',TSA_PENDING:'签时超时，待人工重试',
 VERIFIED_SIMULATION:'模拟凭证核验通过',FAILED:'签时未完成',RECHECK_REQUIRED:'凭证需要重新核验'
}
type View={
 simulated:true,third_party:false,selected:string,sources:string[],outstanding:Record<string,keyof typeof titles>,state:keyof typeof titles,
 request_id:string|null,attempts:number,reason:string|null,
 proof:{verified:boolean,issued_at:string,verified_at:string,response_sha256:string}|null,
 source:{evidence_id:string,station_id:string,receipt_verified:boolean,receipt_id:string,
  captured_at:string,received_at:string,manifest_sha256:string}
}
type Action='submit'|'retry'
const source=ref(legacy),current=ref<View>(),busy=ref(false),paused=ref(false)
const error=ref(''),editing=ref<Action>(),confirmed=ref(false)
const action=computed<Action|undefined>(()=>{
 const s=current.value
 if(!s||paused.value||error.value)return
 if(s.state==='INTERNAL_ONLY'&&!s.request_id)return 'submit'
 if((s.state==='TSA_PENDING'||s.state==='FAILED')&&s.request_id)return 'retry'
})
const locked=computed(()=>busy.value||!!editing.value)
const messages:Record<string,string>={
 REQUEST_EXISTS:'此材料已有签时申请，请刷新核对原请求号。',
 TSA_NOT_RETRYABLE:'签时状态已变化，请刷新核对原申请。',
 SOURCE_CHANGED:'签收或清单摘要已变化，请停止重试并核对原件。',
 NOT_VISIBLE:'当前材料不可访问，请核查权限或改选其他材料。',
 SOURCE_REVOKED:'原申请人的授权已变更，请联系管理员。',
 FAULT_STATE:'无法确认签时状态，请刷新核对当前材料和原请求号。',
 SWITCH_ISOLATED:'服务正在隔离，请联系管理员核查版本。',
 FAULT_PROTECTED:'签时服务受限，请联系管理员核对限制。'
}
let live=true,timer=0,polls=0
function cancel(){editing.value=undefined;confirmed.value=false}
async function run(op?:Action){
 if(!live||busy.value)return
 if(op&&(op!==action.value||op!==editing.value||!confirmed.value))return
 if(!op&&editing.value)return
 clearTimeout(timer)
 busy.value=true
 error.value=''
 const evidence_id=source.value
 const before=current.value
 try{
  const status:Notice=await request('/fault/status')
  if(!live)return
  if(!status.simulated||typeof status.stamp_paused!=='boolean'||!Array.isArray(status.isolated))throw Error('FAULT_STATE')
  paused.value=status.stamp_paused||status.isolated.includes('stamp')
  if(op&&paused.value)return
  const data:View=await (op?request(path,{},{action:op,evidence_id}):request(path+'?evidence_id='+encodeURIComponent(evidence_id)))
  if(!live)return
  if(data?.simulated!==true||data.third_party!==false||data.selected!==evidence_id||
    !data.outstanding||!Array.isArray(data.sources)||!data.sources.includes(evidence_id)||data.source?.receipt_verified!==true||
    !Object.hasOwn(titles,data.state)||data.state==='VERIFIED_SIMULATION'&&data.proof?.verified!==true||
    data.state!=='INTERNAL_ONLY'&&!data.request_id||before?.request_id&&before.request_id!==data.request_id||
    before&&before.source.manifest_sha256!==data.source.manifest_sha256)throw Error('FAULT_STATE')
  current.value=data
  if(data.state==='QUEUED'&&!paused.value&&polls++<20)timer=window.setTimeout(()=>void run(),1500)
 }catch(e){
  if(!live)return
  const code=(e as Error).message.split(' ')[0]
  error.value=messages[code]||'结果暂未确认，请刷新核对原签收与请求号，勿重复提交。'
 }finally{
  busy.value=false
  cancel()
 }
}
function load(id=source.value){
 if(locked.value)return
 if(source.value!==id)current.value=undefined
 source.value=id
 polls=0
 void run()
}
function choose(event:Event){load((event.target as HTMLSelectElement).value)}
onMounted(()=>load())
onUnmounted(()=>{live=false;clearTimeout(timer)})
</script>

<template>
<section class="stamps" data-testid="stamp-panel" :aria-busy="busy">
 <div class="line">
  <h2>签收与签时</h2>
  <button :disabled="locked" data-testid="stamp-refresh" @click="load()">刷新状态</button>
 </div>
 <p>先核对签收号和清单摘要，再申请模拟签时。签发时间取实际签发时刻，原签收记录保留。此处使用本机模拟机构，凭证无外部授时效力。</p>
 <p v-if="current&&Object.keys(current.outstanding).length" class="amber">有 {{Object.keys(current.outstanding).length}} 份材料待处理。请在列表前部按状态核对原请求。</p>
 <div class="tools" v-if="current">
  <label for="stamp-source">已签收材料</label>
  <select id="stamp-source" data-testid="stamp-select" :value="source" :disabled="locked" @change="choose">
   <option v-for="id in current.sources" :key="id" :value="id">{{current.outstanding[id]?titles[current.outstanding[id]]+' · ':''}}{{id===legacy?'旧工位模拟样例 · 1.0':id}}</option>
  </select>
 </div>
 <p v-if="error" role="alert" class="warning" data-testid="stamp-error">{{error}}
  <button v-if="source!==legacy" :disabled="locked" @click="load(legacy)">返回样例</button>
 </p>
 <p v-else-if="busy&&!current" role="status">正在核对原材料…</p>
 <p v-if="paused&&!error" class="warning" data-testid="stamp-paused">签时服务暂不可用。请保留原签收和请求号，联系管理员核查。恢复后请刷新，已排队的任务无需重新提交。</p>
 <template v-if="current&&!error">
  <div class="times">
   <div><span>工位采集 · 北京时间</span><strong>{{stamp(current.source.captured_at)}}</strong><span>{{current.source.station_id}}</span></div>
   <div><span>服务端签收 · 北京时间</span><strong>{{stamp(current.source.received_at)}}</strong><span class="ok">原签收核验通过</span></div>
   <div><span>模拟签时 · 北京时间</span>
    <strong role="status" :class="current.proof?'ok':'amber'" data-testid="stamp-status">{{titles[current.state]}}</strong>
    <span v-if="current.proof" data-testid="stamp-issued">{{stamp(current.proof.issued_at)}}</span>
    <span v-else>已尝试 {{current.attempts}} 次</span>
   </div>
  </div>
  <dl>
   <dt>签收号</dt><dd><code>{{current.source.receipt_id}}</code></dd>
   <dt>清单摘要</dt><dd><code>{{current.source.manifest_sha256}}</code></dd>
   <dt>签时请求号</dt><dd><code data-testid="stamp-request">{{current.request_id||'未申请'}}</code></dd>
  </dl>
  <p v-if="current.state==='TSA_PENDING'||current.state==='FAILED'" class="amber">请核查上次签发结果和机构状态，再按原请求号重试。<code>{{current.reason}}</code></p>
  <p v-else-if="current.state==='RECHECK_REQUIRED'" class="amber">请保留原凭证，联系管理员核对摘要和信任记录。<code>{{current.reason}}</code></p>
  <p v-else-if="current.state==='QUEUED'&&!paused">后台正在处理，请稍后刷新查看结果。</p>
  <div class="tools" v-if="action&&!editing">
   <button class="solid" :disabled="busy" :data-testid="'stamp-'+action" @click="editing=action">{{action==='submit'?'申请模拟签时':'按原请求号重试'}}</button>
  </div>
  <form v-if="editing" class="confirm" @submit.prevent="run(editing)">
   <p>{{editing==='submit'?'将提交这份材料的清单摘要。':'仅重试原签时请求，保留原编号。'}}</p>
   <label><input v-model="confirmed" data-testid="stamp-confirm" type="checkbox" :disabled="busy">已核对材料、签收号和{{editing==='retry'?'原请求号':'清单摘要'}}</label>
   <div class="tools">
    <button class="solid" data-testid="stamp-execute" type="submit" :disabled="busy||!confirmed">{{editing==='submit'?'确认申请':'确认重试'}}</button>
    <button type="button" :disabled="busy" @click="cancel">返回</button>
   </div>
  </form>
  <details v-if="current.proof">
   <summary>签时凭证核验记录</summary>
   <p>签时尝试 {{current.attempts}} 次，核验时间 {{stamp(current.proof.verified_at)}}（北京）</p>
   <p>响应摘要　<code>{{current.proof.response_sha256}}</code></p>
  </details>
 </template>
</section>
</template>
<style scoped>
.stamps{min-width:0;overflow-wrap:anywhere;font-size:14px}
.stamps .line,.tools{display:flex;align-items:center;flex-wrap:wrap;gap:10px 14px}
.stamps .line{justify-content:space-between}
.stamps .tools{margin:14px 0}
.stamps button{font-size:14px;min-height:40px;padding:8px 13px}
.stamps select{min-width:0;max-width:100%;padding:8px 10px;background:white;border-radius:6px;border:1px solid #b9cbd3;color:#192f40;font:inherit}
.times{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,208px),1fr));gap:10px;margin:15px 0}
.times div{display:grid;align-content:start;gap:4px;min-width:0;background:#f1f6f7;padding:13px;border-radius:8px}
.times span,.stamps dt{color:#516573;font-size:13px}
.times strong{font-size:16px;font-variant-numeric:tabular-nums}
.stamps .ok{color:var(--teal)}
.stamps .amber{color:#95421c}
.stamps dl{display:grid;grid-template-columns:7em minmax(0,1fr);gap:7px;margin:10px 0}
.stamps dd{margin:0}
.stamps code{font-size:13px;overflow-wrap:anywhere}
.stamps label{gap:8px;line-height:1.6}
.stamps input[type=checkbox]{margin:0;flex:none}
.stamps .confirm{display:grid;gap:10px;grid-template-columns:minmax(0,1fr);padding:14px 18px;border-left:4px solid var(--teal);border-radius:7px;background:#eff8f6}
.stamps .confirm p,.stamps .confirm .tools{margin:0}
.stamps details{border:0;border-top:1px solid #dbe4e6;padding:12px 0 0}
.stamps summary{color:var(--teal)}
@media(max-width:540px){
 .stamps{padding:15px}
 .stamps select{width:100%}
 .stamps dl{grid-template-columns:minmax(0,1fr);gap:3px}
 .stamps dd{margin-bottom:7px}
}
</style>
