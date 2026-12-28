<script setup lang="ts">
import {computed,onMounted,ref} from 'vue'
import {request} from './session'
import {principal} from './identity'
import RecognitionReport, {type Quality} from './RecognitionReport.vue'
type Report={
 quality:Quality
 release:string,domain:string,at:string,started:string,requests:number,denied:number,errors:number,restricted:boolean
 backup:{ok:boolean,last:string|null,copies:number,free:number,interval:number}
 ai:{enabled:boolean,model:string,effort:string,used:number,limit:number,day:string,
    calls:number,quality_calls:number,tokens:number,in_tokens:number,out_tokens:number,estimated:number|null,
    held:number|null,unknown:number,pending:number,failures:number,currency:string|null,
    month_limit:number|null,blocked:boolean,warning:boolean}
}
const data=ref<Report>(),busy=ref(false),error=ref(''),notice=ref(''),confirm=ref(false)
const ai=computed(()=>data.value?.ai)
const amount=(n:number|null)=>n===null?'未配置单价':(n/1000000).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:6})+' '+ai.value?.currency
const stamp=(iso:string|null)=>iso?new Date(iso).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'暂无记录'
const remaining=computed(()=>ai.value?Math.max(0,ai.value.limit-ai.value.used):0)
async function load(backup=false){
 if(busy.value||(backup&&!confirm.value))return
 busy.value=true;error.value='';notice.value=''
 try{
   data.value=await request('/hosting/state',{},backup?{action:'backup'}:undefined)
   if(backup)notice.value='手动备份已完成，请核对保留份数及备份记录。'
 }catch(e){
   const msg=String(e)
   error.value=msg.includes('BACKUP_WAIT')?'五分钟内已申请过手动备份，请先刷新记录。':backup?'未确认备份成功，请刷新后核查服务和磁盘状态。':'读取服务状态失败，请检查网络或重新登录。'
 }finally{busy.value=false;confirm.value=false}
}
onMounted(()=>void load())
</script>
<template>
<section class="hosted" data-testid="hosting" :aria-busy="busy">
 <div class="host-title"><div><h2>服务与费用</h2><p v-if="data">{{data.domain}}　版本 {{data.release}}　{{stamp(data.at)}} 更新</p></div>
 <button data-testid="host-refresh" :disabled="busy" @click="load()">刷新</button></div>
 <p v-if="busy" role="status">正在核对服务器记录…</p>
 <p v-if="error" role="alert" class="attention">{{error}}</p>
 <p v-if="notice" role="status" data-testid="host-ok">{{notice}}</p>
 <template v-if="data&&ai">
  <div class="banner" :class="{attention:ai.warning||!data.backup.ok}">
   <strong>{{ai.blocked?'已暂停新的云端请求':ai.warning?'月度预算达到预警值':!data.backup.ok?'自动备份需要检查':'服务在线'}}</strong>
   <span>模拟设备与订单　·　{{data.restricted?'限定访问网段':'按账号和岗位授权'}}　·　北京时间</span>
  </div>
  <section>
   <h3>云端识别 <small data-testid="host-model">{{ai.model}} · 极高推理 · {{ai.enabled?'已启用':'未启用'}}</small></h3>
   <div class="stats">
    <div><span>今日已受理</span><b data-testid="host-daily">{{ai.used}} / {{ai.limit}}</b><progress :value="ai.used" :max="ai.limit"/><small>剩余 {{remaining}} 次</small></div>
    <div><span>本月发送登记</span><b>{{ai.calls}} 次</b><small>本月自 {{ai.day.slice(0,7)}}-01 起</small></div>
    <div><span>已返回用量</span><b>{{ai.tokens.toLocaleString()}}</b><small>输入 {{ai.in_tokens}} · 输出 {{ai.out_tokens}} tokens</small></div>
    <div><span>可核算费用</span><b data-testid="host-fee">{{amount(ai.estimated)}}</b><small v-if="ai.month_limit">月预算 {{amount(ai.month_limit)}}<br>待结算预留 {{amount(ai.held)}}</small><small v-else>仅统计调用次数与已知用量</small></div>
   </div>
   <p data-testid="host-unknown">处理中 {{ai.pending}} 次　失败或中断 {{ai.failures}} 次　尚未计价 {{ai.unknown}} 次</p>
   <p data-testid="host-split">其中合成图验收 {{ai.quality_calls}} 次，岗位识别 {{ai.calls-ai.quality_calls}} 次。两类请求共用每日额度。</p>
   <p>按服务器记录和配置单价估算。缺少用量、单价或结算回执的调用不计入可核算费用。实际扣费以供应商账单为准。</p>
  </section>
  <RecognitionReport :report="data.quality"/>
  <section>
   <h3>运行与备份 <small data-testid="host-health">{{data.backup.ok?'自动备份正常':'需要核查备份'}} · 每 {{data.backup.interval}} 分钟</small></h3>
   <div class="stats">
    <div><span>最近自动备份</span><b>{{stamp(data.backup.last)}}</b><small>保留 {{data.backup.copies}} 份</small></div>
    <div><span>备份盘可用空间</span><b>{{(data.backup.free/1073741824).toFixed(1)}} GiB</b></div>
    <div><span>本次启动后请求</span><b>{{data.requests}}</b><small>拒绝 {{data.denied}} 次 · 服务错误 {{data.errors}} 次</small></div>
    <div><span>启动时间</span><b>{{stamp(data.started)}}</b></div>
   </div>
   <div class="manual" v-if="principal?.roles.includes('OPS')">
    <label><input type="checkbox" v-model="confirm" data-testid="host-confirm" :disabled="busy">已确认工位空闲，可以创建备份</label>
    <button data-testid="host-copy" @click="load(true)" :disabled="!confirm||busy">立即备份</button>
   </div>
  </section>
 </template>
</section>
</template>
<style scoped>
.hosted{min-width:0;overflow-wrap:anywhere;color:#173643;line-height:1.55}
.host-title,.banner,.manual,h3{display:flex;align-items:center;justify-content:space-between;flex-wrap:wrap;gap:10px}
h2,h3,p{margin:0}h2{font-size:20px}h3{font-size:17px;margin-bottom:16px}
p,small,.banner span,.stats span{color:#48636e;font-size:14px;font-weight:400}
p{margin:6px 0}.banner,.attention{margin:16px 0;background:#e2f4ec;padding:13px;border-left:4px solid #087462}
.attention{background:#fff1dc;border-color:#be7416;color:#864010}
.host-title{background:#fff;color:#173643;gap:12px}
.host-title p{margin-bottom:0}
.hosted>section{padding:18px 0;border:0;border-radius:0}
.hosted>section+section{border-top:1px solid #cddcde}
@media(max-width:520px){.host-title>div{flex:1;min-width:164px}.host-title p{font-size:13px}.banner{gap:4px}}
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr));gap:14px;margin:14px 0}
.stats div{border-top:2px solid #8bbcb6;display:flex;flex-direction:column;gap:5px;min-width:0;padding-top:9px}
b{font-size:20px;font-variant-numeric:tabular-nums}progress{width:100%;height:8px;accent-color:#00695d}
.manual{padding-top:12px}label{font-size:15px}input{accent-color:#00695d;width:17px;height:17px;vertical-align:middle}
button{background:#00695d;color:white;border:none;padding:10px 18px;border-radius:5px;cursor:pointer;font:inherit}
button:disabled{opacity:.55;cursor:default}button:focus-visible{outline:3px solid #104862;outline-offset:3px}
</style>
