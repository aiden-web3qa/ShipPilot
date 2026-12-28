<script setup lang="ts">
import {computed, onMounted, ref} from 'vue'
import {can} from './identity'
import {code, stamp, labels, scenarios, money, right, price, get, post, errors, type Input, type Listing, type Order, type Summary} from './orders'
import OrderDetail from './OrderDetail.vue'
import OrderForm from './OrderForm.vue'
import type {Desk} from './workbench'
import type {Lab} from './session'
import OrderProof from './OrderProof.vue'

defineProps<{desk:Desk,lab:Lab}>()
const evidence=ref(false)
const empty=()=>({q:'',shop:'',scenario:'',state:'',begin:'',end:''})
const view=ref<'SIM'|'DESK'>('SIM'),filters=ref(empty()),applied=ref(empty())
const summary=ref<Summary>(),list=ref<Listing>(),selected=ref<Order>()
const busy=ref(false),failure=ref(''),success=ref(''),working=ref(''),show=ref(false),pending=ref<Input>()
const seed=ref(773),day=ref(''),more=ref(false),open=ref(false),generation=ref(false)
const simulated=computed(()=>view.value==='SIM')
const pages=computed(()=>list.value?Math.ceil(list.value.total/list.value.size):0)
function fail(e:unknown){
 const reason=e instanceof Error?e.message:''
 failure.value=errors[reason.split(' ')[0]]||'无法完成请求，请检查连接并刷新。'
 return reason.includes('HTTP ')
}
function reset(){evidence.value=false;show.value=false;more.value=false;open.value=false;selected.value=undefined;filters.value=empty();applied.value=empty()}
async function load(page:number,focus?:number) {
 const opts=simulated.value?applied.value:{q:applied.value.q}
 const found=await get<Listing>('list',{source:view.value,page:String(page),...opts})
 list.value=found
 const id=focus||found.items[0]?.id
 selected.value=id?await get<Order>('detail',{source:view.value,id:String(id)}):undefined
}
async function sync(page=1,focus?:number){
 summary.value=await get<Summary>('summary')
 if(!day.value)day.value=summary.value.day
 if(simulated.value&&!summary.value.ready){list.value=undefined;selected.value=undefined;return}
 await load(page,focus)
}
async function run(f:()=>Promise<void>){
 if(busy.value)return
 busy.value=true;failure.value='';success.value=''
 try{await f()}catch(e){fail(e)}finally{busy.value=false;working.value=''}
}
function refresh(){
 const id=selected.value?.id
 void run(()=>sync(list.value?.page||1,id))
}
function source(v:'SIM'|'DESK'){
 if(busy.value||pending.value)return
 reset();view.value=v;list.value=undefined;void run(()=>sync())
}
function query(page=1,submit=false){
 if(busy.value)return
 open.value=false;evidence.value=false;selected.value=undefined;list.value=undefined
 if(submit)applied.value={...filters.value}
 void run(()=>load(page))
}
function select(id:number){
 if(busy.value)return
 void run(async()=>{
   evidence.value=false
   selected.value=undefined
   selected.value=await get<Order>('detail',{source:view.value,id:String(id)})
   open.value=true
 })
}
function shopName(id:number){return summary.value?.shops?.find(s=>s.id===id)?.name}
function submit(input:{action:string,[k:string]:unknown}){
 if(pending.value||busy.value||!simulated.value)return
 pending.value={...input,command_id:crypto.randomUUID()}
 void commit()
}
function commit(){
 const command=pending.value
 if(!command||busy.value)return
 if(!simulated.value){reset();view.value="SIM"}
 return run(async()=>{
   working.value=command.action
   try{
    const result=await post(command)
    pending.value=undefined
    success.value=(result.replayed?'已核对原提交，未重复执行。':'')+labels[command.action]+'成功'+(result.oid?' · '+code(result.oid):'')
    if(command.action==='create'||command.action==='generate')reset()
    if(command.action!=='create'&&command.action!=='generate'&&result.oid){
      // Keep the updated order visible even when its status left the filtered queue.
      filters.value={...empty(),q:code(result.oid)}
      applied.value={...filters.value}
    }
    open.value=!!result.oid
    selected.value=undefined;list.value=undefined;show.value=false
    await sync(1,result.oid)
   }catch(e){
    if(fail(e))pending.value=undefined
   }
 })
}
onMounted(()=>refresh())
</script>

<template>
<section class="trade" data-testid="orders" :aria-busy="busy">
 <header class="trade-head">
  <div class="trade-tabs" aria-label="订单来源">
   <button :disabled="busy" :aria-pressed="simulated" data-testid="trade-sim" @click="source('SIM')">模拟经营</button>
   <button :disabled="busy" :aria-pressed="!simulated" data-testid="trade-desk" @click="source('DESK')">工位订单 {{summary?.desk??''}}</button>
  </div>
  <button :disabled="busy" @click="refresh" data-testid="trade-refresh">刷新</button>
  <button v-if="simulated&&summary?.ready&&right('service')" :disabled="busy||!!pending" @click="show=!show" data-testid="trade-new" class="primary">{{show?'收起表单':'模拟下单'}}</button>
 </header>
 <p v-if="failure" class="bad" role="alert">{{failure}}</p>
 <p v-if="success" class="good" role="status" data-testid="trade-ok">{{success}}</p>
 <p v-if="pending&&!busy" class="bad">提交结果尚未确认。请勿重复登记。<button @click="commit" data-testid="trade-retry">用原编号重试</button></p>
 <p v-if="busy" role="status" class="progress">{{working==='generate'?'正在生成并校验 180 天经营数据，请等待完成后再操作工位。':'正在核对订单…'}}</p>
 <template v-if="summary">
  <div v-if="simulated&&!summary.ready" class="init">
   <h2>准备模拟经营数据</h2>
   <p>5 家虚拟店铺，200 个商品规格，3 万名客户与 30 名模拟员工。系统将一次性生成 10 万笔订单、1 万笔售后，保留原有工位记录。</p>
   <form v-if="can('manage')" @submit.prevent="submit({action:'generate',seed,end_day:day})">
    <label>历史截止日期<input v-model="day" type="date" min="2020-01-01" :max="summary.day" required></label>
    <label>样本种子<input v-model.number="seed" type="number" min="1" max="999999" required></label>
    <label class="consent"><input type="checkbox" v-model="generation" data-testid="trade-accept" required>已确认工位空闲，仅写入本机演练库</label>
    <button class="primary" data-testid="trade-generate" :disabled="busy||!generation||!!pending">生成 10 万笔订单</button>
   </form>
   <p v-else>请联系仓库主管首次生成数据，或切换到工位订单。</p>
  </div>
  <template v-else>
   <div v-if="simulated" class="trade-meta" data-testid="trade-count">
    <b>{{summary.orders.toLocaleString('zh-CN')}} 笔订单</b>
    <span>{{summary.cases.toLocaleString('zh-CN')}} 笔售后</span>
    <button class="plain" :disabled="busy" @click="filters={...empty(),state:'PENDING'};query(1,true)">{{summary.pending.toLocaleString('zh-CN')}} 笔待处理</button>
    <details><summary>经营概况</summary>
     <p>截至 {{summary.end_day}} 的 180 天历史，种子 {{summary.seed}}。后续手动单独立追加。包含 {{summary.skus.length}} 个 SKU、{{summary.buyers}} 名客户、{{summary.staff}} 名模拟员工。</p>
     <div v-for="s in summary.shops" :key="s.id">{{s.name}}　{{s.orders.toLocaleString('zh-CN')}} 单　{{price(s.cents)}}</div>
     <details v-if="summary.audit"><summary>最近操作</summary>
      <p v-for="(ev,i) in summary.audit" :key="i">{{stamp(ev.stamp)}}　{{ev.actor}}　{{labels[ev.action]}} {{ev.oid?code(ev.oid):''}}</p>
     </details>
    </details>
   </div>
   <p v-else>当前账号所属店铺的工位订单。只读查询，物流单号仅显示尾号。未采集的金额和重量留空。</p>
   <OrderForm v-if="show&&simulated" :summary="summary" :disabled="busy||!!pending" @create="submit"/>
   <form class="trade-search" @submit.prevent="query(1,true)">
    <input type="search" v-model.trim="filters.q" aria-label="按单号或商品查找" data-testid="trade-q" maxlength="100" :placeholder="simulated?'单号、回执、采集编号、SKU、批次或品名':'订单号、外部单号、运单号、退货号或回执'">
    <template v-if="simulated">
     <select v-model="filters.shop" aria-label="店铺" data-testid="trade-shop"><option value="">全部店铺</option><option v-for="s in summary.shops" :key="s.id" :value="String(s.id)">{{s.name}}</option></select>
     <select v-model="filters.state" aria-label="订单进度" data-testid="trade-state"><option value="">全部进度</option><option v-for="s in ['WAIT','SHIPPED','SIGNED','AFTER','PENDING','MANUAL']" :key="s" :value="s">{{labels[s]}}</option></select>
     <select v-model="filters.scenario" data-testid="trade-scenario" aria-label="售后场景"><option value="">全部场景</option><option v-for="(name,key) in scenarios" :key="key" :value="key">{{name}}</option></select>
     <button type="button" :aria-expanded="more" @click="more=!more">日期{{filters.begin||filters.end?' ✓':''}}</button>
    </template>
    <button class="primary" :disabled="busy" data-testid="trade-find">查单</button>
    <button class="plain" type="button" :disabled="busy" data-testid="trade-reset" @click="filters=empty();query(1,true)">清空</button>
    <div v-if="more&&simulated" class="range"><label>下单自<input type="date" v-model="filters.begin" :max="filters.end"></label>
      <label>至<input type="date" v-model="filters.end" :min="filters.begin"></label></div>
   </form>
   <div v-if="list" class="trade-split" :class="{opened:open&&selected}">
    <div class="register">
     <div class="pager">
      <b data-testid="trade-total">{{list.total.toLocaleString('zh-CN')}} 笔</b>
      <span v-if="pages">{{list.page}} / {{pages}}</span>
      <button :disabled="busy||list.page===1" @click="query(list.page-1)" data-testid="trade-prev">上一页</button>
      <button :disabled="busy||list.page>=pages" @click="query(list.page+1)" data-testid="trade-next">下一页</button>
     </div>
     <div class="entries" data-testid="trade-list">
      <p v-if="!list.total" class="empty">{{simulated?'没有符合条件的订单。请检查筛选条件或编号。':'没有匹配的工位记录。'}} </p>
      <button v-for="row in list.items" :key="row.id" :aria-pressed="row.id===selected?.id" :disabled="busy" class="entry" @click="select(row.id)">
       <span><b>{{simulated?code(row.id):row.id}}</b><strong v-if="simulated" :class="{warn:!!row.reason}">{{scenarios[row.reason||'']||labels[row.state]}}</strong></span>
       <span v-if="simulated">{{row.product}} · 共 {{row.units}} 件 <b v-if="money()">{{price(row.cents)}}</b></span>
       <span><small>{{simulated?shopName(row.shop):'工位订单'}}</small> <small>{{stamp(row.ordered)}}</small></span>
      </button>
     </div>
    </div>
    <div class="document" v-if="selected">
     <button class="mobile-back" @click="open=false" data-testid="trade-back">返回列表</button>
     <div class="dossier-tabs" aria-label="查看订单内容">
       <button type="button" data-testid="order-info" :aria-pressed="!evidence" @click="evidence=false">订单明细</button>
       <button type="button" data-testid="order-evidence" :aria-pressed="evidence" :disabled="busy||!!pending" @click="evidence=true;open=true">原片与售后证据</button>
     </div>
     <OrderProof v-if="evidence" :key="view+selected.id" :source="view" :desk="desk" :order="selected" :lab="lab" @changed="refresh"/>
     <OrderDetail v-else :key="String(selected.id)+':'+selected.revision" :simulated="simulated" :order="selected"
       :disabled="busy||!!pending" :shop="simulated?shopName(selected.shop):'SHOP-A'" @act="submit" @jump="select"/>
    </div>
   </div>
  </template>
 </template>
 <p class="notice">仅供隔离演练。所有金额为模拟人民币，复核不会触发真实退款。时间按北京时间显示。</p>
</section>
</template>
<style src="./orders.css"></style>
