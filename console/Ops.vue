<script setup lang="ts">
import {ref,onMounted,onUnmounted} from 'vue'
import {request} from './session'
type Gate={shop_id:string,revision:number,write_enabled:boolean,submission_enabled:boolean,recycle_enabled:boolean,workers_enabled:boolean,reason:string}
type Health={notices:{delivery_id:string,return_id:string,recipient_ref:string,owner_id:string,due_at:string}[],jobs:number,pending:number,free:number,stations:Record<string,string[]>,audit:string,unpublished:number,due:number,failed:number,oldest:string|null,waiting_sign:number,gates:Gate[]}
const info=ref<Health>(),error=ref(''),busy=ref(false),note=ref('')
const tickets=ref<Record<string,string>>({})
async function recordNotice(id:string){
 busy.value=true
 try{await request('/lab/notices',undefined,{delivery_id:id,reference:tickets.value[id]});delete tickets.value[id];await load()}catch{error.value='登记未完成，请核对权限与已有记录。'}finally{busy.value=false}
}
let t:number
async function load(){try{info.value=await request('/lab/ops');error.value=''}catch(e){error.value='状态不可用，请停止新增作业并核查本地服务。'}}
async function toggle(g:Gate){
 busy.value=true
 try{await request('/lab/gates',undefined,{shop:g.shop_id,version:g.revision,enable:!g.write_enabled,reason:note.value});note.value='';await load()}catch(e){error.value='版本已变更或请求失败，请重新核对。'}finally{busy.value=false}
}
onMounted(()=>{void load();t=window.setInterval(load,5000)})
onUnmounted(()=>clearInterval(t))
</script>
<template>
<p v-if="error" role="alert" class="warning">{{error}}</p>
<template v-if="info"><section><div class="line"><h2>工位与积压</h2><button @click="load">刷新状态</button></div>
<div class="compare"><div v-for="(issues,station) in info.stations" :key="station"><b>{{station}}</b><p :class="{bad:issues.length}">{{issues.join('、')||'自检正常'}}</p></div></div>
<p>本机可用 {{(info.free/1073741824).toFixed(1)}} GiB　·　待传 {{info.pending}} 单</p>
<p>后台任务 {{info.jobs}}　失败 {{info.failed}}　签收待核 {{info.waiting_sign}}　待发布事件 {{info.unpublished}}</p>
<p>最早任务 {{info.oldest?new Date(info.oldest).toLocaleString():'无'}}　·　临期或期限未知 {{info.due}} 单</p>
<p>审计链　{{info.audit}}</p></section>
<section><h2>更正通知 · 模拟主管</h2>
<p v-if="!info.notices.length">暂无待登记的通知。</p>
<div v-for="n in info.notices" :key="n.delivery_id" class="row">
<b>{{n.return_id}} · 接收方 {{n.recipient_ref}}</b><p>{{n.owner_id}} · {{new Date(n.due_at).toLocaleString()}} 前处理</p>
<label>已有通知凭据编号<input v-model="tickets[n.delivery_id]" maxlength="120"></label>
<button :disabled="busy||!tickets[n.delivery_id]?.trim()" @click="recordNotice(n.delivery_id)">登记凭据</button>
<p>系统只登记现有记录，不会发送消息。</p></div></section>
<section><h2>店铺演练开关</h2><p>暂停后保留原件和在途记录。恢复仅开启模拟写入与任务领取，不打开外发和回收。</p>
<label>操作依据<input style="width:100%;box-sizing:border-box;padding:10px" v-model="note" placeholder="填写停用或复核原因"></label>
<div class="row" v-for="g in info.gates" :key="g.shop_id"><b>{{g.shop_id}} · {{g.write_enabled?'模拟运行':'暂停写入'}} · 版本 {{g.revision}}</b>
<p>外发 {{g.submission_enabled?'授权核验':'关闭'}}　回收 {{g.recycle_enabled?'逐件核验':'关闭'}}　任务 {{g.workers_enabled?'可领取':'暂停'}}</p>
<button :disabled="busy||!note.trim()" @click="toggle(g)">{{g.write_enabled?'暂停新增':'恢复模拟写入'}}</button></div>
<p class="warning">现场设备、断网耐久与平台条件待签认。当前无生产放行。</p></section></template>
</template>
