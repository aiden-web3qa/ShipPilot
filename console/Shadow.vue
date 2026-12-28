<script setup lang="ts">
import {computed,onUnmounted,ref} from 'vue'
import {request,type Lab} from './session'
defineProps<{lab:Lab}>()
type Label={label:string|null,reason:string,reference:string,revision:number,platform:string,effective_at:string}
type Contribution={name:string,direction:string,delta:number,values:Record<string,number>}
type Prediction={fallback:string|null,score:number,base:number,other:number,raw:number,probability:number,top:Contribution[],iforest_score:number,model:string,recommendation:string}
type Pair={case:string,stage:string,production:{score:number,decision:string,eval_id:string},cutoff_at:string,input_sha256:string,eval_id:string,prediction:Prediction,label:Label|null}
type State={mode:string,revision:number,pairs:Pair[]}
type Metrics={n:number,tp:number,fp:number,fn:number,tn:number,precision:number|null,recall:number|null,fpr:number|null,review_per_100:number|null,logistics_n:number,logistics_fp:number}
type Report={example:Metrics,model:{threshold:number,id:string,weights:string,split:Record<string,{n:number}>},coverage:{total:number,matched:number,reviewed:number,unmatched:number,strata:{name:string,total:number,reviewed:number}[]},candidate:Metrics,production:Metrics,weighted:Metrics,baseline_weighted:Metrics,reasons:string[],delta_ci95:{groups:number,fpr:number[]|null,recall:number[]|null},drill:{stages:number[]},groups:Record<string,{candidate:Metrics,production:Metrics}>}
const base='/v3/shadow',auth=ref<Record<string,string>>(),busy=ref(false),message=ref(''),problem=ref(''),report=ref<Report>(),data=ref<State>()
const chosen=ref(''),tag=ref(''),reason=ref('INCONCLUSIVE'),reference=ref(''),platform=ref('PENDING')
let epoch=0
const current=computed(()=>data.value?.pairs.find(p=>p.eval_id===chosen.value))
const tags:Record<string,string>={NORMAL:'正常',LOGISTICS_DAMAGE:'已核实物流损伤',SWAP_FRAUD:'已核实调包',REFUND_ONLY_ABUSE:'已核实仅退款滥用'}
const unresolved:Record<string,string>={INCONCLUSIVE:'证据不足',IMMATURE:'观察期未满',APPEAL_OPEN:'申诉未结束',CONFLICT:'复核意见冲突',REVOKED:'撤销原标签'}
const blocks:Record<string,string>={BLIND_COVERAGE:'低分或分层抽查覆盖不足',UNMATCHED:'存在未配对评估',SMALL_STRATUM:'分层样本量不足',NO_DENOMINATOR:'分母为零',IMMATURE:'结论未成熟',SMALL_GROUP:'关键分组不足',NOT_APPROVED:'合成数据，尚无正式审批',FPR_BOUND:'误报率差值上界超过 0.5 个百分点',RECALL_BOUND:'召回率差值下界低于 −2 个百分点',CAPACITY:'每百单复核量超过观察计划容量',NO_GAIN:'核心指标无改善'}
const fallbacks:Record<string,string>={DISABLED:'已停用候选',CATEGORY:'品类未覆盖',INVALID_SNAPSHOT:'快照摘要不符',SCENE:'阶段未覆盖',EXPLANATION:'解释不完整',FEATURE_VERSION:'特征版本不一致',MODEL_UNAVAILABLE:'模型无法加载',DRIFT:'特征漂移'}
const stages:Record<string,string>={APPLICATION:'受理',ARRIVAL:'收货',AFTER_INSPECTION:'拆箱后'}
const labels:Record<string,string>={refund:'仅退款',fraction:'申请占比',units:'件数',lines:'行数',berry:'莓果类',post:'拆箱后',known_delta:'重量告警',missing_delta:'重量对比缺失',facts:'独立确认项'}
const pc=(v:number|null)=>v==null?'无分母':(v*100).toFixed(1)+'%'
const interval=(v:number[]|null)=>v?v.map(i=>(i*100).toFixed(2)).join(' 至 ')+' 个百分点':'无法估计'
const fixed=(v:number)=>v.toFixed(3)
function clear(){
 epoch++;auth.value=undefined;data.value=undefined;report.value=undefined;message.value='';problem.value='';select('')
}
onUnmounted(clear)
function select(id:string){
 chosen.value=id
 const old=current.value?.label
 tag.value=old?.label||'';reason.value=old&&!old.label?old.reason:'INCONCLUSIVE'
 reference.value=old?.reference||'';platform.value=old?.platform||'PENDING'
}
async function run(task:string){
 if(busy.value)return
 const mark=++epoch
 busy.value=true;message.value='';problem.value=''
 try{
   const headers=auth.value||await request('/lab/evaluation-access',undefined,{role:'EVALUATOR'})
   const api=(path:string,body?:unknown)=>request(base+path,headers,body)
   let notice=''
   if(task==='report'){
      const next=await api('/report')
      if(mark===epoch)report.value=next
   }else{
     if(task==='toggle')await api('/control',{revision:data.value!.revision,action:data.value?.mode==='RULE'?'SHADOW':'STOP'})
     if(task==='capture')notice='本轮新增 '+(await api('/capture',{})).added+' 对评估，已配对记录不会重复写入。'
     if(task==='save'){
        const pair=current.value!
        await api('/labels',{eval_id:pair.eval_id,previous:pair.label?.revision||0,label:tag.value||null,reason:tag.value?'CONFIRMED':reason.value,reference:tag.value?reference.value.trim():'',platform:platform.value})
        notice='复核标签已另存为新版本，一期决定保持不变。'
     }
     const next:State=await api('')
     if(mark!==epoch)return
     auth.value=headers;data.value=next;message.value=notice
     select(next.pairs.some(p=>p.eval_id===chosen.value)?chosen.value:next.pairs[0]?.eval_id||'')
   }
 }catch(e){
   if(mark!==epoch)return
   const detail=(e as Error).message
   if(/HTTP 40[134]/.test(detail))clear()
   problem.value=(detail.includes('409')?'记录已更新，请刷新后重新核对。':'评估服务暂不可用，一期仍按规则处理。')+detail
 }finally{busy.value=false}
}
</script>
<template>
<section class="evaluation">
<div class="line"><h2>后台影子评估</h2><small>模拟岗位 · 仅评估人员</small></div>
<p>影子分只在这里可见。退件队列、消息、审核和导出继续使用一期规则。请在盲审完成后查看模型对照。</p>
<div v-if="!auth" class="actions"><button data-testid="shadow-enter" class="solid" :disabled="busy" @click="run('enter')">进入模拟评估岗</button></div>
<div v-if="problem" class="warning" role="alert">{{problem}}</div>
<template v-if="auth&&data">
<div class="tools">
 <strong data-testid="shadow-mode">{{data.mode==='SHADOW'?'影子运行中':'仅运行规则'}} · v{{data.revision}}</strong>
 <button data-testid="shadow-capture" :disabled="busy" @click="run('capture')">同步已有案件</button>
 <button :disabled="busy" @click="run('load')">刷新评估</button>
 <button data-testid="shadow-toggle" :disabled="busy" @click="run('toggle')">{{data.mode==='SHADOW'?'停用影子':'恢复影子'}}</button>
 <button data-testid="shadow-exit" :disabled="busy" @click="clear">退出评估岗</button>
</div>
<p>后台按批读取正式评估快照。停用后新快照只记录回退原因，旧结果仍可查。切换岗位或刷新页面后须重新进入。</p>
<p v-if="message" class="notice" role="status">{{message}}</p>
<div v-if="current" class="panel" data-testid="shadow-pair">
<label>最近 30 对
<select aria-label="评估案件" :disabled="busy" :value="chosen" @change="select(($event.target as HTMLSelectElement).value)">
<option v-for="p in data.pairs" :key="p.eval_id" :value="p.eval_id">{{p.case}} · {{stages[p.stage]}} · {{p.cutoff_at}}</option>
</select></label>
<div class="grid">
<article><small>正式规则</small><h3>{{current.production.score}} 分</h3><p>{{current.production.decision}}</p></article>
<article><small>候选模型</small><h3>{{current.prediction.fallback?'未评分':current.prediction.score+' 分'}}</h3><p>{{current.prediction.fallback?fallbacks[current.prediction.fallback]:current.prediction.recommendation}}</p></article>
</div>
<details v-if="!current.prediction.fallback">
<summary>查看前三项贡献与特征</summary>
<p>贡献使用模型原始对数几率。校准后的概率 {{pc(current.prediction.probability)}} 单独展示。离群分 {{fixed(current.prediction.iforest_score)}} 越小越异常，仅供抽样。</p>
<div v-for="t in current.prediction.top" :key="t.name" class="row">
 <strong>{{t.name}} · {{t.direction}} {{fixed(Math.abs(t.delta))}}</strong>
 <p><span v-for="(v,k) in t.values" :key="k">{{labels[k]}} {{Number(v.toFixed(3))}}　</span></p>
</div>
<p>基准 {{fixed(current.prediction.base)}}　其余贡献 {{fixed(current.prediction.other)}}　原始输出 {{fixed(current.prediction.raw)}}。贡献解释计算过程，不能证明责任。</p>
</details>
<details><summary>核对同一输入与评估版本</summary>
<p>正式 {{current.production.eval_id}}</p><p>影子 {{current.eval_id}}</p><p>共同输入 {{current.input_sha256}}</p><p>截止时刻 {{current.cutoff_at}}</p>
</details>
<details><summary>登记独立复核结果 · {{current.label?'v'+current.label.revision:'未登记'}}</summary>
<p>仅在独立复核已经完成后录入依据。申诉未结束、证据冲突或观察期未满时，请保留未知。平台退款结果单独记录。</p>
<form @submit.prevent="run('save')">
<label>人工标签<select data-testid="shadow-label" v-model="tag"><option value="">未知</option><option v-for="(v,k) in tags" :key="k" :value="k">{{v}}</option></select></label>
<label v-if="!tag">待定原因<select v-model="reason"><option v-for="(v,k) in unresolved" :key="k" :value="k">{{v}}</option></select></label>
<label v-else>独立依据<input v-model="reference" placeholder="QC-01" maxlength="64" pattern="QC-.*" required></label>
<label>平台处理<select v-model="platform"><option value="PENDING">未定</option><option value="REFUND_GRANTED">同意退款</option><option value="DENIED">未同意</option></select></label>
<button data-testid="shadow-save" :disabled="busy" class="solid">保存标签版本</button>
</form>
</details>
</div>
<p v-else>暂无配对。请从售后受理或辅助复核创建一笔退件，再同步案件。也可直接运行下方的离线实验。</p>
</template>
</section>
<section v-if="auth" class="evaluation">
<div class="line"><h2>离线对照与放行检查</h2><button data-testid="shadow-report" class="solid" :disabled="busy" @click="run('report')">{{report?'重读固定报告':'运行离线对照'}}</button></div>
<p>使用独立生成的 3000 笔模拟样例。训练 1800 笔，验证 600 笔，留出最后 600 笔做测试。首次拟合需要稍候，后续读取同一份报告。页面登记的案件不进入本次训练。</p>
<p v-if="busy" role="status">处理中，请保留页面…</p>
<template v-if="report">
<div data-testid="shadow-hold" class="warning"><strong>暂不放行</strong> · {{report.reasons.map(k=>blocks[k]||k).join('、')}}</div>
<p>固定测试集配对 {{report.coverage.matched}} 笔，随机抽查 {{report.coverage.reviewed}} 笔，未配对 {{report.coverage.unmatched}} 笔。候选提示阈值为 {{report.model.threshold}} 分。</p>
<div class="grid">
<article v-for="(r,k) in {'模拟基线':report.production,'候选模型':report.candidate}" :key="k">
<small>{{k}} · 已抽查</small>
<h3>查准率 {{pc(r.precision)}}　召回率 {{pc(r.recall)}}</h3>
<p>误报率 {{pc(r.fpr)}} · 物流损伤误报 {{r.logistics_fp}} / {{r.logistics_n}}</p>
<p>命中 {{r.tp}} · 漏报 {{r.fn}} · 误报 {{r.fp}} · 正确排除 {{r.tn}}</p>
</article>
</div>
<h3>按抽中概率倒数加权</h3>
<p>候选召回率 {{pc(report.weighted.recall)}}，误报率 {{pc(report.weighted.fpr)}}。每百单复核量从 {{report.baseline_weighted.review_per_100?.toFixed(1)??'未知'}} 变为 {{report.weighted.review_per_100?.toFixed(1)??'未知'}}。</p>
<p>按 {{report.delta_ci95.groups}} 个关联组配对重抽样。95% 区间内，误报率差值为 {{interval(report.delta_ci95.fpr)}}，召回率差值为 {{interval(report.delta_ci95.recall)}}。</p>
<details><summary>按场景查看盲审覆盖率与分组误报</summary>
<p v-for="r in report.coverage.strata" :key="r.name">{{r.name}}　{{r.reviewed}} / {{r.total}}</p>
<p v-for="(g,k) in report.groups" :key="k">{{k}}　误报率 {{pc(g.production.fpr)}} → {{pc(g.candidate.fpr)}}</p>
<p>模型标识 {{report.model.id}}</p><p>权重摘要 {{report.model.weights}}</p>
</details>
<details><summary>手册计算示例与停用演练</summary>
<p>手册 200 笔虚构样本按 16、4、9、171 复算，查准率 {{pc(report.example.precision)}}，召回率 {{pc(report.example.recall)}}，误报率 {{pc(report.example.fpr)}}。该示例没有旧规则对照。</p>
<p>独立模拟灰度比例 {{report.drill.stages.join('% → ')}}%。误报超限后回到规则。该演练不会放行真实流量。</p>
</details>
</template>
</section>
</template>
<style scoped>
.evaluation{overflow-wrap:anywhere;min-width:0}
.line,.tools{flex-wrap:wrap}.actions,.tools,.panel,details,form,.grid{margin-top:16px}
.tools{display:flex;gap:10px;align-items:center}.tools strong{margin-right:auto;color:var(--teal)}
.grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(min(100%,280px),1fr))}
article{padding:16px;background:#f4f7f8;border-radius:8px;min-width:0}
article h3{margin-top:8px}label{min-width:0;max-width:100%;display:flex;flex-wrap:wrap;gap:6px}
form{align-items:flex-end}form label{flex-direction:column;align-items:flex-start}
select,input{font:inherit;color:inherit;min-width:0;max-width:100%;border:1px solid #c6d2d9;background:white;padding:8px;border-radius:7px}
select:focus-visible{outline:3px solid #dd963b;outline-offset:2px}
summary{color:var(--teal)}
@media print{.evaluation{display:none!important}}
</style>
