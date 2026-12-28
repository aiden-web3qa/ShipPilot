<script setup lang="ts">
import {deferred} from "./deferred"
import {ref,computed,onMounted,onUnmounted} from 'vue'
import {defineAsyncComponent} from 'vue'
const App=defineAsyncComponent(()=>import('./App.vue'))
const Workbench=deferred(()=>import('./Workbench.vue'))
import IdentityLogin from './IdentityLogin.vue'
const IdentityAdmin=deferred(()=>import('./IdentityAdmin.vue'))
const StorageAdmin=deferred(()=>import('./StorageAdmin.vue'))
const ContinuityAdmin=deferred(()=>import('./ContinuityAdmin.vue'))
const SwitchAdmin=deferred(()=>import('./SwitchAdmin.vue'))
const FaultAdmin=deferred(()=>import('./FaultAdmin.vue'))
import {principal,secure,can,iam,pollingAllowed,type Principal} from './identity'
import {request,type Lab} from './session'
import {route,restore,allowed,go,trialEnabled,stampEnabled,chainEnabled,chainStation,hosted} from './workbench'
const loaded=ref(false),failure=ref(''),setup=ref(false),message=ref(''),lab=ref<Lab>(),account=ref('')
const withStorage=computed(()=>can('accounts')&&!hosted.value&&!!lab.value?.storage)
const withContinuity=computed(()=>withStorage.value&&!!lab.value?.continuity)
const withSwitch=computed(()=>withStorage.value&&!!lab.value?.switching)
const withFault=computed(()=>withStorage.value&&!!lab.value?.faults)
const panels=computed<Record<string,string>>(()=>{
 const items:Record<string,string>={}
 if(can('accounts')){
   items.users='账号管理'
   items.roles='岗位权限'
   items.events='安全记录'
   if(withStorage.value)items.storage='备份与恢复'
   if(withContinuity.value)items.continuity='恢复核查'
   if(withSwitch.value)items.switch='升级与回滚'
   if(withFault.value)items.fault='故障与恢复'
 }
 items.profile='我的账号'
 return items
})
let serial=0,timer=0,lastActivity=0
function enter(){
 if(!principal.value||principal.value.must_change)return
 const choices=allowed()
 restore()
 if(!route.value&&choices.length)go(choices[0])
 account.value=choices.length?'':'users'
 if(account.value)document.title='账号管理 · 发货留证'
}
function reset(msg=''){
 ++serial
 trialEnabled.value=false
 hosted.value=false
 chainEnabled.value=false
 chainStation.value=''
 stampEnabled.value=false
 principal.value=undefined
 lab.value=undefined
 route.value=undefined
 message.value=msg
 failure.value=''
 account.value=''
 document.title='登录 · 发货留证'
 history.replaceState(null,'',location.pathname)
}
const logoutFailed=ref(false)
async function signed(user:Principal){
 logoutFailed.value=false
 failure.value=''
 const profileChange=account.value==='profile'&&principal.value?.username===user.username
 const batch=++serial
 message.value=''
 setup.value=false
 principal.value=user
 if(user.must_change)return
 try{
   const snapshot:Lab=await request('/lab/state')
   if(batch!==serial)return
   trialEnabled.value=!!snapshot.trial&&!!snapshot.storage
   hosted.value=!!snapshot.hosted
   chainEnabled.value=!!snapshot.chain
 chainStation.value=snapshot.chain_station||''
   stampEnabled.value=!!snapshot.faults&&!!snapshot.storage
   lab.value=snapshot
   if(!profileChange)enter()
 }catch{
   if(batch===serial)failure.value='工作台未加载，请检查启动窗口后重试。'
 }
}
async function boot(){
 failure.value=''
 try{
   const resp=await fetch('/identity/status',{cache:'no-store'})
   if(!resp.ok)throw Error()
   const status=await resp.json()
   if(typeof status.secure!=='boolean')throw Error()
   secure.value=status.secure
   if(secure.value){
     sessionStorage.removeItem('demo')
     setup.value=status.setup
     document.title='登录 · 发货留证'
     if(status.user)await signed(status.user)
   }
   loaded.value=true
 }catch{failure.value='无法确认登录状态，请检查工作台连接。'}
}
function expired(){reset('登录状态已变化，请重新登录。')}
async function logout(){
 try{await iam('logout');reset('已安全退出。')}
 catch{if(principal.value){logoutFailed.value=true;failure.value='退出未完成，请保持工位有人值守，检查连接后重试。'}}
}
function activity(event:Event){
 // pointerdown / keydown precedes the click. An exit must never race a keepalive.
 if(!secure.value||!pollingAllowed()||Date.now()-lastActivity<60000)return
 if(event.target instanceof Element&&event.target.closest('[data-session-exit]'))return
 lastActivity=Date.now()
 void request('/lab/state',{'X-Active':'1'}).catch(()=>{})
}
function pop(){if(secure.value)enter()}
function retry(){if(principal.value)void signed(principal.value);else void boot()}
onMounted(()=>{
 window.addEventListener('identity-ended',expired)
 window.addEventListener('popstate',pop)
 window.addEventListener('pointerdown',activity)
 window.addEventListener('keydown',activity)
 timer=window.setInterval(()=>{if(secure.value&&pollingAllowed())void iam('me').catch(()=>{})},12000)
 void boot()
})
onUnmounted(()=>{
 window.removeEventListener('identity-ended',expired)
 window.removeEventListener('popstate',pop)
 window.removeEventListener('pointerdown',activity)
 window.removeEventListener('keydown',activity)
 clearInterval(timer)
})
</script>
<template>
 <main v-if="failure" role="alert">{{failure}} <button v-if="!principal||!logoutFailed" data-testid="wh-reconnect" @click="retry">重新连接</button> <button v-if="principal" data-session-exit data-testid="wh-exit" @click="logout">{{logoutFailed?'重新退出':'退出登录'}}</button></main>
 <p v-else-if="!loaded" role="status">正在连接工作台…</p>
 <App v-else-if="!secure"/>
 <IdentityLogin v-else-if="!principal||principal.must_change" :user="principal" :setup="setup" :message="message" @signed="signed" @logout="logout"/>
 <p v-else-if="!lab" role="status">正在载入岗位…</p>
 <Workbench v-else-if="!account&&route" :lab="lab" @account="account='profile'" @logout="logout"/>
 <div v-else class="work-shell account-shell" data-testid="identity-shell">
   <div class="rail">
    <div class="mark"><svg width="34" height="36" viewBox="0 0 36 38" fill="none"><path d="M1 10 18 1l17 9-17 9z" fill="#e7fffa"/><path d="M1 13l15.5 8.2V37L1 28.7z" fill="#67d6c3"/><path d="M35 13l-15.5 8.2V37L35 28.7z" fill="#32a996"/></svg>发货留证</div>
    <div class="rail-title">{{can('accounts')?'安全管理':'个人设置'}}</div>
    <nav class="roles" :class="{expanded:withStorage,withChecks:withContinuity,withSwitch,withFault}" aria-label="账号功能">
      <button v-for="(label,id) in panels" :key="id" :data-panel="id" :aria-current="account===id?'page':undefined" @click="account=id">
       <svg viewBox="0 0 24 24" aria-hidden="true"><path :d="id==='fault'?'M2 12h4l3-8 5 16 3-8h5':id==='switch'?'M4 8h16l-4-4m4 12H4l4 4':id==='continuity'?'M4 3h16v18H4zm4 5h8m-8 6 3 3 5-6':id==='storage'?'M4 4h16v6H4zm0 10h16v6H4zM7 7h2m-2 10h2':id==='roles'?'M12 2 3 6v6q1 7 9 10 8-3 9-10V6zM8 12l3 3 5-6':id==='events'?'M5 3h14v18H5zM9 8h6m-6 4h6m-6 4h4':'M16 8a4 4 0 1 1-8 0 4 4 0 1 1 8 0M4 21a8 7 0 0 1 16 0'"/></svg>{{label}}
      </button>
    </nav>
   </div>
   <div class="stage">
    <div class="strip">
     <span class="place"><b>WH1 仓</b><span class="store">SHOP-A</span></span><span class="badge">模拟环境</span>
     <button v-if="allowed().length" @click="enter">返回工作台</button>
     <button data-session-exit data-testid="iam-logout" @click="logout">退出登录</button>
    </div>
    <main class="work-main">
     <div class="mast"><h1>{{panels[account]}}</h1><span class="person"><i></i>{{principal.display}}</span></div>
     <StorageAdmin v-if="withStorage&&account==='storage'" :user="principal"/>
     <ContinuityAdmin v-else-if="withContinuity&&account==='continuity'" :user="principal"/>
     <SwitchAdmin v-else-if="withSwitch&&account==='switch'" :user="principal"/>
     <FaultAdmin v-else-if="withFault&&account==='fault'" :user="principal"/>
     <IdentityAdmin v-else :key="account" :panel="account" :user="principal" @signed="signed"/>
     <footer v-if="lab.hosted">账号与业务记录保存在服务器。离开工位前请退出登录。</footer>
     <footer v-else-if="lab.storage">账号、业务和安全记录保存在本机。离开工位前请退出登录。</footer>
     <footer v-else>本机保留账号、授权和安全记录。模拟业务数据在关闭启动程序后清空。</footer>
    </main>
   </div>
 </div>
</template>
<style scoped src="./workbench.css"></style>
<style scoped>
.account-shell .strip button{white-space:nowrap;padding:7px 10px}
@media(max-width:800px){
 .account-shell .roles.expanded{grid-template-columns:repeat(3,minmax(0,1fr)) 1.3fr minmax(0,1fr)}
 .account-shell .roles.expanded button{padding-inline:0}
}
@media(max-width:355px){.account-shell .roles.expanded button{font-size:12px;letter-spacing:0}}
@media(max-width:400px){.account-shell .strip button{padding-inline:4px}.account-shell .place{white-space:nowrap}}
.person{overflow-wrap:anywhere}
@media(max-width:800px){.account-shell .roles button{font-size:13px;white-space:nowrap;padding:6px 4px}.account-shell .roles svg{display:none}.account-shell .roles{grid-template-columns:repeat(4,minmax(0,1fr))}.account-shell .roles button:only-child{grid-column:1/-1;padding-block:10px}}
@media(max-width:940px){.account-shell .roles.withChecks{grid-template-columns:repeat(6,minmax(0,1fr))}}
@media(max-width:460px){.account-shell .roles.withChecks{grid-template-columns:repeat(3,minmax(0,1fr));row-gap:2px}.account-shell .roles.withChecks button{font-size:14px;min-height:39px}}
@media(max-width:940px){.account-shell .roles.withSwitch{grid-template-columns:repeat(7,minmax(0,1fr))}.account-shell .roles.withSwitch button{min-height:40px}}
@media(max-width:600px){
 .account-shell .roles.withSwitch{grid-template-columns:repeat(12,minmax(0,1fr));row-gap:2px}
 .account-shell .roles.withSwitch button{grid-column:span 3;font-size:13px}
 .account-shell .roles.withSwitch button:nth-child(-n+3){grid-column:span 4}
}
@media(max-width:940px){.account-shell .roles.withFault{grid-template-columns:repeat(8,minmax(0,1fr))}}
@media(max-width:700px){
 .account-shell .roles.withFault{grid-template-columns:repeat(4,minmax(0,1fr));row-gap:3px}
 .account-shell .roles.withFault button:nth-child(n){grid-column:auto}
}
@media(max-width:355px){.account-shell .roles.withSwitch button{font-size:12px}}
</style>
