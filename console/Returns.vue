<script setup lang="ts">
import {ref,onMounted} from 'vue'
import {request,type Lab} from './session'
type Case={return_id:string,version:number,status:string,next_action:string}
const refund=ref(false),ab=ref('01'),busy=ref(false),msg=ref(''),tracking=ref('IN-9016'),rows=ref<Case[]>([]),latest=ref(''),err=ref('')
async function update(action?:string,r?:Case){
  busy.value=true;err.value=''
  try{
    const lab:Lab=await request('/lab/state')
    if(action==='submit'){
      const id=crypto.randomUUID()
      const job=await request('/v1/returns',lab.auth.source,{return_id:'R-'+id,external_return_no:'EXT-'+id,shop_id:'SHOP-A',order_id:'O-2601',platform:'DEMO',
         event_id:crypto.randomUUID(),occurred_at:new Date().toISOString(),deadline_at:null,kind:refund.value?'REFUND_ONLY':'RETURN_REFUND',reason_code:'QUANTITY',
         expected_tracking:refund.value?[]:[tracking.value],lines:[{package_line_id:'L-'+ab.value,quantity:1}]})
      latest.value=job.return_id
      msg.value=refund.value?'已受理，按申请材料复核':'已受理，等待退回包裹'
    }
    if(r){
      await request('/v1/returns/'+r.return_id+'/settlements',lab.auth.source,{action:'CANCEL',reference:null,reason:'模拟来源撤回',event_id:crypto.randomUUID(),expected_version:r.version})
      msg.value='已撤销，释放本次占用'
    }
    rows.value=(await request('/v1/returns',lab.auth.reviewer)).items
  }catch(e){err.value=(e as Error).message+'。请核实相应箱的订单版本和剩余可退数量。'}
  finally{busy.value=false}
}
onMounted(()=>update())
</script>
<template>
<section><h2>订单 O-2601 · SHOP-A</h2><p>先在订单联调中导入首单。每次申请占用选中箱的一件商品，撤销后归还。此处使用模拟平台事件，未向真实平台发送请求。</p>
<div class="actions"><button :class="{solid:!refund}" @click="refund=false">退货退款</button><button :class="{solid:refund}" @click="refund=true">仅退款</button></div>
<div class="actions"><label><input type="radio" value="01" v-model="ab">首箱 P-01</label><label><input type="radio" value="02" v-model="ab">第二箱 P-02</label></div>
<form @submit.prevent="update('submit')"><input v-if="!refund" v-model="tracking" required aria-label="退件号"><button class="solid" :disabled="busy">提交申请</button></form>
<p v-if="err" class="warning">{{err}}</p><p v-else-if="msg" class="notice">{{msg}}</p></section>
<section><div class="line"><h2>复核队列</h2><button @click="update()" :disabled="busy">刷新队列</button></div><p v-if="!rows.length">当前没有售后申请。</p>
<div v-for="r in rows" :key="r.return_id" class="row">
<div class="line"><strong>{{r.return_id.slice(0,10)}}　·　版本 {{r.version}}</strong><small>{{r.status}}</small></div>
<p>{{r.next_action}}</p><button v-if="['IN_REVIEW','WAIT_RETURN'].includes(r.status)" :disabled="busy" @click="update('cancel',r)">撤销申请</button></div></section>
</template>
