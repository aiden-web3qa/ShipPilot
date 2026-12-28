<script setup lang="ts">
import {computed,onMounted,onUnmounted,ref} from 'vue'
import {request} from './session'
import type {Principal} from './identity'
import {bytes,explain,kind,labels,resultText,stamp,verb,type Action,type Decision,type StorageState} from './storage'

const props=defineProps<{user:Principal}>()
const status=ref<StorageState>(),selected=ref(''),running=ref<Action|'load'>(),notice=ref(''),error=ref('')
const decision=ref<Decision>(),reason=ref(''),understood=ref(false),refreshed=ref('')
const busy=computed(()=>!!running.value)
const list=computed(()=>[...status.value?.backups||[]].sort((a,b)=>Date.parse(b.at)-Date.parse(a.at)))
const used=computed(()=>list.value.reduce((n,item)=>n+item.bytes,0))
const chosen=computed(()=>list.value.find(b=>b.id===selected.value))
const pending=computed(()=>status.value?.pending)
const report=computed(()=>chosen.value?.drill)
const proceed=computed(()=>!!chosen.value?.eligible&&report.value?.consistent===true)
const same=computed(()=>pending.value?.actor===props.user.username)
const validReason=computed(()=>{
 const text=reason.value.trim()
 return [...text].length>=4&&text.length<=200&&!/[\p{C}\p{Zl}\p{Zp}]/u.test(text)
})
const fieldsOK=computed(()=>validReason.value&&understood.value)
const reasonField=ref<HTMLTextAreaElement>()
const feedback=ref<HTMLElement>()
const blocked=computed(()=>busy.value||!!error.value||!!decision.value)
let live=true,timer=0

function close(){decision.value=undefined;reason.value='';understood.value=false}
function take(id:string){
 if(busy.value||decision.value)return
 selected.value=id
 notice.value=''
}
function prompt(kind:Decision){
 if(blocked.value)return
 close()
 if(kind!=='request'&&pending.value)selected.value=pending.value.id
 decision.value=kind
 notice.value=''
 window.requestAnimationFrame(()=>reasonField.value?.focus())
}
function update(next:StorageState,action?:Action){
 const known=new Set(list.value.map(item=>item.id))
 if(next.pending?.id!==pending.value?.id||next.pending?.approved!==pending.value?.approved)notice.value=''
 status.value=next
 const created=action==='backup'?list.value.find(b=>b.kind==='manual'&&!known.has(b.id)):undefined
 if(created)selected.value=created.id
 else if(next.pending&&action!=='verify'&&action!=='drill')selected.value=next.pending.id
 else if(!chosen.value)selected.value=list.value[0]?.id||''
 refreshed.value=stamp(new Date().toISOString())
}
async function run(action?:Action,quiet=false){
 if(busy.value||!live)return
 if(action&&error.value)return
 if(decision.value&&(!action||action!==decision.value||!fieldsOK.value))return
 if(action&&action!=='backup'&&!selected.value)return
 if(action==='request'&&(!proceed.value||pending.value))return
 if(action==='approve'&&(!proceed.value||same.value||!pending.value||pending.value.approved))return
 running.value=action||'load'
 if(!quiet)notice.value=''
 error.value=''
 try{
   const body=action?{action,...(action==='backup'?{}:{id:selected.value}),...(decision.value?{reason:reason.value.trim()}:{})}:undefined
   const response:StorageState=await request('/storage/'+(action?'actions':'state'),{},body)
   if(!live)return
   update(response,action)
   if(action){notice.value=resultText[action];close()}
 }catch(err){
   if(!live)return
   error.value=explain((err as Error).message)
   close()
 }finally{
   running.value=undefined
   if(!quiet&&(action||error.value))window.requestAnimationFrame(()=>feedback.value?.scrollIntoView({block:'nearest'}))
 }
}
onMounted(()=>{
 void run()
 timer=window.setInterval(()=>{
   if(!document.hidden&&!decision.value&&!busy.value&&!error.value)void run(undefined,true)
 },30000)
})
onUnmounted(()=>{live=false;window.clearInterval(timer)})
</script>

<template>
<div class="storage" data-testid="storage" :aria-busy="busy">
 <div class="toolbar">
  <p>{{refreshed?'上次刷新 '+refreshed:'正在连接备份服务'}}　北京时间</p>
  <div class="controls">
   <button data-testid="storage-refresh" :disabled="busy||!!decision" @click="run()">刷新</button>
   <button data-testid="storage-backup" class="solid" :disabled="blocked||!status||!!pending" @click="run('backup')">
    {{running==='backup'?'正在备份…':'立即备份'}}
   </button>
  </div>
 </div>
 <div ref="feedback" aria-live="polite">
 <p v-if="error" data-testid="storage-error" role="alert" class="warning">{{error}} 请刷新状态后再操作。</p>
 <p v-else-if="running&&running!=='load'" class="notice" role="status">{{labels[running]}}进行中，请保留启动窗口。</p>
 <p v-else-if="notice" class="notice" role="status" data-testid="storage-result">{{notice}}</p>
 </div>
 <template v-if="status">
  <section class="coverage" data-testid="storage-summary">
   <div class="headline">
    <svg viewBox="0 0 48 48" width="44" height="44" fill="none" aria-hidden="true">
     <path d="M5 10l16-7 16 7-16 7z" fill="#bde5dc"/><path d="M5 10v20l16 8V17z" fill="#79c6b5"/>
     <path d="M21 17l16-7v20l-16 8z" fill="#268f81"/><path d="M12 7l16 7v8" stroke="#fff" stroke-width="2"/>
     <circle cx="35" cy="33" r="11" :fill="status.healthy?'#08665e':'#994922'" stroke="#fff" stroke-width="2"/>
     <path :d="status.healthy?'M30 33l3.5 3.5 6-7':'M35 27v7m0 3v2'" stroke="#fff" stroke-width="2"/>
    </svg>
    <div><h2>{{error?'连接待确认':status.healthy?'备份服务正常':'备份服务需要检查'}}</h2>
      <p>最近自动备份　{{stamp(status.last_auto)}}</p></div>
   </div>
   <dl>
    <div><dt>自动备份</dt><dd>每 {{status.interval_minutes}} 分钟</dd></div>
    <div><dt>手动与自动</dt><dd>各留 {{status.keep}} 份</dd></div>
    <div><dt>副本占用</dt><dd>{{bytes(used)}}</dd></div>
    <div><dt>可用空间</dt><dd>{{bytes(status.free_bytes)}}</dd></div>
   </dl>
   <div class="location">
    <span>当前数据版本编号 <code>{{status.active}}</code></span><span>数据库版本 {{status.version}}</span>
    <span>{{status.external?'已配置其他备份目录，请确认副本在独立介质':'本机备份，无法防范整机损坏'}}</span>
   </div>
   <p v-if="status.last_error" class="warning" role="alert">最近异常　{{explain(status.last_error)}}</p>
  </section>
  <section v-if="pending" class="pending" data-testid="storage-pending">
   <h2>{{pending.approved?'恢复已批准，等待重启':'待另一位管理员复核'}}</h2>
   <p>申请人 <b>{{pending.actor}}</b>　{{stamp(pending.at)}} 提交　有效期至 {{stamp(pending.expires)}}</p>
   <p>备份编号 <code>{{pending.id}}</code></p>
   <p>申请原因　{{pending.reason}}</p>
   <p v-if="pending.approved"><b>{{pending.approver?.username}}</b> 已批准。请在有效期内退出启动程序并重启，重新登录后核对恢复记录。当前账号和岗位授权将保留。</p>
   <p v-else-if="same">你是本次申请人。请另一位账号安全管理员登录，在本页核对备份和演练结果。</p>
   <p v-else>请核对下方的恢复点和演练结果，确认所选副本与恢复申请一致。</p>
   <div v-if="!decision" class="controls">
    <button v-if="!pending.approved&&!same" class="solid" data-testid="storage-approve" :disabled="blocked||!proceed||pending.id!==selected" @click="prompt('approve')">复核并批准</button>
    <button data-testid="storage-cancel" :disabled="blocked" @click="prompt('cancel')">取消恢复</button>
   </div>
  </section>
  <section class="points">
   <div class="index">
    <h2>恢复点 <span>{{list.length}} 份</span></h2>
    <div class="ledger" aria-label="选择备份">
     <button v-for="b in list" :key="b.id" :data-backup="b.id" :aria-pressed="selected===b.id" :disabled="busy||!!decision||!!pending&&b.id!==pending.id" @click="take(b.id)">
      <strong>{{stamp(b.at)}}</strong>
      <span>{{kind(b.kind)}}　{{bytes(b.bytes)}}</span>
      <span class="tagline">{{b.drill?b.drill.consistent?'演练一致':'演练有差异':b.verified_at?'已验证':'待验证'}}</span>
      <code>{{b.id}}</code>
     </button>
    </div>
    <p v-if="!list.length">暂无备份。可以立即备份，也可等待下一轮自动备份。</p>
   </div>
   <div class="inspector">
    <template v-if="chosen">
     <h2>{{kind(chosen.kind)}} <span>{{stamp(chosen.at)}}</span></h2>
     <p>备份编号 <code data-testid="storage-id">{{chosen.id}}</code></p>
     <p>最近验证　{{stamp(chosen.verified_at)}}</p>
     <div class="controls">
      <button data-testid="storage-verify" :disabled="blocked||!!pending" @click="run('verify')">验证备份</button>
      <button data-testid="storage-drill" :disabled="blocked||!!pending" @click="run('drill')">恢复演练</button>
     </div>
     <div class="report" v-if="report" data-testid="storage-drill-report">
      <h3 :class="{bad:!report.consistent}">{{report.consistent?'演练核对一致':'存在差异，无法申请恢复'}}</h3>
      <p>{{stamp(report.at)}}　耗时 {{report.seconds.toLocaleString('zh-CN')}} 秒</p>
      <dl>
        <div><dt>订单</dt><dd>{{report.orders}} 笔</dd></div>
        <div><dt>售后</dt><dd>{{report.cases}} 单</dd></div>
        <div><dt>证据</dt><dd>{{report.evidence}} 份</dd></div>
        <div><dt>回执</dt><dd>{{report.receipts}} 份</dd></div>
        <div><dt>文件</dt><dd>{{report.files}} 个</dd></div>
        <div><dt>冻结中</dt><dd>{{report.holds}} 条</dd></div>
      </dl>
      <p data-testid="storage-audit">审计记录共 {{report.audit}} 条，模拟锚点覆盖 {{report.anchored}} 条。</p>
     </div>
     <p v-else>验证用于检查备份完整性。恢复演练在隔离目录核对副本，不会切换当前业务库。</p>
     <p v-if="!chosen.eligible" class="warning" data-testid="storage-newer">该恢复点与当前业务状态不一致，不能直接覆盖。请先核查新增记录并创建新备份。</p>
     <template v-if="!pending&&!decision">
      <button class="request" data-testid="storage-request" :disabled="blocked||!proceed" @click="prompt('request')">申请恢复</button>
      <p v-if="!report?.consistent">恢复前须先完成演练并核对一致。</p>
     </template>
    </template>
    <p v-else-if="pending">请核实该申请对应的备份是否仍然可用。</p>
    <p v-else>选择一个恢复点后，可在此验证备份、查看演练结果和申请恢复。</p>
    <form v-if="decision" @submit.prevent="run(decision)" class="decision">
     <h3>{{labels[decision]}}</h3>
     <p>{{decision==='request'?'申请通过后须重启工作台才能切换到该副本。请安排另一名管理员独立复核。':decision==='approve'?'批准后将在重启时恢复所选副本，原数据将保留为回退副本。':'取消后重启将继续使用当前业务数据。'}}</p>
     <label>操作原因
      <textarea ref="reasonField" v-model="reason" data-testid="storage-reason" required rows="2" minlength="4" maxlength="200" :disabled="busy" placeholder="填写 4 至 200 字原因，勿录入个人信息"/>
     </label>
     <p v-if="reason&&!validReason" role="alert" class="warning">请在一行内填写 4 至 200 字可打印的操作原因。</p>
     <label class="confirm"><input v-model="understood" data-testid="storage-confirm" type="checkbox" :disabled="busy">我已核对备份编号、时间及本次操作影响</label>
     <div class="controls">
      <button type="submit" class="solid" data-testid="storage-submit" :disabled="busy||!fieldsOK">确认{{labels[decision]}}</button>
      <button type="button" :disabled="busy" @click="close">返回</button>
     </div>
    </form>
   </div>
  </section>
  <section class="events">
   <h2>备份与恢复记录</h2>
   <p v-if="!status.events.length">暂无操作记录。</p>
   <div class="trail" v-for="(e,i) in status.events" :key="i">
    <time>{{stamp(e.at)}}</time><b>{{e.action==='backup'?kind(e.reason):verb(e.action)}}</b><span>{{e.actor==='system'?'系统':e.actor}}</span>
    <div><code v-if="e.id">{{e.id}}</code><p v-if="e.reason&&e.action!=='backup'">{{e.action==='failed'?explain(e.reason):e.reason}}</p></div>
   </div>
  </section>
 </template>
</div>
</template>
<style scoped src="./storage.css"></style>
