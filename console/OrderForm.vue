<script setup lang="ts">
import {ref, computed} from 'vue'
import {price, sku, type Summary} from './orders'
const props=defineProps<{summary:Summary, disabled:boolean}>()
const emit=defineEmits<{create:[input:{action:string,[k:string]:unknown}]}>()
const shop=ref(1),buyer=ref(1)
const lines=ref([{sku:1,quantity:1}])
const total=computed(()=>lines.value.reduce((n,v)=>n+(props.summary.skus[v.sku-1]?.cents||0)*v.quantity,0))
function add(){
 const next=props.summary.skus.find(s=>!lines.value.some(l=>l.sku===s.id))
 if(next&&lines.value.length<8)lines.value.push({sku:next.id,quantity:1})
}
function confirm(){
 emit('create',{action:'create',shop:shop.value,buyer:buyer.value,lines:lines.value.map(l=>({...l}))})
}
</script>
<template>
<form class="order-form" @submit.prevent="confirm">
 <h3>新建模拟订单</h3>
 <fieldset :disabled="disabled">
  <label>店铺<select v-model.number="shop"><option v-for="s in summary.shops" :key="s.id" :value="s.id">{{s.name}}</option></select></label>
  <label>虚拟客户序号<input data-testid="trade-buyer" type="number" v-model.number="buyer" min="1" :max="summary.buyers" required></label>
  <div v-for="(v,i) in lines" :key="i" class="product-row">
   <label>商品规格<select :data-testid="'trade-product-'+i" v-model.number="v.sku">
    <option v-for="s in summary.skus" :key="s.id" :value="s.id" :disabled="lines.some((l,j)=>j!==i&&l.sku===s.id)">{{sku(s.id)}} · {{s.name}} {{s.grams}} g · {{price(s.cents)}}</option>
   </select></label>
   <label>件数<input type="number" v-model.number="v.quantity" min="1" max="20" required></label>
   <button type="button" v-if="lines.length>1" @click="lines.splice(i,1)">移除</button>
  </div>
  <button type="button" :disabled="lines.length>=8" @click="add" data-testid="trade-add">添加商品</button>
  <button class="primary" data-testid="trade-create">提交模拟单 · {{price(total)}}</button>
 </fieldset>
</form>
</template>
