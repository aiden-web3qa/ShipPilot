<script setup lang="ts">
import {computed,ref} from 'vue'
import {code,sku,labels,stamp,scenarios,clues,price,right,type Order} from './orders'
const props=defineProps<{order:Order,simulated:boolean,shop?:string,disabled:boolean}>()
const emit=defineEmits<{act:[v:{action:string,[k:string]:unknown}],jump:[id:number]}>()
const scenario=ref('ONLY'),amount=ref(''),gross=ref<number>(),wrap=ref<number>(),other=ref(0),condition=ref('待核实')
const net=computed(()=>gross.value===undefined||wrap.value===undefined?undefined:gross.value-wrap.value-other.value)
function act(action:string,fields:Record<string,unknown>={}){
 emit('act',{action,oid:props.order.id,revision:props.order.revision,...fields})
}
function receive(cid:number){act('receive',{cid,gross:gross.value,wrap:wrap.value,condition:condition.value,other:other.value})}
function claim(){
 if(!/^[0-9]+([.][0-9]{1,2})?$/.test(amount.value))return
 const [a,b='']=amount.value.split('.')
 act('claim',{scenario:scenario.value,cents:Number(a)*100+Number(b.padEnd(2,'0'))})
}
function difference(n:number){
 const loss=props.order.net-n
 return (loss>0?'少 ':loss<0?'多 ':'')+Math.abs(loss).toLocaleString('zh-CN')+' g'
}
const returned=computed(()=>props.order.cases.find(c=>c.net!=null)?.net)
const total=computed(()=>props.order.lines.reduce((n,l)=>n+l.quantity*l.grams,0))
</script>
<template>
<article data-testid="trade-detail">
 <header><div><small>{{shop}} · {{stamp(order.ordered)}}</small>
  <h2 data-testid="trade-code">{{simulated?code(order.id):order.id}}</h2></div>
  <strong class="state">{{simulated?labels[order.state]:'工位记录 · 只读'}}</strong>
 </header>
 <template v-if="!simulated">
  <h3>包裹明细</h3>
  <p v-if="!order.lines.length">尚未登记包裹</p>
  <p v-for="(line,i) in order.lines" :key="i">{{line.carrier}} · 尾号 {{line.tail}} · {{line.name}} {{line.sku}} × {{line.quantity}}　{{line.batch}}</p>
  <h3>退货和留证</h3>
  <p v-if="!order.cases.length&&!order.evidence?.length">暂无关联的退货单或留证。</p>
  <p v-for="item in order.cases" :key="item.id">{{item.id}} · {{item.kind}} · {{item.state}}</p>
  <p v-for="(item,i) in order.evidence" :key="i">{{item.station}} · {{item.integrity}} · {{item.completeness}}</p>
 </template>
 <template v-else>
   <div class="weigh" v-if="returned!=null" data-testid="trade-weight">
    <div>发货净重<strong>{{order.net}} g</strong></div>
    <div>退回净重<strong>{{returned}} g</strong></div>
    <div :class="{warn:returned!==order.net}">净重差<strong>{{difference(returned)}}</strong></div>
   </div>
  <div class="ticket">
   <div v-for="line in order.lines" :key="line.sku">
    <span><b>{{line.name}}</b>　{{line.grams}} g × {{line.quantity}} 件</span>
    <strong>{{price(line.cents===undefined?undefined:line.cents*line.quantity)}}</strong>
    <small>{{sku(line.sku)}} · {{line.origin}} · 批次 {{line.batch}}</small>
   </div>
   <div><b>商品规格合计 {{total.toLocaleString('zh-CN')}} g</b><strong>{{price(order.cents)}}</strong></div>
  </div>
  <div v-if="order.buyer"><small>虚拟客户 {{code(order.buyer,'MC-')}} · {{order.region}}</small></div>
  <section class="route-log">
   <h3>发货与物流</h3>
   <template v-if="order.sent">
    <p>{{order.carrier}}　<b data-testid="trade-tracking">{{order.tracking}}</b></p>
    <p>出库毛重 {{order.net+order.ice+order.wrap}} g　包装 {{order.wrap}} g　冰袋 {{order.ice}} g</p>
    <div class="trail"><span>发货 {{stamp(order.sent)}} · {{order.packer}}</span><span v-if="order.signed">签收 {{stamp(order.signed)}}</span><span v-else>运输中</span></div>
   </template>
   <p v-else>尚未发货。模拟发货将按商品规格计算包装和冰袋重量。</p>
   <button v-if="right('shipping')&&order.state==='WAIT'" class="primary" :disabled="disabled" data-testid="trade-dispatch" @click="act('dispatch')">模拟发货</button>
   <button v-if="right('shipping')&&order.state==='SHIPPED'" class="primary" :disabled="disabled" data-testid="trade-sign" @click="act('sign')">模拟签收</button>
  </section>
  <section v-for="c in order.cases" :key="c.id" class="claim" data-testid="trade-case">
   <header><h3>{{scenarios[c.scenario]}} · {{price(c.cents)|| (c.kind==='RETURN'?'退货退款':'仅退款')}}</h3><b>{{labels[c.state]}}</b></header>
   <small>{{code(c.id,'MA-')}} · {{stamp(c.opened)}} · {{c.agent}}</small>
   <p v-if="c.arrived">{{c.condition}} · 包装 {{c.wrap}} g · 夹杂物 {{c.other}} g<br>{{c.tracking}} · {{stamp(c.arrived)}} · {{c.receiver}}</p>
   <p v-else-if="c.kind==='REFUND'">仅退款申请，无实物退回。</p>
   <p class="advice">{{clues[c.scenario]}}</p>
   <form v-if="c.state==='OPEN'&&c.kind==='RETURN'&&right('returns')" @submit.prevent="receive(c.id)">
    <fieldset :disabled="disabled">
     <label>退回毛重 (g)<input type="number" data-testid="trade-gross" min="1" max="2000000" required v-model.number="gross"></label>
     <label>包装 (g)<input type="number" data-testid="trade-wrap" min="1" :max="gross" required v-model.number="wrap"></label>
     <label>夹杂物 (g)<input type="number" data-testid="trade-other" min="0" :max="(gross||0)-(wrap||0)" required v-model.number="other"></label>
     <label>实物状态<select v-model="condition" data-testid="trade-condition"><option v-for="v in ['待核实','完好','压伤','疑似换品','缺件','夹杂物']" :key="v">{{v}}</option></select></label>
     <b v-if="net!==undefined" data-testid="trade-net">{{net>=0?'退回净重 '+net+' g':'扣减超过毛重'}}</b>
     <button class="primary" data-testid="trade-receive" :disabled="net===undefined||net<0">确认模拟收件</button>
    </fieldset>
   </form>
   <p v-else-if="c.reviewed">模拟复核完成 · {{stamp(c.reviewed)}} · {{c.reviewer}}</p>
   <button v-else-if="(c.kind==='REFUND'||c.state==='RECEIVED')&&right('risk')" :disabled="disabled" data-testid="trade-review" @click="act('review',{cid:c.id})">记录已复核</button>
  </section>
  <details v-if="order.history?.length" class="previous">
   <summary>该客户的其他申请（最近 {{order.history.length}} 笔）</summary>
   <button v-for="c in order.history" :key="c.id" :disabled="disabled" @click="emit('jump',c.oid)">{{code(c.oid)}} · {{scenarios[c.scenario]}} · {{price(c.cents)}}</button>
  </details>
  <details v-if="order.state==='SIGNED'&&right('service')&&order.remaining>0" class="new-claim">
   <summary data-testid="trade-after">登记模拟售后 · 可申请 {{price(order.remaining)}}</summary>
   <form @submit.prevent="claim">
    <fieldset :disabled="disabled">
     <label>售后场景<select v-model="scenario" data-testid="trade-reason"><option v-for="(v,k) in scenarios" :key="k" :value="k">{{v}}</option></select></label>
     <label>申请金额（元）<input type="text" inputmode="decimal" pattern="[0-9]{1,7}([.][0-9]{1,2})?" maxlength="10" placeholder="0.00" required v-model.trim="amount" data-testid="trade-amount"></label>
     <button class="primary" :disabled="!(Number(amount)>0)" data-testid="trade-claim">登记申请</button>
    </fieldset>
   </form>
  </details>
  <details v-if="order.events?.length"><summary>人工操作记录</summary>
   <p v-for="(ev,i) in order.events" :key="i">{{stamp(ev.stamp)}}　{{ev.actor}}　{{labels[ev.action]}}</p>
  </details>
 </template>
</article>
</template>
