<script setup lang="ts">
import {computed,ref,watch} from 'vue'
import {when,type AuditEntry} from './identityAdmin'

const props=defineProps<{events:AuditEntry[]}>()
const actions:Record<string,string>={
 setup:'初始化管理员',login:'登录',login_failed:'登录失败',locked:'自动锁定',logout:'退出登录',
 password:'修改密码',password_failed:'密码验证失败',create:'创建账号',update:'变更账号',
 reset:'重置密码',unlock:'解除锁定',revoke:'强制下线',role_save:'保存岗位',role_delete:'删除岗位'
}
// Account changes include an ISO expiration in the server's audit description.
function detail(event:AuditEntry){
 if(!['create','update'].includes(event.action))return event.detail
 return event.detail.replace(/\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$/,iso=>when(iso)+' 到期')
}
const query=ref(''),action=ref(''),page=ref(1),size=20
const kinds=computed(()=>[...new Set(props.events.map(e=>e.action))])
const filtered=computed(()=>props.events.filter(e=>(!action.value||e.action===action.value)&&
 [e.actor,e.target,e.reason,detail(e),e.action,actions[e.action],when(e.at)].join(' ').toLowerCase().includes(query.value.trim().toLowerCase())))
const pages=computed(()=>Math.max(1,Math.ceil(filtered.value.length/size)))
watch([query,action],()=>page.value=1)
</script>
<template>
<section data-testid="iam-events">
 <div class="event-tools">
   <input v-model="query" type="search" aria-label="搜索安全记录" placeholder="搜索操作人、对象、日期或原因" data-testid="event-find">
   <select v-model="action" aria-label="事件类型" data-testid="event-filter">
     <option value="">全部操作</option>
     <option v-for="k in kinds" :key="k" :value="k">{{actions[k]||k}}</option>
   </select>
 </div>
 <p role="status">{{filtered.length?'共 '+filtered.length+' 条记录':'暂无匹配的安全记录。'}}</p>
 <article v-for="event in filtered.slice((page-1)*size,page*size)" :key="event.id" :data-event="event.action">
   <time :datetime="event.at">{{when(event.at)}}<code>#{{event.id}}</code></time>
   <div>
     <b :class="{bad:/failed|locked/.test(event.action)}">{{actions[event.action]||event.action}}</b>
     <span>操作人 {{event.actor}}　对象 {{event.target}}</span>
     <p v-if="event.reason">原因　{{event.reason}}</p>
     <p v-if="event.detail">{{detail(event)}}</p>
   </div>
 </article>
 <div v-if="pages>1" class="iam-buttons">
   <button :disabled="page===1" @click="page--">上一页</button>
   <span>{{page}} / {{pages}}</span>
   <button :disabled="page===pages" @click="page++">下一页</button>
 </div>
</section>
</template>
<style scoped>
.event-tools,article{display:grid;gap:14px;grid-template-columns:minmax(0,1fr) 180px}
article{grid-template-columns:168px minmax(0,1fr);border-bottom:1px solid #e3e9ec;padding:14px 0;font-size:14px}
article b{margin-right:13px}article p{margin:1px 0}
time{font-variant-numeric:tabular-nums;color:#536977}
code{display:block;font-size:12px}
.iam-buttons{margin-top:16px}
@media(max-width:650px){.event-tools,article{grid-template-columns:minmax(0,1fr);gap:6px}code{display:inline;margin-left:9px}}
</style>
