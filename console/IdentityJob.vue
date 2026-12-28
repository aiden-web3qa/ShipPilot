<script setup lang="ts">
import {computed,ref} from 'vue'
import {type Job,type Command} from './identityAdmin'

const props=defineProps<{job?:Job,permissions:Record<string,string>,error:string}>()
const emit=defineEmits<{apply:[cmd:Command],cancel:[],copy:[job:Job]}>()
const job=props.job
const initial=job?.revision?job:undefined
const id=ref(initial?.id||''),display=ref(job?.display||''),reason=ref('')
const selected=ref(job?.permissions.slice()||[])
const removing=ref(false)
const valid=computed(()=>reason.value.trim()&&(
 removing.value?initial&&!initial.assigned:display.value.trim()&&id.value&&selected.value.length
))
function submit(){
 if(!valid.value||initial?.builtin)return
 const common={id:id.value,revision:initial?.revision||0,reason:reason.value.trim()}
 if(removing.value){
   emit('apply',{op:'role_delete',body:common,selection:'',feedback:'岗位 '+id.value+' 已删除。'})
 }else{
   emit('apply',{op:'role_save',body:{...common,display:display.value.trim(),permissions:selected.value},
     selection:id.value,feedback:'已保存岗位 '+id.value+' 的权限。'})
 }
}
</script>
<template>
<div class="iam-head">
 <div>
   <h2>{{initial?.display||'新建岗位'}}</h2>
   <p v-if="initial">{{initial.builtin?'系统内置 · 只读':'自定义岗位'}} · {{initial.id}} · 已分配 {{initial.assigned}} 个账号</p>
   <p v-else>自定义岗位可分配多项业务权限。账号管理权限仅限内置管理员。</p>
 </div>
 <button v-if="initial&&!initial.permissions.includes('accounts')" type="button" data-testid="job-copy" @click="emit('copy',initial)">复制为新岗位</button>
</div>
<form class="iam-form" data-testid="iam-job" @submit.prevent="submit">
 <div v-if="!initial?.builtin&&!removing" class="iam-fields">
   <label>岗位代码
     <input v-model="id" data-testid="job-id" placeholder="如 RETURN_LEAD" pattern="[A-Z][A-Z0-9_]{2,31}" title="3 至 32 位，以大写字母开头，可含大写字母、数字、下划线" maxlength="32" required :disabled="!!initial" autocomplete="off">
     <span v-if="!initial">3 至 32 位，大写字母开头，可含数字、下划线。保存后不能修改。</span>
   </label>
   <label>岗位名称
     <input v-model="display" data-testid="job-display" placeholder="如 退货组长" maxlength="64" required autocomplete="off">
   </label>
 </div>
 <template v-if="!removing">
   <fieldset class="iam-grid" :disabled="initial?.builtin">
     <legend>岗位权限 · 已选 {{selected.length}} 项</legend>
     <label v-for="(name,key) in permissions" :key="key" :class="{chosen:selected.includes(key)}">
       <input v-model="selected" :value="key" :data-permission="key" :disabled="key==='accounts'" type="checkbox">
       <span>{{name}}<code>{{key}}</code></span>
     </label>
   </fieldset>
   <p v-if="selected.includes('originals')" class="warning">读取原件还需要售后或风控权限。可在此勾选，也可通过同一账号的其他岗位授予。</p>
 </template>
 <template v-if="!initial?.builtin">
   <p v-if="removing" class="warning">确认删除岗位 {{initial?.display}}（{{id}}）？删除后无法恢复。</p>
   <p v-else-if="initial?.assigned" class="warning">此岗位已分配给 {{initial.assigned}} 个账号。保存修改后相关人员需重新登录。删除前须先在账号管理中撤销该岗位。</p>
   <label>操作原因
     <input v-model="reason" data-testid="job-reason" autocomplete="off" maxlength="200" required placeholder="将写入安全记录，请勿填写密码">
   </label>
   <p v-if="error" class="warning" role="alert">{{error}}</p>
   <div class="iam-buttons">
     <button type="submit" :class="removing?'iam-danger':'solid'" :disabled="!valid" data-testid="job-save">{{removing?'确认删除':'保存岗位'}}</button>
     <button type="button" @click="emit('cancel')">{{initial&&!removing?'撤销修改':'取消'}}</button>
     <button v-if="initial&&!removing" class="iam-danger-link" type="button" :disabled="!!initial.assigned" data-testid="job-delete" @click="removing=true;reason=''">删除岗位</button>
   </div>
 </template>
</form>
</template>
