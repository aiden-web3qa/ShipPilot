<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {iam,type Principal} from './identity'
import {labels,when,state,type Account,type Catalog,type Command,type Job,type AuditEntry} from './identityAdmin'
import IdentityCredentials from './IdentityCredentials.vue'
import IdentityAccount from './IdentityAccount.vue'
import IdentityJob from './IdentityJob.vue'
import IdentityEvents from './IdentityEvents.vue'

const props=defineProps<{panel:string,user:Principal}>()
const emit=defineEmits<{signed:[user:Principal]}>()
const users=computed(()=>props.panel==='users')
const accounts=ref<Account[]>([]),catalog=ref<Catalog>({items:[],permissions:{}}),events=ref<AuditEntry[]>([])
const query=ref(''),filter=ref(''),role=ref(''),selection=ref(''),creating=ref(false),copy=ref<Job>()
const loading=ref(false),saving=ref(false),failed=ref(''),error=ref(''),success=ref(''),version=ref(0)
const jobNames=computed(()=>new Map(catalog.value.items.map(j=>[j.id,j.display])))
const list=computed(()=>{
 const q=query.value.trim().toLowerCase()
 if(users.value)return accounts.value
   .filter(a=>(!filter.value||state(a)===filter.value)&&(!role.value||a.roles.includes(role.value)))
   .map(a=>({id:a.username,name:a.display,badge:state(a),info:a.roles.map(id=>jobNames.value.get(id)||id).join('、')}))
   .filter(item=>[item.id,item.name,item.info].join(' ').toLowerCase().includes(q))
 return catalog.value.items
   .filter(j=>(!filter.value||filter.value===(j.builtin?'内置':'自定义'))&&
      [j.id,j.display,...j.permissions.map(k=>catalog.value.permissions[k]||k)].join(' ').toLowerCase().includes(q))
   .map(j=>({id:j.id,name:j.display,badge:j.builtin?'内置':'自定义',info:j.permissions.length+' 项权限 · '+j.assigned+' 个账号'}))
})
const key=computed(()=>creating.value?'':(list.value.find(i=>i.id===selection.value)||list.value[0])?.id)
const person=computed(()=>accounts.value.find(p=>p.username===key.value))
const job=computed(()=>copy.value||catalog.value.items.find(j=>j.id===key.value))
function resetFilters(){query.value=filter.value=role.value=''}
function select(id='',newItem=false,source?:Job){
 selection.value=id;creating.value=newItem
 copy.value=source?{...source,id:'',display:source.display.slice(0,59)+' 副本',revision:0,builtin:false,assigned:0}:undefined
 success.value=error.value=''
 version.value++
}
let request=0
async function refresh(id=key.value||'',message=''){
 const current=++request
 failed.value='';loading.value=true
 select(id)
 success.value=message
 try{
   if(props.panel==='events'){
     const data=await iam<{items:AuditEntry[]}>('audit')
     if(request===current)events.value=data.items
   }else if(props.panel!=='profile'){
     const [jobs,people]=await Promise.all([iam<Catalog>('roles'),users.value?iam<{items:Account[]}>('users'):{items:[]}])
     if(request===current){catalog.value=jobs;accounts.value=people.items}
   }
 }catch(e){if(request===current)failed.value=(e as Error).message}
 finally{if(request===current)loading.value=false}
}
async function apply(cmd:Command){
 if(saving.value||loading.value)return
 const current=request
 saving.value=true;error.value=success.value=''
 try{
   await iam(cmd.op,cmd.body)
   if(current!==request)return
   resetFilters()
   await refresh(cmd.selection,cmd.feedback)
 }catch(e){if(request===current)error.value=(e as Error).message}
 finally{saving.value=false}
}
watch(()=>props.panel,()=>{resetFilters();void refresh('')},{immediate:true})
watch(key,()=>{error.value=''})
</script>
<template>
<div class="iam" data-testid="iam-admin" :aria-busy="loading||saving">
 <div v-if="panel==='profile'" class="iam-split profile">
   <section>
     <h2>{{user.display}}</h2>
     <p><code>{{user.username}}</code></p>
     <div class="iam-info">
       <p>所属店仓　{{user.shop}} / {{user.warehouse}}</p>
       <p>岗位代码　{{user.roles.join('、')}}</p>
       <p>当前权限　{{user.permissions.map(p=>labels[p]||p).join('、')}}</p>
     </div>
     <p>账号到期　{{when(user.account_expires_at)||'长期有效'}}</p>
     <p>会话到期　{{when(user.expires_at)}}（北京时间）</p>
     <p>连续 30 分钟未操作需要重新登录。离开共用工位前请退出账号。</p>
   </section>
   <section>
     <h2>修改个人密码</h2>
     <p>修改成功后其他会话将失效。</p>
     <IdentityCredentials flow="password" :user="user" @signed="emit('signed',$event)"/>
   </section>
 </div>
 <template v-else>
   <div class="iam-head iam-toolbar">
     <p>{{users?'为每位使用人创建独立账号，分配岗位并管理登录状态。':panel==='roles'?'内置岗位只读，可复制业务岗位后调整权限。':'最近 500 条登录和权限操作。'}}时间均为北京时间。</p>
     <div class="iam-buttons">
       <button type="button" data-testid="iam-refresh" :disabled="saving||loading" @click="refresh()">刷新</button>
       <button v-if="panel!=='events'" type="button" data-testid="iam-add" class="solid" :disabled="saving||loading||!!failed" @click="select('',true)">＋ 新建{{users?'账号':'岗位'}}</button>
     </div>
   </div>
   <p v-if="success" class="notice" role="status" data-testid="iam-result">{{success}}</p>
   <p v-if="failed" class="warning" role="alert">读取失败，请刷新后重试。{{failed}}</p>
   <p v-else-if="loading" role="status">正在读取…</p>
   <IdentityEvents v-else-if="panel==='events'" :events="events"/>
   <fieldset v-else class="iam-split" :disabled="saving">
     <section class="directory">
       <input v-model="query" data-testid="iam-find" type="search" :placeholder="users?'搜索账号、姓名或岗位':'搜索岗位或权限'" aria-label="搜索" autocomplete="off">
       <div class="filters">
         <select v-model="filter" data-testid="iam-filter" aria-label="筛选">
           <option value="">{{users?'全部状态':'全部类型'}}</option>
           <option v-for="s in users?['正常','待改密','已停用','已锁定','已到期']:['内置','自定义']" :key="s">{{s}}</option>
         </select>
         <select v-if="users" v-model="role" data-testid="iam-job-filter" aria-label="岗位">
           <option value="">全部岗位</option>
           <option v-for="j in catalog.items" :key="j.id" :value="j.id">{{j.display}}</option>
         </select>
       </div>
       <p>共 {{list.length}} 个{{users?'账号':'岗位'}}</p>
       <div class="items">
         <button v-for="item in list" :key="item.id" type="button" :data-item="item.id" :aria-current="item.id===key?'true':undefined" @click="select(item.id)">
           <span><b>{{item.name}}</b><span class="iam-tag" :class="{muted:['已到期','已停用','内置'].includes(item.badge),attention:['待改密','已锁定'].includes(item.badge)}">{{item.badge}}</span></span>
           <code>{{item.id}}</code>
           <span>{{item.info}}</span>
         </button>
         <button v-if="!list.length" type="button" @click="resetFilters">无匹配结果，清除筛选</button>
       </div>
     </section>
     <section v-if="key||creating" :key="version+':'+key">
       <IdentityAccount v-if="users" :catalog="catalog" :person="person" :self="user.username" :error="error" @apply="apply" @cancel="select(key)" @clear="error=''"/>
       <IdentityJob v-else :job="job" :permissions="catalog.permissions" :error="error" @apply="apply" @cancel="select(key)" @copy="select('',true,$event)"/>
     </section>
     <section v-else><p>未找到{{users?'账号':'岗位'}}，请更换关键词或筛选条件。</p></section>
   </fieldset>
 </template>
</div>
</template>

<style scoped>
.iam{line-height:1.6;color:#162f40;overflow-wrap:anywhere}
.iam-split{display:grid;gap:18px;align-items:start;grid-template-columns:minmax(240px,30%) minmax(0,1fr);margin:0;padding:0;border:0;min-inline-size:0}
.iam section{min-width:0;padding:clamp(15px,1.8vw,25px)}
.profile{margin-top:17px}
.iam :deep(.iam-head),.iam :deep(.iam-buttons){display:flex;gap:9px;align-items:center;flex-wrap:wrap}
.iam :deep(.iam-head){justify-content:space-between}
.iam :deep(.iam-head>div){min-width:0}
.iam :deep(.iam-head p){margin:2px 0}
.iam-toolbar{margin-bottom:14px}
.iam :deep(button){padding:8px 14px;min-height:40px;font-size:14px}
.iam :deep(.iam-tag){background:#e1f4ee;color:#056557;font-size:12px;line-height:1.8;padding:0 7px;flex:none;border-radius:4px}
.iam .iam-tag.muted{color:#526670;background:#ecf0f3}
.iam .iam-tag.attention{color:#8c4617;background:#fff1de}
.iam :deep(.iam-info){display:grid;gap:4px;grid-template-columns:minmax(0,1fr);background:#f2f6f7;border-radius:6px;padding:12px 15px;margin:14px 0}
.iam :deep(.iam-info p){margin:0}
.iam>.notice{margin:0 0 14px}
.iam :deep(.iam-form){display:grid;grid-template-columns:minmax(0,1fr);gap:16px;margin-top:18px}
.iam :deep(.iam-form p),.iam :deep(.iam-form .iam-info){margin:0}
.iam :deep(.iam-fields){display:grid;grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr));gap:12px}
.iam :deep(.iam-form label){font-size:14px;align-self:start;min-width:0}
.iam :deep(.iam-form label:not(.iam-grid label,.iam-toggle)){display:grid;grid-template-columns:minmax(0,1fr);cursor:default;gap:5px}
.iam :deep(.iam-form label:not(.iam-grid label) span){color:#566e7c;font-size:12px}
.iam :deep(.iam-form .iam-toggle){align-self:center}
.iam :deep(input:not([type=checkbox])),.iam :deep(select){font:14px/1.55 "Segoe UI","Microsoft YaHei",sans-serif;color:#203746;background:white;border-radius:6px;border:1px solid #bdcbd1;width:100%;padding:8px 10px;min-height:41px;min-width:0}
.iam :deep(input:disabled:not([type=checkbox])){background:#eef3f4;color:#61747f}
.iam :deep(.iam-grid){margin:0;border:0;padding:0;min-inline-size:0;display:grid;grid-template-columns:repeat(auto-fit,minmax(min(170px,100%),1fr));gap:8px}
.iam :deep(.iam-grid legend){font-size:14px;padding:0;margin-bottom:8px;font-weight:600}
.iam :deep(.iam-grid label){border:1px solid #d5dfe4;border-radius:6px;padding:8px 10px;align-self:stretch;gap:8px;line-height:1.45}
.iam :deep(.iam-grid label.chosen){border-color:#73aaa0;color:#065e55;background:#eff9f6}
.iam :deep(.iam-grid label:has(:disabled)){cursor:default}
.iam :deep(input[type=checkbox]){flex:none;margin:0}
.iam :deep(.iam-grid code){display:block;color:#627485;font-size:12px}
.iam :deep(.iam-modes){margin-top:14px}
.iam :deep(.iam-modes [aria-pressed=true]){color:#076b62;border-color:#73aaa0;background:#eff9f6;font-weight:600}
.iam :deep(.iam-danger-link){margin-left:auto;color:#9e3926}
.iam :deep(.iam-danger){color:white;background:#9e3926;border-color:#9e3926}
.directory .filters{display:flex;gap:8px;margin-top:10px}
.directory .filters select{padding-inline:5px}
.directory p{font-size:13px}
.items{display:grid;grid-template-columns:minmax(0,1fr);gap:5px;max-height:68vh;overflow:auto;margin:3px -7px -6px;padding:6px}
.items button{text-align:left;width:100%;border-color:transparent;overflow-wrap:anywhere;padding:10px 12px;line-height:1.55}
.items button:not([aria-current]){border-bottom-color:#e3ebed}
.items [aria-current]{background:#eef8f7;border-color:#98bfbb;box-shadow:inset 3px 0 #076b62;color:#065b55}
.items button>span{display:flex;justify-content:space-between;align-items:flex-start;gap:8px}
.items button>span:last-child{font-size:12px;color:#526873}
.items code{font-size:13px}
@media(max-width:1040px){
 .iam-split{grid-template-columns:minmax(0,1fr)}
 .items{grid-template-columns:repeat(auto-fit,minmax(min(218px,100%),1fr));max-height:225px}
 .directory{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);column-gap:12px}
 .directory .filters{margin:0}.directory p,.directory .items{grid-column:1/-1}
}
@media(max-width:590px){
 .directory{display:block}.directory .filters{margin-top:8px}.iam-split{gap:12px}.iam :deep(button){padding-inline:11px}
 .iam :deep(.iam-grid){grid-template-columns:repeat(auto-fit,minmax(min(126px,100%),1fr))}
 .iam :deep(.iam-modes){display:grid;grid-template-columns:repeat(2,minmax(0,1fr))}
 .iam :deep(.iam-grid label){padding:8px 7px;gap:6px;font-size:13px}
}
</style>
