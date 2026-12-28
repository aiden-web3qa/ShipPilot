<script setup lang="ts">
import {deferred} from "./deferred"
import {computed,ref,onMounted,onUnmounted,watch} from 'vue'
import {request,type Lab} from './session'
import {desks,allowed,available,go,route,type Desk} from './workbench'
const HostingDesk=deferred(()=>import('./HostingDesk.vue'))
const SampleDesk=deferred(()=>import('./SampleDesk.vue'))
const OrderDesk=deferred(()=>import('./OrderDesk.vue'))
const FloorDesk=deferred(()=>import('./FloorDesk.vue'))
const ChainDesk=deferred(()=>import('./ChainDesk.vue'))
const CaseDesk=deferred(()=>import('./CaseDesk.vue'))
const ManageDesk=deferred(()=>import('./ManageDesk.vue'))
const TrialDesk=deferred(()=>import('./TrialDesk.vue'))
import FaultNotice from './FaultNotice.vue'
const StampDesk=deferred(()=>import('./StampDesk.vue'))
const Binding=deferred(()=>import('./Binding.vue'))
import Handoffs from './Handoffs.vue'

import {can,secure,principal} from './identity'
const Appeal=deferred(()=>import('./Appeal.vue'))
const SiteHealth=deferred(()=>import('./SiteHealth.vue'))
const roles=allowed()
const props=defineProps<{lab:Lab}>()
defineEmits<{(e:'engineer'|'logout'|'account'):void}>()
const desk=computed(()=>route.value?.desk||'shipping')
const panel=computed(()=>route.value?.panel||'capture')
const current=computed(()=>desks[desk.value])
const pageName=computed(()=>available(desk.value)[panel.value])
const dialog=ref<HTMLDialogElement>(),help=ref(false),opened=ref(false)
const pending=ref<number>(),connection=ref(''),moment=ref(new Date())
const timeFormat=new Intl.DateTimeFormat('zh-CN',{hour:'2-digit',minute:'2-digit',timeZone:'Asia/Shanghai',hour12:false})
const tips:Record<Desk,string>={
 shipping:'先核对面单与包裹，再检查双路录像和称重。封存后在「封存签收」核对回执，缺回执时保留原件，按原单补传。',
 returns:'先核对退件单号和外包装，再拆箱复称。记录差异后封存，在「交接与验货」核查实物。单号不符时暂存并交主管。',
 service:'先核对订单、申请类型和数量，再核对处理期限及所缺材料。提交结果不明时先查原单，避免重复受理。',
 risk:'逐笔核对证据归属、版本和缺件。遇到错绑先暂停材料外发，保留原件并通知主管。风险提示需要人工复核。',
 manage:'开班先核对两台工位、磁盘、待签收记录和未结告警。交班前封存在途作业，核对接班账号并等待对方签收。'
}
const offline=ref(!navigator.onLine)
function linkState(){offline.value=!navigator.onLine;if(!offline.value&&!opened.value)void update()}
let serial=0,ticks=0,renew=0
const visitId=ref(0)
function change(p:string){
 const changeKind=desk.value==='service'&&(p==='intake'||panel.value==='intake')
 go(desk.value,p,changeKind?undefined:route.value?.focusId)
}
function remember(id:string){
 if(!route.value||!['risk','service'].includes(desk.value)||panel.value==='intake')return
 route.value.focusId=id
 history.replaceState({focusId:id},'')
}
function show(tips=false){
 ++serial
 help.value=tips
 opened.value=true
 dialog.value?.showModal()
}
function jump(d:Desk,p:string,id?:string){
 dialog.value?.close()
 visitId.value++
 go(d,p,id)
}
async function update(){
 const n=++serial
 if(!can(desk.value)||opened.value)return
 try{
   const data=await request('/workbench/handoffs?desk='+desk.value+'&brief=1',props.lab.auth[current.value.actor])
   if(n===serial){pending.value=data.pending;connection.value=''}
 }catch(e){
   if(n===serial){pending.value=undefined;connection.value='交接状态暂不可用，请打开交接单重试。'}
 }
}
async function renewIdentity(){
 try{
   const refreshed:Lab=await request('/lab/state')
   for(const actor in props.lab.auth)Object.assign(props.lab.auth[actor],refreshed.auth[actor])
   await update()
 }catch{connection.value='会话更新失败，请核对启动窗口并刷新。'}
}
watch([desk,panel],()=>{
  document.title=pageName.value+' · '+current.value.name+' · 发货留证'
  if(dialog.value?.open)dialog.value.close()
},{immediate:true})
watch(desk,()=>{
  connection.value=''
  pending.value=undefined
  void update()
},{immediate:true})
onMounted(()=>{
  window.addEventListener('online',linkState)
  window.addEventListener('offline',linkState)
  ticks=window.setInterval(()=>{moment.value=new Date();if(!document.hidden&&!opened.value)update()},30000)
  renew=window.setInterval(renewIdentity,4*60000)
})
onUnmounted(()=>{serial++;window.removeEventListener('online',linkState);window.removeEventListener('offline',linkState); window.clearInterval(ticks);window.clearInterval(renew)})
</script>

<template>
<div class="work-shell" :class="{'trade-open':panel==='orders'}" data-testid="workbench">
  <div class="rail">
    <div class="mark">
      <svg width="35" height="37" viewBox="0 0 36 38" fill="none" aria-hidden="true">
        <path d="M1 10 18 1l17 9-17 9z" fill="#e7fffa"/>
        <path d="M1 13l15.5 8.2V37L1 28.7z" fill="#67d6c3"/>
        <path d="M35 13l-15.5 8.2V37L35 28.7z" fill="#32a996"/>
        <path d="m9 5 18 10v7" stroke="#102f39" stroke-width="3.5"/>
      </svg>
      发货留证
    </div>
    <div class="rail-title">{{secure?'我的岗位':'切换模拟岗位'}}</div>
    <nav aria-label="岗位工作台" class="roles">
      <button v-for="d in roles" :key="d" :data-desk="d" :aria-current="d===desk?'page':undefined" @click="go(d)">
        <svg viewBox="0 0 24 24" aria-hidden="true"><path :d="desks[d].icon"/></svg>
        <span class="wide">{{desks[d].name}}</span><span class="narrow">{{desks[d].short}}</span>
      </button>
    </nav>
    <div v-if="!secure" class="rail-end">
      <button @click="show(true)" data-testid="wb-guide"><svg viewBox="0 0 24 24"><path d="M4 4h7v16H4zM13 4h7v16h-7zM6 8h2m8 0h2"/></svg>演练指南</button>
      <button @click="$emit('engineer')" data-testid="wb-engineer"><svg viewBox="0 0 24 24"><path d="M2 4h20v16H2zM6 9l3 3-3 3m6 0h5"/></svg>工程联调台</button>
    </div>
  </div>
  <div class="stage">
    <div class="strip">
      <div class="place"><svg viewBox="0 0 24 24"><path d="M2 21V8l10-5 10 5v13h-4V11H6v10zm7-6h6m-6 4h6"/></svg><b>WH1 仓</b><span class="store">{{panel==='orders'?'订单中心':'SHOP-A'}}</span></div>
      <div class="badge">{{panel==='chain'?'隔离试运行':'模拟环境'}}</div>
      <div class="time" v-if="!secure">{{timeFormat.format(moment)}} 北京时间</div>
      <button v-if="can(desk)" class="inbox" data-testid="wb-inbox" @click="show()">
        <svg viewBox="0 0 24 24"><path d="M3 14l3-9h12l3 9v6H3zM3 14h5l2 3h4l2-3h5"/></svg>交接单
        <b v-if="pending" data-testid="wb-count">{{pending}}</b>
      </button>
      <button v-if="secure" data-testid="iam-profile" @click="$emit('account')">我的账号</button>
      <button v-if="secure" data-session-exit data-testid="iam-logout" @click="$emit('logout')">退出登录</button>
      <button v-else class="narrow" aria-label="演练指南与工程联调台" @click="show(true)">
        <svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9 9a3 3 0 1 1 4 3l-1 1v1m0 3v.1"/></svg>
      </button>
    </div>
    <main class="work-main">
      <div class="mast">
        <h1>{{current.name}}</h1>
        <span class="person"><i aria-hidden="true"></i>{{principal?.display||current.user}}<code v-if="desk==='shipping'||desk==='returns'">{{current.actor}}</code></span>
      </div>
      <nav class="panels" aria-label="工作内容">
        <button v-for="(label,k) in available(desk)" :key="k" :data-panel="k" :aria-current="panel===k?'page':undefined" @click="change(String(k))">{{label}}</button>
      </nav>
      <details v-if="can(desk)" :key="desk" class="shift-tip" data-testid="wh-help">
        <summary>{{current.short}}岗操作提示</summary>
        <p v-if="panel==='orders'">模拟经营与原有工位记录分开显示。发货前核对明细和批次，退货时从毛重中扣除包装及夹杂物。发现异常请交人工核查。</p>
        <p v-else-if="panel==='chain'">只使用隔离编号。交班前逐单核对工位、拍摄内容和回执。待传原片要留在采集机上，异常包裹单独暂存。</p>
        <p v-else>{{tips[desk]}}</p>
        <p>交接单只转交核对任务。未收到回执时先查原单，再决定是否补办。</p>
      </details>
      <p v-if="offline" role="alert" class="warning" data-testid="wh-offline">浏览器报告网络已断开。请核对待传与签收记录，保留原件。</p>
      <p v-if="connection"  role="alert" class="warning">{{connection}}</p>
      <FaultNotice v-if="secure&&lab.faults&&(can('service')||can('risk')||can('approve'))&&(desk==='service'||desk==='risk')" :desk="desk" :panel="panel"/>
      <div class="work-body" :key="visitId" :data-work="desk+'-'+panel">
        <HostingDesk v-if="lab.hosted&&desk==='manage'&&panel==='hosting'" />
          <SampleDesk v-else-if="panel==='samples'&&lab.chain" :key="desk"/>
        <OrderDesk v-else-if="panel==='orders'&&secure&&lab.storage" :key="desk" :desk="desk" :lab="lab"/>
        <ChainDesk v-else-if="panel==='chain'&&secure&&lab.chain&&(desk==='shipping'||desk==='returns'||desk==='manage')" :key="desk" :lab="lab" :desk="desk"/>
        <TrialDesk v-else-if="panel==='trial'&&secure&&lab.trial" :key="desk" :desk="desk" @capture="change('capture')"/>
        <StampDesk v-else-if="desk==='manage'&&panel==='stamp'&&secure&&lab.storage&&lab.faults&&can('approve')"/>
        <FloorDesk v-else-if="desk==='shipping'||desk==='returns'" :key="desk" :lab="lab" :desk="desk" :panel="panel" :focus-id="route?.focusId" @panel="change"/>
        <div v-else-if="desk==='risk'&&panel==='binding'" class="bind"><p>认领和改绑由主管办理。请核对原件、受影响的案件和导出材料，审批须由另一位主管完成。</p><Binding/></div>
        <div class="bind" v-else-if="secure&&panel==='appeal'"><Appeal :focus-id="route?.focusId"/></div>
        <SiteHealth v-else-if="panel==='stations'&&!can('manage')"/>
        <CaseDesk @focus-case="remember" v-else-if="desk==='service'||desk==='risk'" :key="desk" :lab="lab" :desk="desk" :panel="panel" :focus-id="route?.focusId" @panel="change"/>
        <ManageDesk v-else :lab="lab" :panel="panel" @open="jump"/>
      </div>
      <footer v-if="panel==='chain'">仅用于隔离试运行。请勿录入个人信息或拍摄真实面单，离开工位前请退出登录。</footer>
      <footer v-else-if="lab.hosted">业务记录与原件保存在服务器。设备及订单均为模拟数据，请勿录入个人信息。</footer>
      <footer v-else-if="lab.storage">业务记录与原件保存在本机。设备及订单为模拟数据，请勿录入个人信息。</footer>
      <footer v-else>模拟订单与设备仅供本机演练。关闭启动程序后清空业务数据，请勿录入个人信息。</footer>
    </main>
  </div>
  <dialog ref="dialog" class="drawer" aria-labelledby="drawer-title" @close="opened=false;update()">
    <div class="drawer-head"><h2 id="drawer-title">{{help?'演练指南':current.short+'交接单'}}</h2><button aria-label="关闭侧栏" data-testid="wb-close" @click="dialog?.close()">×</button></div>
    <template v-if="help">
      <p>这个会话可切换模拟身份，适合在同一台电脑上演练交接。请保留启动窗口。</p>
      <ol class="guide">
        <li><button @click="jump('shipping','capture')">发货装箱</button>载入样例订单，用 OUT-0081 拍摄、称量，再封存并取得签收凭证。</li>
        <li><button @click="jump('service','intake')">售后受理</button>为同一笔订单登记退货退款申请。打开交接单，把该申请交给退货岗。</li>
        <li><button @click="jump('returns','capture')">收件验货</button>接收交接单，扫描 IN-9016，完成拆箱复称、封存、交接与人工检查。</li>
        <li><button @click="jump('risk','triage')">风控复核</button>核对适用的规则、缺件和图像线索，记录人工判断。回到售后岗整理申诉材料。</li>
        <li><button @click="jump('manage','overview')">主管检查</button>查看本店运行数据、岗位权限、异常处置和审计结果。</li>
      </ol>
      <button class="solid" @click="$emit('engineer')">打开工程联调台</button>
    </template>
    <Handoffs v-else-if="opened" :key="desk" :desk="desk" :lab="lab" @open="jump" @count="n=>{pending=n;connection=''}" />
  </dialog>
</div>
</template>
<style scoped src="./workbench.css"></style>

<style scoped>
@media(max-width:560px){
 .trade-open .strip{gap:4px;white-space:nowrap;padding-inline:8px;height:auto;min-height:48px;flex-wrap:wrap}
 .trade-open .strip button{font-size:12px}
 .trade-open .place svg,.trade-open .inbox svg{display:none}
 .trade-open .strip .place{margin-right:auto}
 .trade-open .panels{flex-wrap:wrap;gap:0 11px;margin:0 -2px 7px}
 .trade-open .panels button{white-space:nowrap;flex:none;font-size:13px;padding:5px 0}
 .trade-open .mast{padding-bottom:2px}
}
.shift-tip{font-size:14px;color:#38575d;margin:8px 0}.shift-tip summary{cursor:pointer;font-weight:600;width:fit-content;padding:6px 0}
.shift-tip[open]{background:#edf6f4;border-left:3px solid #22816d;padding:8px 14px;line-height:1.65}.shift-tip p{margin:2px 0}
</style>
