<script setup lang="ts">
import {computed} from 'vue'
import {type Principal} from './identity'
import IdentityCredentials from './IdentityCredentials.vue'
import IdentityParcel from './IdentityParcel.vue'

const props=defineProps<{setup:boolean,user?:Principal,message?:string}>()
const emit=defineEmits<{signed:[user:Principal],logout:[]}>()
const flow=computed(()=>props.setup?'setup':props.user?.must_change?'password':'login')
const headings={setup:'创建首个管理员',password:'设置个人密码',login:'登录工作台'}
</script>
<template>
<div class="identity-entry" data-testid="iam-login" :data-flow="flow">
 <main class="login-sheet">
   <div class="cover">
     <div class="logo"><svg width="35" height="37" viewBox="0 0 36 38" fill="none" aria-hidden="true">
       <path d="M1 10 18 1l17 9-17 9z" fill="#e7fffa"/><path d="M1 13l15.5 8.2V37L1 28.7z" fill="#67d6c3"/>
       <path d="M35 13l-15.5 8.2V37L35 28.7z" fill="#32a996"/><path d="m9 5 18 10v7" stroke="#102f39" stroke-width="3.5"/>
     </svg>发货留证</div>
     <IdentityParcel class="scene"/>
     <div class="location"><span>WH1 仓</span><span>SHOP-A</span></div>
   </div>
   <div class="entry">
     <h1>{{headings[flow]}}</h1>
     <p v-if="setup">输入本次启动窗口中的初始化码。管理员可创建账号、分配岗位和查阅安全记录。</p>
     <p v-else-if="flow==='password'">账号 <b>{{user?.username}}</b> 正在使用临时密码。修改后才能进入工作台。</p>
     <p v-else>请使用管理员分配的个人账号。登录后只显示已授权的岗位。</p>
     <p v-if="message" :class="message==='已安全退出。'?'notice':'warning'" role="status">{{message}}</p>
     <IdentityCredentials :key="flow" :flow="flow" :user="user" @signed="emit('signed',$event)" @logout="emit('logout')"/>
     <p v-if="flow==='login'" class="forgot">忘记密码或账号被锁定，请联系账号管理员。</p>
   </div>
 </main>
 <p class="footnote">本机环境使用模拟订单与设备，请勿录入真实面单。</p>
</div>
</template>
<style scoped>
.identity-entry{--teal:#076b62;min-height:100vh;min-height:100dvh;display:grid;align-content:center;gap:18px;padding:28px;background:#edf2f3;color:#162f40;grid-template-columns:minmax(0,1fr);overflow-wrap:anywhere}
.login-sheet{margin:auto;padding:0;width:100%;max-width:970px;display:grid;grid-template-columns:45% minmax(0,1fr);border-radius:16px;overflow:hidden;background:white;box-shadow:0 16px 52px #0e384517,0 0 0 1px #132e390a}
.cover{display:flex;flex-direction:column;gap:25px;min-width:0;justify-content:space-between;color:#ebfcf8;background:#123440;padding:37px}
.logo{display:flex;align-items:center;gap:13px;font-size:23px;font-weight:700;letter-spacing:.065em}
.scene{width:100%;margin:auto}
.location{display:flex;align-items:center;gap:14px;font-size:14px;color:#b2d4d1}
.location span+span{font:15px Consolas,monospace;padding-left:14px;border-left:1px solid #578085}
.entry{display:grid;grid-template-columns:minmax(0,1fr);align-content:center;padding:clamp(32px,4vw,58px) clamp(32px,4.5vw,69px);min-width:0;min-height:534px}
.entry h1{font-size:26px;margin:0}.entry b{font-family:Consolas,monospace}
.entry .forgot{font-size:13px;margin-top:16px}
.footnote{text-align:center;font-size:13px;margin:0}
.identity-entry[data-flow=setup] .entry{padding-block:27px}
@media(max-width:760px){
 .identity-entry{padding:16px;gap:14px}.login-sheet{max-width:470px;grid-template-columns:minmax(0,1fr);border-radius:11px}
 .scene{display:none}.cover{display:flex;flex-direction:row;align-items:center;padding:18px 22px;gap:10px}
 .logo{font-size:20px;gap:9px}.logo svg{width:27px;height:29px}.entry{padding:27px 24px;min-height:unset}.entry h1{font-size:22px}
 .location span+span{display:none}.location{font-size:13px}.footnote{font-size:12px}.entry :deep(form){gap:13px}
}
@media(max-width:365px){.identity-entry{padding:9px}.entry{padding:22px 17px}}
</style>
