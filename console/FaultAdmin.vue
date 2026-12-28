<script setup lang="ts">
import {computed,nextTick,onMounted,onUnmounted,ref} from 'vue'
import type {Principal} from './identity'
import {request} from './session'
import {stamp} from './storage'
import {action,blocks,components,describe,download,eventNames,group,impact,known,names,type Board,type Component,type Operation} from './fault'

const props=defineProps<{user:Principal}>()
const board=ref<Board>(),mode=ref<'isolate'|'probe'>('isolate'),selected=ref<Component[]>([])
const editing=ref<Operation>(),reason=ref(''),consent=ref(false),error=ref(''),notice=ref(''),running=ref('')
const reasonInput=ref<HTMLInputElement>(),feedback=ref<HTMLDivElement>()
const serverTime=ref(0)
let observed=0,timer=0,live=true
const pending=computed(()=>board.value?.pending)
const last=computed(()=>board.value?.last)
const expired=computed(()=>!!pending.value&&Date.parse(pending.value.expires)<=serverTime.value)
const self=computed(()=>props.user.username===pending.value?.actor)
const busy=computed(()=>!!running.value)
const locked=computed(()=>busy.value||!!editing.value||!!error.value)
const isolated=computed(()=>board.value?.isolated||[])
const eligible=computed(()=>components.filter(k=>isolated.value.includes(k)===(mode.value==='probe')))
const all=computed(()=>eligible.value.length>0&&eligible.value.every(k=>selected.value.includes(k)))
const affected=computed(()=>editing.value==='recover'||editing.value==='cancel'?pending.value?.components||[]:selected.value)
const alerts=computed(()=>new Map(board.value?.alerts.map(a=>[a.component,a])))
const valid=computed(()=>{
 const text=reason.value.trim()
 return [...text].length>=4&&[...text].length<=200&&!/[\p{C}\p{Zl}\p{Zp}]|[^\S ]/u.test(text)
})
const descriptions:Record<Operation,string>={
 isolate:'立即隔离所选组件。请核实当前积压和人工接手安排，保留已提交的处理记录。',
 probe:'在隔离状态下检查所选组件。全部通过后提交恢复申请，另一位管理员须在 10 分钟内复核。',
 cancel:'撤销本次恢复申请。已隔离的组件保持隔离，后续恢复需要重新探测。',
 recover:'立即复查所选组件。全部通过后解除本次申请范围内的隔离，其他限制继续生效。'
}
function available(op:Operation){
 const s=board.value
 if(!s||error.value||busy.value)return false
 if(op==='cancel')return !!s.pending&&!expired.value
 if(op==='recover')return !!s.pending&&!self.value&&!expired.value&&!blocks(s.blockers,s.pending.components)
 if(op!==mode.value||!selected.value.length||selected.value.some(k=>!eligible.value.includes(k)))return false
 return op==='isolate'||(!s.pending&&!blocks(s.blockers,selected.value))
}
function reset(){
 reason.value=''
 consent.value=false
 editing.value=undefined
}
function choose(op:'isolate'|'probe'){
 if(locked.value)return
 selected.value=[]
 mode.value=op
 notice.value=''
}
function edit(op:Operation){
 if(locked.value||!available(op))return
 reset()
 editing.value=op
 notice.value=''
 void nextTick(()=>reasonInput.value?.focus())
}
function clock(){
 if(board.value)serverTime.value=Date.parse(board.value.now)+performance.now()-observed
}
function adopt(data:Board){
 if(data?.simulated!==true||data.production_open!==false||data.field_signed!==false||!known(data.isolated)||
   !Array.isArray(data.blockers)||!Array.isArray(data.alerts)||!Array.isArray(data.events)||
   !data.metrics||!Number.isInteger(data.revision)||!Number.isFinite(Date.parse(data.now))||
   data.pending&&(!known(data.pending.components)||!Number.isFinite(Date.parse(data.pending.expires))))throw Error('FAULT_STATE')
 board.value=data
 observed=performance.now()
 clock()
 selected.value=[]
 mode.value=data.isolated.length&&!data.pending?'probe':'isolate'
}
async function run(op:Operation|'load'|'report'){
 const s=board.value
 if(!live||busy.value)return
 if(op==='load'&&editing.value)return
 if(op==='report'&&(!s||locked.value||!s.events.length))return
 if(op!=='load'&&op!=='report'&&(!valid.value||!consent.value||editing.value!==op||!available(op)))return
 running.value=op
 error.value=notice.value=''
 try{
  const body=op==='load'?undefined:{action:op,revision:s!.revision,...(op==='report'?{}:{
   reason:reason.value.trim(),...(op==='cancel'||op==='recover'?{id:s!.pending!.id}:{components:[...selected.value]})
  })}
  const data=await request(op==='load'?'/fault/state':'/fault/actions',undefined,body)
  if(!live)return
  if(op==='report'){
   download(data,s!)
   notice.value='已下载签名报告，请用独立留存的公钥指纹核验。'
   return
  }
  adopt(data)
  if(op==='isolate')notice.value='隔离已启用，请核对当前限制并通知售后和风控人员处理待办。'
  if(op==='probe')notice.value=data.pending?'探测通过，已提交恢复申请。请另一位管理员登录复核。':'探测未通过，组件仍处于隔离状态。'
  if(op==='recover')notice.value=s!.pending!.components.some(k=>data.isolated.includes(k))?'复查未通过，组件仍处于隔离状态。':'已解除申请范围内的隔离，请核对积压和人工处理记录。'
  if(op==='cancel')notice.value='已撤销申请，组件仍保持隔离。'
 }catch(e){
  if(!live)return
  const code=(e as Error).message.split(' ')[0]
  error.value=describe(code)+(/^[A-Z_]+$/.test(code)?'（'+code+'）':'')
 }finally{
  running.value=''
  reset()
  if(live&&(notice.value||error.value))void nextTick(()=>feedback.value?.focus())
 }
}
onMounted(()=>{
 void run('load')
 timer=window.setInterval(clock,1000)
})
onUnmounted(()=>{live=false;clearInterval(timer)})
</script>

<template>
<div class="fault" data-testid="fault" :aria-busy="busy">
 <div class="barline">
  <p>WH1 仓 · SHOP-A　<span v-if="board">北京时间 {{stamp(board.now)}} 更新</span></p>
  <div class="buttons">
   <button data-testid="fault-refresh" :disabled="busy||!!editing" @click="run('load')">刷新</button>
   <button data-testid="fault-report" :disabled="locked||!board?.events.length" @click="run('report')">下载签名报告</button>
  </div>
 </div>
 <div ref="feedback" tabindex="-1" class="feedback">
  <p v-if="error" data-testid="fault-error" class="hint" role="alert">{{error}} 请刷新核对当前状态后再操作。</p>
  <p v-else-if="busy||notice" role="status" class="info" :class="{hint:notice.includes('未通过')}" data-testid="fault-message">
   {{running==='load'?'正在核对组件与处理记录…':busy?'正在处理，请勿重复提交。':notice}}
  </p>
 </div>
 <template v-if="board">
  <div class="hint" v-if="board.blockers.length" data-testid="fault-blockers">
   <b>部分恢复操作受限</b>
   <p v-for="code in board.blockers" :key="code">{{describe(code)}}</p>
  </div>
  <section class="workload">
   <div class="barline">
    <h2>当前积压</h2>
    <b class="tag" :class="{amber:isolated.length}" data-testid="fault-count">{{isolated.length?'已隔离 '+isolated.length+' 项':'暂无隔离组件'}}</b>
   </div>
   <div class="stats" v-if="board.metrics.available" data-testid="fault-metrics">
    <div><span>未结售后</span><strong>{{board.metrics.waiting}}</strong></div>
    <div><span>最早待办已等</span><strong>{{board.metrics.oldest_minutes??'—'}} <small>分钟</small></strong></div>
    <div><span>一小时内到期</span><strong :class="{warn:board.metrics.due_soon}">{{board.metrics.due_soon}}</strong></div>
    <div><span>已超期</span><strong :class="{warn:board.metrics.overdue}">{{board.metrics.overdue}}</strong></div>
    <div><span>分析中</span><strong>{{board.metrics.pending}}</strong></div>
    <div><span>分析转人工</span><strong>{{board.metrics.manual}}</strong></div>
    <div><span>待签时</span><strong>{{board.metrics.stamps}}</strong></div>
   </div>
   <p v-else class="hint">当前积压无法核实。请保留任务记录，检查业务库和运行日志。</p>
   <p v-if="isolated.length">售后和风控人员按截止时间核对原始材料。提交前先查处理记录，避免重复办理。</p>
  </section>
  <section v-if="pending" class="pending" data-testid="fault-pending">
   <div class="barline">
    <h2>恢复申请</h2>
    <b class="tag amber">{{expired?'已过期':'待另一位管理员复核'}}</b>
   </div>
   <p><b>{{group(pending.components)}}</b></p>
   <p>申请人 {{pending.actor}}　{{stamp(pending.at)}} 提交　{{stamp(pending.expires)}} 到期（北京时间）</p>
   <p>申请原因　{{pending.reason}}</p>
   <p class="meta">申请编号 <code>{{pending.id}}</code></p>
   <div class="barline review">
    <p v-if="expired" class="warn">申请已过期，请刷新并重新探测。</p>
    <p v-else-if="self" data-testid="fault-self">申请人不能自行复核。请另一位管理员登录核对。</p>
    <p v-else>请先核对探测结果、积压和当前限制。</p>
    <div class="buttons">
     <button data-testid="fault-cancel" :disabled="locked||!available('cancel')" @click="edit('cancel')">撤销申请</button>
     <button v-if="!self" class="solid" data-testid="fault-recover" :disabled="locked||!available('recover')" @click="edit('recover')">复核并恢复</button>
    </div>
   </div>
  </section>
  <section class="control" data-testid="fault-control">
   <div class="barline">
    <h2>组件状态</h2>
    <div class="modes" role="group" aria-label="选择操作">
     <button data-testid="fault-mode-isolate" :disabled="locked||isolated.length===components.length" :aria-pressed="mode==='isolate'" @click="choose('isolate')">隔离</button>
     <button data-testid="fault-mode-probe" :disabled="locked||!isolated.length||!!pending" :aria-pressed="mode==='probe'" @click="choose('probe')">恢复</button>
    </div>
   </div>
   <p v-if="pending">复核通过前仍保持隔离。此时追加隔离会使原恢复申请失效。</p>
   <p v-else-if="mode==='isolate'">选择需要隔离的组件。隔离仅影响对应的辅助功能，其他停用限制仍然生效。</p>
   <p v-else>选择需要恢复的组件。探测通过后仍保持隔离，待另一位管理员复核。</p>
   <div class="component header" aria-hidden="true">
    <span>组件</span><span>当前状态</span><span>隔离期间的处理方式</span><span>最近一次探测</span>
   </div>
   <label v-for="k in components" :key="k" :data-testid="'fault-card-'+k" class="component" :class="{chosen:selected.includes(k),skip:!eligible.includes(k)||locked}">
    <span class="choice">
     <input type="checkbox" v-model="selected" :value="k" :aria-label="names[k]" :data-testid="'fault-select-'+k" :disabled="locked||!eligible.includes(k)"/>
     <b>{{names[k]}}</b>
    </span>
    <span class="tag" :class="{amber:isolated.includes(k)}">{{isolated.includes(k)?'已隔离':'未隔离'}}</span>
    <span class="effect">{{impact[k]}}</span>
    <span class="check" :class="{warn:last?.checks[k]===false,ok:last?.checks[k]===true}">
     <span class="compact">最近探测　</span>{{last?.checks[k]===true?'通过':last?.checks[k]===false?'未通过':'本轮未测'}}
     <time v-if="last&&last.checks[k]!==undefined">{{stamp(last.at)}}</time>
    </span>
    <span v-if="alerts.has(k)" class="alert" :data-testid="'fault-alert-'+k">
     <b>{{alerts.get(k)!.automatic?'运行告警':'手动隔离'}}</b>　{{stamp(alerts.get(k)!.at)}}　{{alerts.get(k)!.actor}}　{{alerts.get(k)!.reason}}
    </span>
   </label>
   <div class="barline bottom" v-if="eligible.length">
    <div class="buttons">
     <button data-testid="fault-all" class="link" :disabled="locked" @click="selected=all?[]:[...eligible]">{{all?'清空选择':'全选可选项'}}</button>
     <span>已选 {{selected.length}} / {{eligible.length}} 项</span>
    </div>
    <button :data-testid="'fault-'+mode" :disabled="locked||!available(mode)" :class="mode==='isolate'?'caution':'solid'" @click="edit(mode)">{{action[mode]}}</button>
   </div>
   <p class="hint" v-if="last&&!last.ok" data-testid="fault-probe-failed">最近探测未通过。请核对失败组件及积压情况，排除原因后重新探测。</p>
  </section>
  <form v-if="editing" class="confirm" data-testid="fault-form" @submit.prevent="run(editing)">
   <h2>{{action[editing]}}</h2>
   <strong data-testid="fault-scope">{{group(affected)}}</strong>
   <p>{{descriptions[editing]}}</p>
   <p v-if="pending&&editing==='isolate'" class="warn">这会使当前的恢复申请失效。</p>
   <label class="why">{{editing==='recover'?'复核意见':'操作原因'}}
    <input ref="reasonInput" v-model="reason" data-testid="fault-reason" maxlength="200" :disabled="busy" autocomplete="off" placeholder="填写 4 至 200 字，勿输入个人信息" required>
   </label>
   <p v-if="reason&&!valid" class="warn">请在一行内填写 4 至 200 个可打印字符。</p>
   <label class="agreement"><input type="checkbox" v-model="consent" :disabled="busy" data-testid="fault-confirm">本人已核对组件、积压和操作影响</label>
   <div class="buttons">
    <button type="submit" data-testid="fault-submit" :disabled="!available(editing)||!consent||!valid" :class="editing==='isolate'?'caution':'solid'">确认{{action[editing]}}</button>
    <button type="button" data-testid="fault-back" :disabled="busy" @click="reset">返回</button>
   </div>
  </form>
  <section data-testid="fault-history">
   <div class="barline"><h2>操作记录</h2><span>北京时间 · 最近在前</span></div>
   <p v-if="!board.events.length">暂无操作记录。运行告警、隔离和恢复操作将在此留档。</p>
   <div v-for="event in board.events" :key="event.revision" class="record">
    <time>{{stamp(event.at)}}</time>
    <div><b>{{eventNames[event.action]||event.action}}</b><p>{{group(event.components)}}</p></div>
    <span>{{event.actor}}</span><span>{{event.reason}}</span>
   </div>
   <details><summary>签名公钥指纹</summary><code data-testid="fault-pin">{{board.fingerprint}}</code><p>请独立留存指纹，用于核验下载的签名报告。</p></details>
  </section>
  <p class="meta">仅限本机模拟。恢复辅助组件不会解除「升级与回滚」中的停用限制。</p>
 </template>
</div>
</template>
<style scoped src="./fault.css"></style>
