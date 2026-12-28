<script setup lang="ts">
import {computed,ref} from 'vue'
import {iam,type Principal} from './identity'

const props=defineProps<{flow:'setup'|'login'|'password',user?:Principal}>()
const emit=defineEmits<{signed:[user:Principal],logout:[]}>()
const code=ref(''),username=ref(''),display=ref(''),password=ref(''),next=ref(''),confirm=ref('')
const error=ref(''),busy=ref(false),success=ref(false)
const setup=computed(()=>props.flow==='setup')
const change=computed(()=>props.flow==='password')
const titles={setup:'创建管理员并进入',login:'登录',password:'保存新密码'}
async function submit(){
 if(busy.value)return
 const secret=change.value?next.value:password.value
 error.value='';success.value=false
 if(props.flow!=='login'){
   if(secret!==confirm.value){error.value='两次输入的密码不同，请核对后重新提交。';return}
   if(change.value&&password.value===secret){error.value='新密码与原密码相同，请更换。';return}
   if(secret.length<12||secret.length>128||!secret.trim()||new Set(secret).size<2){
     error.value='请使用 12 至 128 个字符，避免只重复同一个字符。';return
   }
 }
 const body=change.value?{current:password.value,password:secret}:
   {username:username.value.trim().toLowerCase(),password:secret,...(setup.value?{display:display.value.trim(),code:code.value.trim()}:{})}
 busy.value=true
 try{
   const person=await iam<Principal>(props.flow,body)
   code.value=password.value=next.value=confirm.value=''
   success.value=true
   emit('signed',person)
 }catch(e){
   error.value=(e as Error).message
   if(props.flow==='login')password.value=''
 }finally{busy.value=false}
}
</script>
<template>
<form class="credentials" :aria-busy="busy" @submit.prevent="submit" data-testid="iam-form">
 <label v-if="setup">初始化码
   <input v-model="code" type="password" required autocomplete="off" :disabled="busy" data-testid="iam-bootstrap" placeholder="从启动窗口复制">
 </label>
 <label v-if="!change">登录账号
   <input v-model="username" name="username" required :pattern="setup?'[a-z][a-z0-9._\\-]{2,39}':undefined" autocomplete="username" autocapitalize="none" :spellcheck="false" :disabled="busy" data-testid="iam-username" maxlength="40" :placeholder="setup?'如 site_admin':'输入个人账号'">
   <span v-if="setup">3 至 40 位，以小写字母开头，可含数字、点、下划线和连字符。</span>
 </label>
 <input v-else type="hidden" name="username" autocomplete="username" :value="user?.username">
 <label v-if="setup">显示名称
   <input v-model="display" required maxlength="64" autocomplete="off" data-testid="iam-display" :disabled="busy" placeholder="如 仓库账号管理员">
 </label>
 <label>{{change?(user?.must_change?'临时密码':'当前密码'):setup?'设置密码':'密码'}}
   <input v-model="password" name="password" type="password" required :autocomplete="setup?'new-password':'current-password'" maxlength="128" :disabled="busy" data-testid="iam-password" :placeholder="setup?'至少 12 个字符':'输入密码'">
 </label>
 <label v-if="change">新密码
   <input v-model="next" type="password" required autocomplete="new-password" maxlength="128" :disabled="busy" data-testid="iam-new" placeholder="至少 12 个字符">
 </label>
 <label v-if="flow!=='login'">确认密码
   <input v-model="confirm" type="password" required autocomplete="new-password" maxlength="128" :disabled="busy" data-testid="iam-confirm" placeholder="再次输入新密码">
   <span>使用 12 至 128 个字符，避免重复单个字符或使用账号名。</span>
 </label>
 <p v-if="error" role="alert" class="warning" data-testid="iam-error">{{error}}</p>
 <p v-if="success&&change&&!user?.must_change" role="status" class="notice">密码已修改，其他会话已失效。</p>
 <button type="submit" class="solid" data-testid="iam-submit" :disabled="busy">{{busy?'正在核对…':titles[flow]}}</button>
 <button v-if="change&&user?.must_change" type="button" data-testid="iam-leave" :disabled="busy" @click="emit('logout')">退出登录</button>
</form>
</template>
<style scoped>
.credentials,.credentials label{display:grid;grid-template-columns:minmax(0,1fr);min-width:0;gap:16px}
.credentials label{gap:5px;color:#183a49;font-weight:600;font-size:14px;cursor:default}
.credentials label span{font-size:12px;font-weight:400;color:#536b75;line-height:1.65}
.credentials input:not([type=hidden]){width:100%;padding:10px 13px;font:400 15px/1.5 "Segoe UI","Microsoft YaHei",sans-serif;min-height:45px;border-color:#bacdd2}
.credentials input::placeholder{color:#687e87}.credentials input:focus-visible{outline-color:#237e73}
.credentials button{min-height:46px;font-weight:650}.credentials p{margin:0}.credentials label+button{margin-top:4px}
@media(max-height:790px){.credentials{gap:11px}.credentials input:not([type=hidden]){padding:8px 11px;min-height:40px}}
</style>
