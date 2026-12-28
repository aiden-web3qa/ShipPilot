<script setup lang="ts">
import {computed} from 'vue'
type Rate = {correct:number,total:number,minimum:number,passed:boolean}
export type Quality = {
 status:string,run?:string,started?:string,calls?:number,frames?:number,cases?:number,
 stats?:Record<string,Rate>,p50_ms?:number|null,p95_ms?:number|null,tokens?:number,effort_echoed?:number,
 dataset?:string,prompt?:string,abstained?:number,failures?:{batch:number,issue:string}[],
 mistakes?:{id:string,fields:string[],missing:boolean}[]
}
const props=defineProps<{report?:Quality}>()
const q=computed(()=>props.report??{status:'NONE'} as Quality)
const labels:Record<string,string>={product:'品类', count:'可见件数', surface:'表面特征',location:'异常位置',
 sensitivity:'异常检出',specificity:'正常品确认',code:'单码逐位一致',safety:'编号与空场约束',package:'包装状态',
 clear:'清晰画面',reject:'不可判读拦截'}
const states:Record<string,string>={NONE:'还未进行云端验收',OUTDATED:'版本已变化，需重新验收',
 INVALID:'记录校验失败，请核对用量账本',INCOMPLETE:'验收未完成',PASS:'合成图达标',REVIEW:'合成图未达标，需复核'}
const seconds=(value?:number|null)=>value==null?'暂无':(value/1000).toFixed(1)+' 秒'
const stamp=computed(()=>q.value.started&&new Date(q.value.started).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}))
</script>
<template>
 <section data-testid="qa-report" class="recognition">
  <div class="qa-heading">
   <h3>识别质量验收</h3>
   <b data-testid="qa-status" :class="{ok:q.status==='PASS'}">{{states[q.status]||states.INVALID}}</b>
  </div>
  <p>6.3 Astra · 极高推理 · 固定合成图。未接真实硬件，结果只供人工复核，无法据此判断真实仓库的识别率或售后责任。</p>
  <template v-if="q.stats">
   <p data-testid="qa-meta">{{stamp}} · {{q.run}} · 返回 {{q.frames}} / {{q.cases}} 图 · 请求 {{q.calls}} 次 · 已知用量 {{q.tokens}} tokens</p>
   <div class="qa-metrics">
    <article v-for="(value,key) in q.stats" :key="key" :data-testid="'qa-'+key" :class="{miss:!value.passed}">
     <span>{{labels[key]}}</span>
     <strong>{{value.correct}} / {{value.total}}</strong>
     <small>{{value.passed?'达标':'未达标'}} · 目标 ≥ {{value.minimum}}%</small>
    </article>
   </div>
   <p>每批 4 图，耗时中位数 {{seconds(q.p50_ms)}}，第 95 百分位 {{seconds(q.p95_ms)}}。推理等级回显 {{q.effort_echoed}} 次。</p>
   <p>清晰样本中有 {{q.abstained}} 张把握不足或被判不清。未返回的样本按未通过计。正常品须明确判为正常才计入通过。</p>
   <p v-for="item in q.failures" :key="item.batch" role="alert">第 {{item.batch}} 批未通过，错误码 {{item.issue}}。请先核对调用记录，系统不会自动重发。</p>
   <details v-if="q.mistakes?.length" data-testid="qa-errors">
    <summary>查看 {{q.mistakes.length}} 张待复核样本</summary>
    <p v-for="row in q.mistakes" :key="row.id">{{row.id}}　{{row.missing?'未收到有效结果':row.fields.map(k=>labels[k]).join('、')}}</p>
   </details>
   <details data-testid="qa-version"><summary>核对验收版本</summary><p>样本摘要　{{q.dataset}}</p><p>提示词摘要　{{q.prompt}}</p></details>
  </template>
  <p v-else>请由运维在服务器上执行固定样本验收。刷新本页只会读取报告。</p>
 </section>
</template>
<style scoped>
.recognition{overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.qa-heading{display:flex;flex-wrap:wrap;align-items:center;gap:8px;justify-content:space-between}
h3{margin:0;font-size:17px}b{font-size:14px;padding:4px 10px;background:#fff1dc;color:#83400b}
.ok{background:#e2f4ec;color:#075f51}
p,small{font-size:14px;color:#48636e;line-height:1.6;margin:7px 0}
.qa-metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,155px),1fr));gap:10px;margin:16px 0}
article{padding:10px 12px;border:1px solid #cededd;border-radius:5px;display:grid}
article.miss{border-left:3px solid #b36911;background:#fff8ed}
strong{font-size:19px}small{margin:0}
summary{width:fit-content;cursor:pointer;color:#00695d;padding:7px 0}
summary:focus-visible{outline:3px solid #104862}
[role=alert]{color:#8a3d12}
</style>
