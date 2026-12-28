<script setup lang="ts">
import {computed,ref} from 'vue'
import {beijing,when,state,locked,type Account,type Catalog,type Command} from './identityAdmin'

const props=defineProps<{person?:Account,self:string,catalog:Catalog,error:string}>()
const emit=defineEmits<{apply:[cmd:Command],cancel:[],clear:[]}>()
const person=props.person
const own=person?.username===props.self
const username=ref(person?.username||''),display=ref(person?.display||''),enabled=ref(person?.enabled??true)
const roles=ref(person?.roles.slice()||[]),expiry=ref(beijing(person?.expires_at||null))
const password=ref(''),confirm=ref(''),reason=ref('')
const modes={update:'账号授权',reset:'重置密码',unlock:'解除锁定',revoke:'强制下线'}
const mode=ref<keyof typeof modes>('update')
const needsPassword=computed(()=>!person||mode.value==='reset')
const access=computed(()=>[...new Set(props.catalog.items.filter(j=>roles.value.includes(j.id)).flatMap(j=>j.permissions))])
const admin=computed(()=>roles.value.includes('ADMIN'))
const disabling=computed(()=>person?.enabled&&!enabled.value&&mode.value==='update')
const problem=computed(()=>{
 if(needsPassword.value){
   if(password.value.length<12||password.value.length>128||!password.value.trim()||new Set(password.value).size<2)
     return '临时密码需包含 12 至 128 个字符，不能只重复一个字符。'
   if(password.value!==confirm.value)return '两次输入的临时密码不一致。'
 }
 if(mode.value!=='update')return ''
 if(expiry.value&&!Number.isFinite(Date.parse(expiry.value+':00+08:00')))return '请选择有效的到期时间。'
 if(!roles.value.length)return '请至少选择一个岗位。'
 if(roles.value.length>100)return '每个账号最多可选 100 个岗位。'
 if(admin.value&&(roles.value.length!==1||expiry.value))return '管理员须单独任职，且不能设置到期时间。'
 if(access.value.includes('originals')&&!access.value.some(p=>p==='service'||p==='risk'))
   return '读取原件还需同时授予售后或风控权限。'
 return ''
})
function choose(action:keyof typeof modes){
 if(mode.value===action)return
 mode.value=action
 reason.value=password.value=confirm.value=''
 emit('clear')
}
function submit(){
 if(own||problem.value||!reason.value.trim())return
 const op=person?mode.value:'create'
 const common={username:username.value,reason:reason.value.trim()}
 const existing={...common,revision:person?.revision}
 const expires_at=mode.value!=='update'?null:expiry.value===beijing(person?.expires_at||null)?person?.expires_at||null:
   expiry.value?new Date(expiry.value+':00+08:00').toISOString():null
 const fields={display:display.value.trim(),roles:roles.value,expires_at}
 const bodies={
   create:{...common,...fields,password:password.value},
   update:{...existing,...fields,enabled:enabled.value},
   reset:{...existing,password:password.value},revoke:existing,unlock:existing
 }
 const effects={create:'已创建，下次登录须修改临时密码。',update:enabled.value?'已保存。':'已停用。',reset:'已重置密码，下次登录须改密。',unlock:'已解除锁定。',revoke:'已强制下线。'}
 emit('apply',{op,body:bodies[op],feedback:'账号 '+username.value+' '+effects[op],selection:username.value})
 password.value=confirm.value=''
}
</script>
<template>
<div class="iam-head">
 <div>
   <h2>{{person?.display||'新建账号'}}</h2>
   <p v-if="person" data-testid="person-summary"><code>{{person.username}}</code> · {{state(person)}} · 有效会话 {{person.active_sessions}} 个</p>
   <p v-else>按实际职责分配岗位。新账号首次登录时需修改临时密码。</p>
 </div>
 <span v-if="own" class="iam-tag">当前账号</span>
</div>
<div v-if="person" class="iam-info">
 <p>最近登录　{{when(person.last_login)||'暂无记录'}}</p>
 <p>到期时间　{{when(person.expires_at)||'长期有效'}}</p>
 <p v-if="locked(person)">锁定至　{{when(person.locked_until)}}</p>
</div>
<template v-if="own">
 <p>所属岗位　{{catalog.items.filter(job=>roles.includes(job.id)).map(job=>job.display).join('、')}}</p>
 <p>当前权限　{{person?.permissions.map(p=>catalog.permissions[p]||p).join('、')}}</p>
 <p class="notice" data-testid="iam-self">请在个人账户修改自己的密码。其他账号变更需由另一位管理员操作。</p>
</template>
<template v-else>
 <div v-if="person" class="iam-buttons iam-modes">
   <button v-for="(title,action) in modes" :key="action" type="button" :aria-pressed="mode===action" :data-mode="action" :disabled="action==='unlock'&&!locked(person)" @click="choose(action)">{{title}}</button>
 </div>
 <form class="iam-form" data-testid="iam-account" @submit.prevent="submit">
   <div v-if="mode==='update'" class="iam-fields">
     <label v-if="!person">登录账号
       <input v-model="username" data-testid="person-id" required pattern="[a-z][a-z0-9._\-]{2,39}" maxlength="40" autocomplete="off" placeholder="如 lin_03" autocapitalize="none" :spellcheck="false">
       <span>3 至 40 位，小写字母开头，可含数字、点、下划线和连字符。</span>
     </label>
     <label>显示名称
       <input v-model="display" data-testid="person-display" required maxlength="64" autocomplete="off" placeholder="如 林师傅">
     </label>
     <label>到期时间（北京时间）
       <input v-model="expiry" data-testid="person-expiry" type="datetime-local" :disabled="admin&&!expiry">
       <span>留空表示长期有效。管理员不能设置到期。</span>
     </label>
     <label v-if="person" class="iam-toggle"><input v-model="enabled" data-testid="person-enabled" type="checkbox">启用此账号</label>
   </div>
   <p v-if="mode==='revoke'" class="warning">结束 {{username}} 的全部有效会话。若要阻止该账号再次登录，请在账号授权中取消启用。</p>
   <p v-if="mode==='unlock'" class="warning">确认已核实使用人身份。解除锁定后将清除本轮登录失败记录。</p>
   <p v-if="mode==='reset'" class="warning">重置后原密码和现有会话将失效。请通过安全渠道单独交付临时密码，使用人登录后须立即改密。</p>
   <div v-if="needsPassword" class="iam-fields">
     <label>临时密码
       <input v-model="password" data-testid="person-temp" type="password" required maxlength="128" autocomplete="new-password" placeholder="至少 12 个字符">
     </label>
     <label>确认临时密码
       <input v-model="confirm" data-testid="person-confirm" type="password" required maxlength="128" autocomplete="new-password" placeholder="再次输入临时密码">
     </label>
   </div>
   <template v-if="mode==='update'">
     <fieldset class="iam-grid">
       <legend>所属岗位 · 已选 {{roles.length}} 项</legend>
       <label v-for="job in catalog.items" :key="job.id" :class="{chosen:roles.includes(job.id)}">
         <input v-model="roles" :value="job.id" :data-job="job.id" type="checkbox" :disabled="job.id==='ADMIN'?!!roles.length&&!admin:admin">
         <span>{{job.display}}<code>{{job.id}}</code></span>
       </label>
     </fieldset>
     <div class="iam-info">
       <p data-testid="person-permissions">合并权限　{{access.map(p=>catalog.permissions[p]||p).join('、')||'尚未分配'}}</p>
       <p>{{admin?'账号管理员不能兼任业务岗位。':'管理员须单独任职。切换前，请先取消已选岗位。'}}</p>
     </div>
   </template>
   <p v-if="disabling" class="warning">停用后会立即结束该账号的会话，并阻止再次登录。</p>
   <p v-else-if="person&&mode==='update'">保存变更后，该账号须重新登录。</p>
   <label>操作原因
     <input v-model="reason" required data-testid="person-reason" maxlength="200" autocomplete="off" placeholder="将写入安全记录，请勿填写密码">
   </label>
   <p v-if="error" role="alert" class="warning">{{error}}</p>
   <p v-else-if="problem" aria-live="polite">{{problem}}</p>
   <div class="iam-buttons">
     <button type="submit" data-testid="person-save" :class="disabling||mode==='revoke'?'iam-danger':'solid'" :disabled="!!problem||!reason.trim()||(mode==='update'&&!display.trim())">{{!person?'创建账号':mode!=='update'?'确认'+modes[mode]:disabling?'确认停用':'保存账号'}}</button>
     <button type="button" @click="emit('cancel')">{{person&&mode==='update'?'撤销修改':'取消'}}</button>
   </div>
 </form>
</template>
</template>
