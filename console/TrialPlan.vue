<script setup lang="ts">
import {computed, ref, watch} from 'vue'
import {principal} from './identity'
import {stamp} from './storage'
import {sites,type Plan,type TrialState} from './trial'
import type {Site} from './session'

const props=defineProps<{state:TrialState,locked:boolean}>()
const emit=defineEmits<{review:[plan:Plan],cancel:[]}>()
const local=(at:number)=>stamp(new Date(at).toISOString()).slice(0,16).replace(' ','T')
const initial=Date.parse(props.state.now)
const start=ref(local(initial)),end=ref(local(initial+2*3600000))
const station=ref<Site>('ST-03'),primary=ref(''),backup=ref(''),reviewers=ref<string[]>([])
const orders=ref<string[]>([]),filter=ref(''),limit=ref(1),reserve=ref(20),minutes=ref(10)
const eligible=computed(()=>props.state.people.filter(p=>p.username!==principal.value?.username))
const handlers=computed(()=>eligible.value.filter(p=>p.permissions.includes(station.value==='ST-03'?'shipping':'returns')))
const reviewTeam=computed(()=>eligible.value.filter(p=>p.permissions.some(k=>k==='service'||k==='risk')&&![primary.value,backup.value].includes(p.username)))
const results=computed(()=>props.state.orders.filter(n=>n.toUpperCase().includes(filter.value.trim().toUpperCase())))
const instant=(s:string)=>Date.parse(s+':00+08:00')
const length=computed(()=>(instant(end.value)-instant(start.value))/60000)
const durationOK=computed(()=>Number.isInteger(length.value)&&length.value>=15&&length.value<=720)
const capacity=computed(()=>Math.floor(length.value*reviewers.value.length*(100-reserve.value)/(100*minutes.value)))
const bounds=(n:number,min:number,max:number)=>Number.isInteger(n)&&n>=min&&n<=max
const inputsOK=computed(()=>bounds(minutes.value,1,120)&&bounds(reserve.value,0,80))
const valid=computed(()=>!!primary.value&&!!backup.value&&primary.value!==backup.value&&
 durationOK.value&&instant(start.value)>=initial-15*60000&&instant(start.value)<=initial+7*86400000&&
 inputsOK.value&&bounds(reviewers.value.length,1,10)&&bounds(orders.value.length,1,100)&&bounds(limit.value,1,orders.value.length))
watch(station,()=>{primary.value='';backup.value=''})
watch([primary,backup],()=>{reviewers.value=reviewers.value.filter(n=>reviewTeam.value.some(p=>p.username===n))})
function review(){
 if(props.locked||!valid.value)return
 emit('review',{station:station.value,orders:[...orders.value],limit:limit.value,
  start:new Date(instant(start.value)).toISOString(),end:new Date(instant(end.value)).toISOString(),
  primary:primary.value,backup:backup.value,reviewers:[...reviewers.value],minutes:minutes.value,reserve:reserve.value})
}
</script>
<template>
<form class="plan" data-testid="trial-plan" @submit.prevent="review">
 <fieldset :disabled="locked">
  <legend>安排试点班次</legend>
  <div class="grid three">
   <label>工位<select v-model="station" data-testid="trial-station"><option v-for="(label,id) in sites" :key="id" :value="id">{{label}}</option></select></label>
   <label>开始时间（北京）<input type="datetime-local" data-testid="trial-start" v-model="start" required></label>
   <label>结束时间（北京）<input type="datetime-local" data-testid="trial-end" v-model="end" required></label>
  </div>
  <p :class="{warn:!durationOK||instant(start)<initial-900000||instant(start)>initial+604800000}">
   每班 15 分钟至 12 小时。开始时间最早为 15 分钟前，最迟为 7 天后。
  </p>
  <div class="grid two">
   <label>主班人员<select v-model="primary" data-testid="trial-primary" required>
    <option value="">选择主班人员</option><option v-for="p in handlers" :key="p.username" :value="p.username" :disabled="p.username===backup">{{p.display}} · {{p.username}}</option>
   </select></label>
   <label>备用人员<select v-model="backup" data-testid="trial-backup" required>
    <option value="">选择备用人员</option><option v-for="p in handlers" :key="p.username" :value="p.username" :disabled="p.username===primary">{{p.display}} · {{p.username}}</option>
   </select></label>
  </div>
  <p v-if="handlers.length<2" class="warn">至少需要两名有该工位权限的人员。请联系管理员核对账号、岗位和首次改密状态。</p>
 </fieldset>
 <fieldset :disabled="locked">
  <legend>订单白名单</legend>
  <div class="grid two">
   <label>查找已导入订单<input data-testid="trial-filter" type="search" v-model="filter" placeholder="输入订单编号" autocomplete="off"></label>
   <label>最多开录（单）<input data-testid="trial-limit" type="number" min="1" :max="Math.max(1,orders.length)" v-model.number="limit" required></label>
  </div>
  <div class="choices" v-if="results.length">
   <label v-for="order in results" :key="order" class="check">
    <input type="checkbox" v-model="orders" :value="order" :disabled="orders.length>=100&&!orders.includes(order)" :data-trial-order="order">
    <code>{{order}}</code>
   </label>
  </div>
  <p v-else class="warn">{{state.orders.length?'没有匹配的订单，请调整搜索。':'暂无订单。请发货或售后人员先导入本店模拟订单，再刷新列表。'}}</p>
  <div class="rowline">
   <p :class="{warn:orders.length&&!bounds(limit,1,orders.length)}">已选 {{orders.length}} / 100 单，开录限额不得超过已选订单数。中止录制也占用名额。</p>
   <button type="button" v-if="orders.length" class="link" @click="orders=[]">清空已选</button>
  </div>
  <p v-if="orders.length" class="selected" data-testid="trial-selected">{{orders.join('、')}}</p>
 </fieldset>
 <fieldset :disabled="locked">
  <legend>人工处理能力</legend>
  <p>选择 1 至 10 名售后或风控人员。申请人、复核主管、主班、备用和人工处理人员须分别安排。</p>
  <div class="choices" v-if="reviewTeam.length">
   <label v-for="p in reviewTeam" :key="p.username" class="check">
    <input type="checkbox" v-model="reviewers" :value="p.username" :disabled="reviewers.length>=10&&!reviewers.includes(p.username)" :data-trial-worker="p.username">{{p.display}} · {{p.username}}
   </label>
  </div>
  <p v-else class="warn">尚无可用的售后或风控人员，请核对授权和人员安排。</p>
  <div class="grid three">
   <label>每件用时（分钟）<input data-testid="trial-minutes" type="number" v-model.number="minutes" min="1" max="120" required></label>
   <label>预留机动时间（%）<input data-testid="trial-reserve" type="number" v-model.number="reserve" min="0" max="80" required></label>
   <div class="projection" data-testid="trial-projection">
    <span>整班预计最多可处理</span>
    <b v-if="durationOK&&inputsOK">{{capacity}} 件</b><b v-else>待核对</b>
   </div>
  </div>
  <p v-if="valid&&capacity<limit" class="warn" data-testid="trial-insufficient">整班处理能力低于开录限额。可提交复核，但当前安排无法放行。</p>
  <p v-else>按整班时长、人数和预留时间估算。实际放行时还要扣除已用时间，并计入白名单内的待办。</p>
 </fieldset>
 <div class="buttons">
  <button class="solid" data-testid="trial-review" :disabled="locked||!valid">核对申请</button>
  <button type="button" :disabled="locked" @click="emit('cancel')" data-testid="trial-dismiss">放弃填写</button>
 </div>
</form>
</template>
<style scoped src="./trial.css"></style>
