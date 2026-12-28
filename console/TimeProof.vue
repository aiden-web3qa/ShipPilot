<script setup lang="ts">
import {ref,onMounted,onUnmounted} from 'vue'
import {request,type Lab} from './session'

const {lab}=defineProps<{lab:Lab}>()
const path='/v3/timeproof'
type View={
 selected:string,sources:string[],state:string,request_id:string|null,attempts:number,reason:string|null,
 proof:{issued_at:string,verified_at:string,issuer:string,policy:string,root_sha256:string,response_sha256:string}|null,
 source:{schema_version:string,manifest_sha256:string,received_at:string,captured_at:string,monotonic_known:boolean|null,
  clock_status:string,gap_count:number|null,key_id:string,receipt_id:string,purpose:string,station_id:string},
 history:{at:string,action:string,result:string}[],rotation:Record<string,string>|null
}
const labels:Record<string,string>={INTERNAL_ONLY:'仅内部签收',TSA_PENDING:'模拟机构超时，等待重试',QUEUED:'等待后台签发',VERIFIED_SIMULATION:'模拟凭证核验通过',FAILED:'签时未完成',RECHECK_REQUIRED:'凭证需重新核对'}
const actions:Record<string,string>={timeout:'模拟超时',submit:'提交摘要',retry:'恢复重试',verify:'复验原凭证',issue:'后台签发',mismatch:'故意更换核对摘要'}
const now=ref<View>(),id=ref('legacy-10'),error=ref(''),busy=ref(false)
let timer=0,ended=false
function fmt(t?:string){return t?new Date(t).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'尚未签发'}
async function run(action=''){
 if(ended||busy.value)return
 clearTimeout(timer)
 busy.value=true;error.value=''
 const auth=lab.auth.lead
 try{
   if(action==='download'){
     const resp=await fetch(path+'/'+encodeURIComponent(id.value)+'/bundle',{headers:auth,cache:'no-store'})
     if(!resp.ok)throw Error('凭证不可下载，请刷新后复核授权和签时状态。')
     const addr=URL.createObjectURL(await resp.blob())
     const a=document.createElement('a')
     a.href=addr;a.download='simulated-timestamp.zip';a.click()
     setTimeout(()=>URL.revokeObjectURL(addr),1500)
     return
   }
   const data:View=await (action?request(path,auth,{action,evidence_id:id.value}):request(path+'?evidence_id='+encodeURIComponent(id.value),auth))
   if(!ended&&data.selected===id.value)now.value=data
   if(!ended&&data.state==='QUEUED')timer=window.setTimeout(()=>run(),750)
 }catch(e){error.value=(e as Error).message;now.value=undefined}
 finally{busy.value=false}
}
function change(e:Event){
 id.value=(e.target as HTMLSelectElement).value
 now.value=undefined
 void run()
}
onMounted(()=>run())
onUnmounted(()=>{ended=true;clearTimeout(timer)})
</script>
<template>
<section data-testid="timeproof" class="proof">
 <div class="line"><h2>签收与模拟签时</h2><small>RFC 3161 · 本机演练</small></div>
 <p>先核验服务端签收，再单独提交清单摘要。演练机构与证书只在本次会话有效，不具备外部授时效力。</p>
 <div class="actions">
 <select v-if="now" aria-label="签时材料" :disabled="busy" :value="id" @change="change">
 <option v-for="entry in now.sources" :key="entry" :value="entry">{{entry==='legacy-10'?'旧工位补传样例 · 1.0':'一期已签收材料 · '+entry}}</option></select>
 <button :disabled="busy" @click="run()">刷新签时状态</button>
 <button v-if="!now" :disabled="busy" @click="id='legacy-10';run()">重载旧版样例</button>
 </div>
 <p v-if="error" role="alert" class="warning">{{error}}</p>
 <template v-if="now">
 <div class="times">
 <article><small>工位采集 · 北京时间</small><b>{{fmt(now.source.captured_at)}}</b><p>{{now.source.station_id}} · 校时 {{now.source.clock_status}} · 录像缺口 {{now.source.gap_count??'未知'}}</p></article>
 <article><small>服务端签收</small><b>{{fmt(now.source.received_at)}}</b><p>签收有效 · {{now.source.key_id}}</p></article>
 <article><small>签时机构 · 模拟</small><b>{{fmt(now.proof?.issued_at)}}</b><p :data-testid="now.proof?'tp-verified':'tp-state'" role="status">{{labels[now.state]}} {{now.reason}}</p></article>
 </div>
 <p>原清单 v{{now.source.schema_version}} · 只读投影 v1.1 · {{now.source.monotonic_known?'有设备时钟记录':'单调时间未知'}} · 签时尝试 {{now.attempts}} 次</p>
 <p>清单 SHA-256　<code>{{now.source.manifest_sha256}}</code></p>
 <div class="actions">
 <template v-if="now.state==='INTERNAL_ONLY'">
 <button data-testid="tp-submit" class="solid" :disabled="busy" @click="run('submit')">提交模拟签时</button>
 <button data-testid="tp-timeout" :disabled="busy" @click="run('timeout')">模拟机构超时</button>
 </template>
 <button data-testid="tp-retry" v-if="['FAILED','TSA_PENDING'].includes(now.state)" class="solid" :disabled="busy" @click="run('retry')">恢复并重试</button>
 <template v-if="now.proof">
 <button data-testid="tp-verify" :disabled="busy" @click="run('verify')">复验同一凭证</button>
 <button data-testid="tp-mismatch" :disabled="busy" @click="run('mismatch')">试验摘要不符</button>
 <button data-testid="tp-export" class="solid" :disabled="busy" @click="run('download')">下载模拟验证包</button>
 </template>
 </div>
 <p data-testid="tp-rejected" v-if="now.history[0]?.result==='TSA_DIGEST'" class="warning">对照摘要不符，已拒绝本次核验。原清单与原凭证仍保留。</p>
 <p v-if="now.state==='TSA_PENDING'">原签收照常有效。恢复后按原请求号重试，签发时间取实际签发时刻。</p>
 <p v-if="now.rotation">旧版密钥复验 · 历史公钥 {{now.rotation.original}}，换用新密钥 {{now.rotation.wrong}}，未知编号 {{now.rotation.unknown}}，信任区间不明 {{now.rotation.uncertain}}。</p>
 <details><summary>凭证与操作明细</summary>
 <p>签收号 {{now.source.receipt_id}}　请求号 {{now.request_id||'未提交'}}</p>
 <template v-if="now.proof">
 <p>签发方 {{now.proof.issuer}} · 策略 {{now.proof.policy}} · 最近复验 {{fmt(now.proof.verified_at)}}</p>
 <p>模拟信任根 SHA-256　<code>{{now.proof.root_sha256}}</code></p><p>签时响应 SHA-256　<code>{{now.proof.response_sha256}}</code></p>
 </template>
 <p v-for="(item,i) in now.history" :key="i">{{fmt(item.at)}} · {{actions[item.action]}} · {{item.result}}</p>
 </details>
 </template>
</section>
</template>
<style scoped>
.proof{overflow-wrap:anywhere;min-width:0}
.actions,.line{flex-wrap:wrap}
.actions,.times,details{margin-top:16px}
.times{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,225px),1fr));gap:12px}
.times article{min-width:0;padding:16px;background:#f3f7f8;border-radius:8px}.times b{display:block;margin-top:7px}
select{max-width:100%;font:inherit;border:1px solid #c6d2d9;border-radius:7px;padding:8px;background:white;color:inherit}
summary{color:var(--teal)}
</style>
