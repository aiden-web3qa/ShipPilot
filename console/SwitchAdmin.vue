<script setup lang="ts">
import {computed,nextTick,onMounted,onUnmounted,ref} from 'vue'
import type {Principal} from './identity'
import {request} from './session'
import {stamp} from './storage'
import {
 components,scopes,labels,limits,describe,download,titles,outcome,eventLabel,
 type Change,type Component,type Fault,type Scope,type SwitchState,type Versions
} from './switch'

const props=defineProps<{user:Principal}>()
const state=ref<SwitchState>()
const target=ref<Versions>({service:'v1','ST-03':'v1','RC-02':'v1'})
const fault=ref<Fault>('none')
const selected=ref<Scope>('service')
const operation=ref<Change>()
const reason=ref(''),confirmed=ref(false),running=ref(''),error=ref(''),notice=ref('')
const input=ref<HTMLTextAreaElement>(),alert=ref<HTMLElement>()
const pending=computed(()=>state.value?.pending)
const last=computed(()=>state.value?.last)
const busy=computed(()=>!!running.value)
const locked=computed(()=>busy.value||!!operation.value||!!error.value)
const stopped=computed(()=>state.value?.paused||[])
const paused=computed(()=>stopped.value.includes(selected.value))
const blocked=computed(()=>!!state.value?.blockers.length||!!state.value?.isolated)
const applying=computed(()=>!!pending.value&&pending.value.actor!==props.user.username)
const changed=computed(()=>components.filter(k=>state.value?.active[k]!==target.value[k]))
const selectable=computed(()=>!locked.value&&!pending.value&&!state.value?.isolated)
const changedFault=computed(()=>pending.value?.fault||fault.value)
const formVersion=computed(()=>operation.value==='rollback'?state.value?.previous:pending.value?.target||target.value)
const versions=computed(()=>state.value?.health.filter(h=>state.value?.active[h.component]===h.version)||[])
const entryClosed=computed(()=>!!state.value?.isolated||!!pending.value||stopped.value.includes('service'))
const disabledScope=(key:Scope)=>!!state.value?.isolated||stopped.value.includes(key)||(!['assist','exports'].includes(key)&&entryClosed.value)
const station=(key:Component)=>state.value?.stations.find(s=>s.station===key)
const op= computed(()=>operation.value&&titles[operation.value])
const forVersion=computed(()=>operation.value==='plan'||operation.value==='rollback'||operation.value==='apply')
const valid=computed(()=>{
 const text=reason.value.trim()
 return [...text].length>=4&&[...text].length<=200&&!/[\p{C}\p{Zl}\p{Zp}]|[^\S ]/u.test(text)
})
const impacts: Record<Change,()=>string>={
 pause:()=>limits[selected.value],
 resume:()=>selected.value!=='service'&&components.some(k=>k===selected.value)&&stopped.value.includes('service')
   ?'解除工位的手动暂停。业务服务仍暂停接单，需另行恢复。'
   :'解除该入口的手动暂停。其他入口、原有授权和异常限制保持不变。',
 plan:()=> '提交后暂缓接新单和非必要后台任务。须由另一位管理员在 30 分钟内复核并执行。',
 rollback:()=> '采用上次切换前的版本组合，保留此后新增的证据、待传任务和审计。提交后暂缓接新单，等待另一位管理员复核。',
 apply:()=> '立即执行申请。若新版本验证失败，系统会尝试自动回退。无法核实原组合时将隔离业务。',
 cancel:()=> '撤销本次申请并解除临时限制，保留手动暂停的入口。',
 recover:()=> '重新验证原版本和在途记录。核实通过后解除隔离，已手动暂停的入口仍保持暂停。'
}
const confirmText=computed(()=>{
 if(operation.value==='apply')return '我已核对申请人、在途作业和目标版本，同意立即执行。'
 if(forVersion.value)return '我已核对在途作业和目标版本，确认提交申请。'
 return '我已核对影响范围，确认执行本次操作。'
})
let live=true
function reset(){
 operation.value=undefined
 reason.value=''
 confirmed.value=false
}
function editTarget(){
 if(!changed.value.some(k=>k===fault.value))fault.value='none'
 notice.value=''
}
function permitted(action:Change){
 const s=state.value
 if(!s||error.value||busy.value)return false
 if(action==='recover')return s.isolated&&!s.pending
 if(action==='cancel')return !!s.pending
 if(action==='apply')return applying.value&&!blocked.value
 if(s.pending||s.isolated)return false
 if(action==='plan')return !blocked.value&&changed.value.length>0
 if(action==='rollback')return !blocked.value&&!!s.previous
 return action==='resume'?paused.value:!paused.value
}
function edit(action:Change){
 if(locked.value||!permitted(action))return
 reset()
 notice.value=''
 if(action!=='plan'&&state.value){
  fault.value='none'
  target.value={...state.value.active}
 }
 operation.value=action
 void nextTick(()=>input.value?.focus())
}
function body(action:Change|'report',s:SwitchState){
 const head={action,revision:s.revision}
 if(action==='report')return {...head,id:s.last!.id}
 const info={...head,reason:reason.value.trim()}
 if(action==='pause'||action==='resume')return {...info,scope:selected.value}
 if(action==='plan')return {...info,target:{...target.value},fault:fault.value}
 if(action==='apply'||action==='cancel')return {...info,id:s.pending!.id}
 return info
}
async function run(action:Change|'report'|'load'){
 if(!live||busy.value)return
 if(action==='load'&&operation.value)return
 if(action==='report'&&(!last.value||locked.value))return
 if(action!=='load'&&action!=='report'&&(!permitted(action)||operation.value!==action||!confirmed.value||!valid.value))return
 running.value=action
 notice.value=''
 error.value=''
 try{
  const result=action==='load'?await request('/switch/state',{}):await request('/switch/actions',{},body(action,state.value!))
  if(!live)return
  if(action==='report'){
   download(result,state.value!)
   notice.value='已发起签名报告下载。请通过独立渠道核对公钥指纹。'
   return
  }
  if(result?.simulated!==true||result?.production_open!==false||!result.active||!Number.isInteger(result.revision))throw Error('SWITCH_STALE')
  state.value=result
  target.value={...result.active}
  fault.value='none'
  reset()
  if(action==='pause'||action==='resume')notice.value=labels[selected.value]+(action==='pause'?'已手动暂停。':'已解除手动暂停。')
  if(action==='plan'||action==='rollback')notice.value='申请已登记，当前版本未变。请另一位管理员登录复核。'
  if(action==='apply'&&result.last)notice.value=outcome(result.last)+'。请核对当前版本和差异数。'
  if(action==='cancel')notice.value='申请已取消，已保留手动暂停的入口。'
  if(action==='recover')notice.value='原版本已通过验证，业务隔离已解除。'
 }catch(e){
  if(!live)return
  error.value=describe((e as Error).message)
  reset()
 }finally{
  running.value=''
  if(error.value||notice.value)void nextTick(()=>alert.value?.focus())
 }
}
onMounted(()=>void run('load'))
onUnmounted(()=>{live=false})
</script>

<template>
<div class="switch" data-testid="switch" :aria-busy="busy">
 <div class="toolbar">
  <p>切换服务与工位程序，保留业务库、在途作业和历史凭证。仅限本机模拟演练。</p>
  <button data-testid="switch-refresh" :disabled="busy||!!operation" @click="run('load')">刷新</button>
 </div>
 <div ref="alert" tabindex="-1" class="feedback" :class="{caution:error||(running===''&&notice.startsWith('验证失败'))}">
  <p v-if="error" data-testid="switch-error" role="alert">{{error}} 请刷新核对当前状态后再操作。</p>
  <p v-else-if="busy||notice" role="status" data-testid="switch-notice">
   {{running==='apply'?'正在备份并核对切换前后的在途作业，请等待结果。':running==='load'?'正在读取本机版本和在途作业…':busy?'正在确认操作结果，请勿重复提交。':notice}}
  </p>
 </div>
 <template v-if="state">
  <section class="control">
   <div class="head">
    <h2>运行版本</h2>
    <strong class="signal" data-testid="switch-intake" :class="{attention:entryClosed||stopped.length}">
     {{state.isolated?'业务已隔离':pending?'待复核，暂停接新单':stopped.includes('service')?'已暂停接新单':stopped.length?'部分入口已暂停':'版本控制未暂停接单'}}
    </strong>
    <span class="right">可用空间 {{state.free_mb.toLocaleString('zh-CN')}} MiB</span>
   </div>
   <div v-if="state.isolated" data-testid="switch-isolated" class="caution">
    <b>当前无法确认版本安全，已隔离业务。</b>
    <p>保留在途作业，先核实安装材料、备份和工位连接，再复验原组合。</p>
    <button :disabled="locked" data-testid="switch-recover" @click="edit('recover')">复验并解除隔离</button>
   </div>
   <div v-if="state.blockers.length" class="caution" data-testid="switch-blockers">
    <b>暂不能切换版本</b>
    <p v-for="code in state.blockers" :key="code">{{describe(code)}}</p>
   </div>
   <div v-if="pending" class="application" data-testid="switch-pending">
    <h3>{{pending.kind==='rollback'?'回滚申请':'切换申请'}}待复核</h3>
    <p><b>{{pending.actor}}</b> 于 {{stamp(pending.at)}} 提交，{{stamp(pending.expires_at)}} 到期（北京时间）</p>
    <p>{{pending.reason}}</p>
    <p>暂缓接新单和非必要任务。若在途作业有变化，请取消后重新申请。</p>
   </div>
   <div class="matrix" data-testid="switch-matrix">
    <div class="lane caption" aria-hidden="true">
     <span>组件</span><span>当前版本</span><span>{{pending?'申请版本':'目标版本'}}</span><span>在途作业</span>
    </div>
    <div class="lane" v-for="key in components" :key="key" :data-testid="'switch-lane-'+key">
     <div><b>{{labels[key]}}</b><span v-if="key!=='service'" class="station">{{key}}</span></div>
     <div class="active"><span class="mobile">当前 </span><b :data-testid="'switch-active-'+key">{{state.active[key]}}</b>
      <span :class="versions.some(h=>h.component===key&&h.ok)?'ok':'warn'">{{versions.some(h=>h.component===key&&h.ok)?'就绪':'待检查'}}</span>
     </div>
     <div v-if="pending||state.isolated" class="target">
      <span class="mobile">目标 </span><b :class="{ok:pending&&pending.target[key]!==state.active[key]}">{{pending?.target[key]||'已锁定'}}</b>
     </div>
     <div v-else class="target">
      <label :for="'version-'+key" class="mobile">目标 </label>
      <select :id="'version-'+key" v-model="target[key]" :aria-label="labels[key]+'目标版本'" :data-testid="'switch-version-'+key"
        :disabled="!selectable" :class="{planned:changed.includes(key)}" @change="editTarget">
       <option value="v1">v1</option><option value="v2">v2</option>
      </select>
     </div>
     <div v-if="key==='service'" class="work">
      <span>执行中 <b>{{state.counts.running??'—'}}</b></span>
      <span>回执待核 <b>{{state.counts.uncertain??'—'}}</b></span>
      <span>交接 <b>{{state.counts.handoffs??'—'}}</b></span>
     </div>
     <div v-else-if="station(key)" class="work">
      <span>在录 <b>{{station(key)!.recording}}</b></span><span>待传 <b>{{station(key)!.pending}}</b></span>
      <span>待核 <b>{{station(key)!.unverified}}</b></span><span>签收 <b>{{station(key)!.verified}}</b></span>
      <span>隔离 <b>{{station(key)!.quarantined}}</b></span>
     </div>
     <div v-else class="warn">工位状态待核</div>
    </div>
   </div>
   <div class="controls" v-if="!pending&&!state.isolated">
    <label>故障演练
     <select v-model="fault" data-testid="switch-fault" :disabled="locked||!changed.length">
      <option value="none">不模拟故障</option>
      <option v-for="key in changed" :key="key" :value="key">{{labels[key]}}验证失败</option>
     </select>
    </label>
    <div class="buttons">
     <button data-testid="switch-rollback" :disabled="locked||!state.previous||blocked" @click="edit('rollback')">申请回滚</button>
     <button data-testid="switch-plan" :disabled="locked||blocked||!changed.length" class="solid" @click="edit('plan')">申请切换</button>
    </div>
   </div>
   <div v-if="changedFault!=='none'" class="caution" data-testid="switch-fault-note">
    本次模拟{{labels[changedFault]}}验证失败。执行后将尝试自动退回切换前组合。
   </div>
   <div v-if="pending" class="controls">
    <p v-if="!applying" data-testid="switch-self">请另一位管理员核对在途作业和版本后执行。</p>
    <p v-else>执行前请确认受影响工位已完成封存。</p>
    <div class="buttons">
     <button :disabled="locked" data-testid="switch-cancel" @click="edit('cancel')">取消申请</button>
     <button v-if="applying" :disabled="locked||blocked" data-testid="switch-apply" class="solid" @click="edit('apply')">复核并执行</button>
    </div>
   </div>
   <p v-else-if="!state.isolated" class="tip" data-testid="switch-previous">
    {{state.previous?'可回滚至 '+components.map(k=>labels[k]+' '+state!.previous![k]).join('、')+'。':'尚无可回滚的版本组合。'}}
    申请切换前请选择至少一个不同的目标版本。
   </p>
   <details>
    <summary>查看在途清单和组件摘要{{pending?'、申请与备份编号':''}}</summary>
    <div class="work counts">
     <span>订单 {{state.counts.orders??'—'}}</span><span>售后 {{state.counts.cases??'—'}}</span>
     <span>签收凭证 {{state.counts.receipts??'—'}}</span><span>原件 {{state.counts.assets??'—'}}</span>
     <span>冻结 {{state.counts.holds??'—'}}</span><span>导出 {{state.counts.exports??'—'}}</span>
    </div>
    <p v-for="h in state.health" :key="h.component+h.version">{{labels[h.component]||h.component}} {{h.version}} · {{h.ok?'通过':'待检查'}} <code>{{h.sha256}}</code></p>
    <p v-if="pending">申请编号 <code>{{pending.id}}</code><br>备份编号 <code>{{pending.backup_id}}</code><br>清单摘要 <code>{{pending.digest}}</code></p>
   </details>
  </section>

  <section class="gates" v-if="!operation||operation==='pause'||operation==='resume'">
   <div class="head"><h2>入口停用与恢复</h2><span>手动暂停的入口需要逐项恢复</span></div>
   <div class="toggles" data-testid="switch-scopes">
    <button v-for="key in scopes" :key="key" :disabled="locked" :aria-pressed="selected===key" :data-testid="'switch-scope-'+key" @click="selected=key;notice=''">
     <b>{{labels[key]}}</b>
     <span :class="{warn:disabledScope(key)}">{{stopped.includes(key)?'手动暂停':disabledScope(key)?'受限':'未暂停'}}</span>
    </button>
   </div>
   <div class="controls">
    <p>{{paused?'当前限制':'暂停范围'}}　{{limits[selected]}}</p>
    <button :disabled="!selectable" :data-testid="paused?'switch-resume':'switch-pause'" @click="edit(paused?'resume':'pause')">
     {{paused?'恢复':'暂停'}}{{labels[selected]}}
    </button>
   </div>
  </section>

  <form v-if="operation" class="confirm" data-testid="switch-form" @submit.prevent="run(operation)">
   <h2>{{op}}{{operation==='resume'||operation==='pause'?' · '+labels[selected]:''}}</h2>
   <p>{{impacts[operation]()}}</p>
   <p v-if="operation==='apply'&&last" class="warn">本次执行会更新最近一次报告。如需保留旧报告，请先返回并下载。</p>
   <ul v-if="forVersion&&formVersion" data-testid="switch-compare">
    <li v-for="key in components" :key="key">
     {{labels[key]}}　{{state.active[key]}}
     <strong v-if="state.active[key]!==formVersion[key]" class="ok"> → {{formVersion[key]}}</strong>
     <span v-else> 保持不变</span>
    </li>
   </ul>
   <p v-if="forVersion&&changedFault!=='none'" class="warn">确认演练{{labels[changedFault]}}验证失败和自动回退。</p>
   <label class="why">{{operation==='apply'?'复核意见':'操作原因'}}
    <textarea ref="input" v-model="reason" data-testid="switch-reason" maxlength="200" rows="2" required :disabled="busy" placeholder="请单行填写 4 至 200 字，勿录入个人信息"/>
   </label>
   <p v-if="reason&&!valid" class="warn">请在一行内填写 4 至 200 个可打印字符。</p>
   <label class="agreement"><input type="checkbox" v-model="confirmed" data-testid="switch-confirm" :disabled="busy">{{confirmText}}</label>
   <div class="buttons">
    <button type="submit" data-testid="switch-submit" :disabled="busy||!confirmed||!valid" class="solid">{{op}}</button>
    <button type="button" data-testid="switch-close" :disabled="busy" @click="reset">返回</button>
   </div>
  </form>

  <section v-if="last" class="outcome" data-testid="switch-result">
   <div class="head">
    <h2>最近一次执行</h2>
    <strong class="signal" :class="{attention:last.status!=='APPLIED'}" data-testid="switch-status">{{outcome(last)}}</strong>
    <button data-testid="switch-report" class="right" :disabled="locked" @click="run('report')">下载签名报告</button>
   </div>
   <p v-if="last.error" class="warn">
    {{last.fault&&last.fault!=='none'&&last.trigger!=='watchdog'?'本次按演练设置模拟'+labels[last.fault]+'验证失败。':describe(last.error)}}
    <code>{{last.error}}</code>
   </p>
   <p>{{stamp(last.at)}}（北京时间）　用时 {{last.seconds}} 秒　在途差异 {{last.differences}} 项</p>
   <p v-if="last.differences" class="warn">有在途记录不一致，请下载签名报告核对差异，并保留现场数据。</p>
   <div class="summary">
    <div v-for="key in components" :key="key">
     <b>{{labels[key]}}</b>
     <span>原 {{last.before[key]}}　申请 {{last.target[key]}}　实际 {{last.after[key]}}</span>
    </div>
   </div>
   <p class="caution" v-if="last.trigger==='watchdog'" data-testid="switch-watchdog">
    已生效组件在运行中未通过校验，系统自动执行保护。以下人员和意见来自原版本切换记录，仅供追溯。
   </p>
   <p>{{last.trigger==='watchdog'?'原申请人':'申请人'}} {{last.actor}}　{{last.reason}}</p>
   <p>{{last.trigger==='watchdog'?'原复核人':'复核人'}} {{last.reviewer||'无'}}　{{last.approval}}</p>
   <details>
    <summary>执行编号、备份与公钥指纹</summary>
    <p>执行编号 <code>{{last.id}}</code></p>
    <p>备份编号 <code>{{last.backup_id||'无'}}</code></p>
    <p>切换前摘要 <code>{{last.before_digest}}</code></p>
    <p>切换后摘要 <code>{{last.after_digest||'未获验证'}}</code></p>
    <p>公钥指纹 <code>{{state.fingerprint}}</code></p>
   </details>
  </section>
  <section v-if="state.events.length" class="history" data-testid="switch-history">
   <h2>操作记录 <span>北京时间</span></h2>
   <div v-for="(event,n) in state.events" :key="n" class="event">
    <time>{{stamp(event.at)}}</time><b>{{eventLabel(event.action)}}</b><span>{{event.action==='watchdog'||event.actor==='system'?'系统自动执行':event.actor}}</span><div><p>{{event.action==='watchdog'?'运行中校验失败，已触发自动保护。':''}}{{event.reason}}</p><code v-if="event.id">{{event.id}}</code></div>
   </div>
  </section>
 </template>
</div>
</template>
<style scoped src="./switch.css"></style>
