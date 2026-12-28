<script setup lang="ts">
import {computed,onMounted,onBeforeUnmount,ref,reactive} from 'vue'
import {request} from './session'
import {names} from './advice'
import SampleIntake from './SampleIntake.vue'
const tab=ref('DEMO'),busy=ref(false),error=ref(''),info=ref<any>(),adding=ref(false),confirm=ref('')
const filter=reactive({state:'',stage:'',split:''})
const item=computed(()=>info.value?.item)
const phases:Record<string,string>={SHIP:'发货',RETURN:'退货',SERVICE:'售后'}
const states:Record<string,string>={OPEN:'待初标',SECOND:'待复标',CONFLICT:'有分歧',READY:'已定标',WITHDRAWN:'已撤回'}
const sets:Record<string,string>={DEV:'开发集',TEST:'留出集'}
const fields:Record<string,string>={quality:'画面',product:'品类',count:'数量',mark:'表面特征',zone:'所在区域',package:'包装'}
const verbs:Record<string,string>={seed:'载入模拟图',add:'录入',label:'独立标注',resolve:'裁定分歧',evaluate:'申请识别',finish:'识别结束',withdraw:'撤回',purge:'同步撤回'}
const issues:Record<string,string>={SAMPLE_DENIED:'当前岗位没有此权限',SAMPLE_DUPLICATE:'这张图已入库，请核对来源',SAMPLE_FIELDS:'请核对字段与标注逻辑',SAMPLE_COHORT:'批次已用于另一类样本',
  SAMPLE_REVIEWER:'请由另一位同事独立复标',SAMPLE_STALE:'样本已变化，请刷新后重试',SAMPLE_WITHDRAWN:'样本已撤回',SAMPLE_CONSENT:'未满足授权条件',AI_BUDGET:'今日调用次数已用完',
  SAMPLE_SYNTHETIC:'内置模拟图不能录为真实样本',SAMPLE_UNCERTAIN:'请选择可核对的画面质量',
  AI_COST:'费用尚未核清，请联系主管',AI_DISABLED:'本机未开通云端识别',AI_HOLD:'云端识别已暂停',AI_OVERLOAD:'有任务正在运行，请稍后再试',AI_DUPLICATE:'已提交过，请先刷新结果'}
const blank=()=>({quality:'CLEAR',product:'UNKNOWN',count:null,mark:'UNKNOWN',zone:'UNKNOWN',package:'UNKNOWN'})
const truth=ref<Record<string,any>>(blank())
function disabled(k:string){
  return (k!=='quality'&&truth.value.quality!=='CLEAR')||(['count','mark'].includes(k)&&truth.value.product==='UNKNOWN')||
    (k==='zone'&&['UNKNOWN','NORMAL'].includes(truth.value.mark))
}
function normalize(){
  for(const k of Object.keys(fields))if(disabled(k))truth.value[k]=k==='count'?null:'UNKNOWN'
  if(truth.value.count==='')truth.value.count=null
}
function human(value:any){return names[value]||value||'无法判断'}
function describe(values:any){return Object.keys(fields).map(k=>fields[k]+' '+human(values[k])).join(' · ')}
let timer:number|undefined,active=true
onBeforeUnmount(()=>{active=false;clearTimeout(timer)})
function failure(e:unknown){
  const message=e instanceof Error?e.message:''
  error.value=issues[message.split(' ')[0]]||'未能确认操作结果，请刷新后核对。'+message
}
async function read(page=1,sid=''){
  clearTimeout(timer)
  const query=new URLSearchParams({...filter,page:String(page),kind:tab.value})
  if(sid)query.set('sid',sid)
  const result=await request('/samples/state?'+query,{})
  if(!active)return
  info.value=result
  if(result.item?.result?.status==='RUNNING')timer=window.setTimeout(()=>{if(active&&!adding.value)refresh(page,sid)},2500)
}
async function refresh(page=1,sid='',kind=tab.value){
  if(busy.value)return
  busy.value=true;error.value='';confirm.value='';truth.value=blank()
  try{
    if(tab.value!==kind){info.value=undefined;tab.value=kind;Object.assign(filter,{stage:'',state:'',split:''})}
    await read(page,sid)
  }catch(e){info.value=undefined;failure(e)}
  finally{busy.value=false}
}
async function act(action:string,values:Record<string,unknown>={}){
  if(busy.value)return
  busy.value=true;error.value='';confirm.value=''
  const fresh=['seed','add'].includes(action)
  try{
    const args=fresh?{}:{sid:item.value.sid,revision:item.value.revision}
    const res=await request('/samples/actions',{},{command_id:crypto.randomUUID(),action,...args,...values})
    if(!active)return
    if(fresh)Object.assign(filter,{stage:'',state:'',split:''})
    adding.value=false;truth.value=blank()
    info.value.item=null
    await read(1,res.sid)
  }catch(e){failure(e)}
  finally{busy.value=false}
}
function intake(){adding.value=true;confirm.value='';error.value='';clearTimeout(timer)}
onMounted(()=>refresh())
</script>
<template>
<section class="samples" data-samples :aria-busy="busy">
  <div class="sample-title">
    <div><h2>业务样本库</h2><p>双人标注 · 按批次分组 · 识别结果仅供复核</p></div>
    <div class="bar">
      <button v-for="k in ['DEMO','REAL']" :key="k" :disabled="busy||adding" :aria-pressed="tab===k" @click="refresh(1,'',k)">{{k==='REAL'?'真实样本':'模拟样本'}}</button>
      <button :disabled="busy||adding" @click="refresh(info?.page,item?.sid)">刷新</button>
    </div>
  </div>
  <p v-if="error" role="alert">{{error}}</p>
  <template v-if="info">
    <div class="note">{{tab==='DEMO'?'模拟验收只检验流程与已知难例，不能代表真实仓库的识别准确率。':'仅录入已授权、已脱敏的实物照片。留出集仅供独立评估，禁止用于优化提示词。'}}</div>
    <div class="metrics">
      <div v-for="s in info.stats" :key="s.split">
        <strong>{{sets[s.split]}} · {{s.evaluated?s.passed+' / '+s.evaluated+' 通过':'暂无评估'}}</strong>
        <p>漏报 {{s.miss}}　误报 {{s.false_alarm}}　放弃判断 {{s.abstained}}</p>
      </div>
    </div>
    <small>按当前类型和环节统计，仅含当前识别版本的已完成结果。未授权、失败和已撤回的图片不计入。</small>
    <SampleIntake v-if="adding" :kind="tab" :busy="busy" @save="act('add',$event)" @cancel="adding=false;refresh(info.page,item?.sid)"/>
    <template v-else>
      <div class="bar filters">
        <select v-model="filter.stage" aria-label="作业环节" :disabled="busy" @change="refresh()"><option value="">全部环节</option><option v-for="(v,k) in phases" :value="k" :key="k">{{v}}</option></select>
        <select v-model="filter.split" aria-label="分组" :disabled="busy" @change="refresh()"><option value="">全部分组</option><option v-for="(v,k) in sets" :value="k" :key="k">{{v}}</option></select>
        <select v-model="filter.state" aria-label="标注进度" :disabled="busy" @change="refresh()"><option value="">全部进度</option><option v-for="(v,k) in states" :value="k" :key="k">{{v}} ({{info.counts[k]||0}})</option></select>
        <button v-if="info.manager&&tab==='DEMO'&&!info.seeded" :disabled="busy" @click="act('seed')">载入 12 张模拟图</button>
        <button v-if="info.manager" class="accent" :disabled="busy" @click="intake">录入样本</button>
      </div>
      <div class="layout">
        <div class="queue">
          <div class="bar"><b>共 {{info.total}} 张</b><button :disabled="busy||info.page===1" @click="refresh(info.page-1)">上一页</button><button :disabled="busy||info.page*info.limit>=info.total" @click="refresh(info.page+1)">下一页</button></div>
          <p v-if="!info.rows.length">当前范围内还没有样本。</p>
          <div class="rows">
            <button v-for="r in info.rows" :key="r.sid" :disabled="busy" :aria-pressed="item?.sid===r.sid" @click="refresh(info.page,r.sid)">
              <b>{{phases[r.stage]}} · {{states[r.state]}}</b>　{{sets[r.partition_name]}}<br>
              {{r.cohort}} · {{r.permit}}<br>
              <small>{{r.assessment==='DONE'?(r.passed?'通过':'需复核'):r.assessment==='OUTDATED'?'版本已变化':names[r.assessment]||(r.cloud?'允许送检':'仅内部标注')}}</small>
            </button>
          </div>
        </div>
        <article v-if="item" data-sample-detail>
          <h3>{{states[item.state]}} · {{phases[item.stage]}} · {{sets[item.partition_name]}}</h3>
          <p>{{item.cohort}}　{{item.permit}}　修订 {{item.revision}}</p>
          <img v-if="item.image" :src="'data:image/jpeg;base64,'+item.image" alt="入库脱敏图">
          <p v-if="item.state==='WITHDRAWN'">图片、标注和识别结果已从当前库撤回。</p>
          <template v-if="['OPEN','SECOND'].includes(item.state)">
            <p v-if="item.mine">已提交，等待另一人独立标注。</p>
            <form v-else @submit.prevent="normalize();act('label',{truth})">
              <p>按图独立标注。画面不清时只选画面质量，无法判断的数量留空。</p>
              <div class="grid"><label v-for="(v,k) in fields" :key="k">{{v}}
                <input v-if="k==='count'" v-model.number="truth.count" type="number" min="1" max="999" :disabled="disabled(k)" placeholder="不确定留空">
                <select v-else v-model="truth[k]" :disabled="disabled(k)" @change="normalize"><option v-for="s in info.options[k]" :key="s" :value="s" :disabled="k==='quality'&&s==='UNKNOWN'">{{human(s)}}</option></select>
              </label></div>
              <button class="accent" :disabled="busy||(!disabled('zone')&&truth.zone==='UNKNOWN')">提交独立标注</button>
            </form>
          </template>
          <template v-if="item.state==='CONFLICT'">
            <p>两次标注不一致，请主管对照图片裁定。都不准确时请撤回。</p>
            <div v-for="(v,i) in item.votes" :key="v.by"><p>{{v.by}} · {{describe(v.value)}}</p>
              <button v-if="info.manager" :disabled="busy" @click="act('resolve',{choice:i})">采用第 {{Number(i)+1}} 份</button>
            </div>
          </template>
          <template v-if="item.truth">
            <b>参考标注</b><p>{{describe(item.truth)}}</p>
            <div v-if="item.result" class="note">
              <b>{{item.result.status==='OUTDATED'?'识别版本已更新':human(item.result.status)}} {{item.result.issue||''}}</b>
              <template v-if="item.result.observed">
                · {{item.result.passed?'通过':'需复核'}} · {{human(item.result.confidence)}}置信度
                <p>{{describe(item.result.observed)}}</p>
                <span v-for="(ok,k) in item.result.scores" :key="k" :class="{wrong:!ok}">{{fields[k]||'码值'}}{{ok?' ✓':' ×'}}　</span>
                <p>{{item.result.model}} · {{item.result.prompt}} · {{item.result.tokens??'未知'}} tokens</p>
              </template>
            </div>
            <p v-if="!item.cloud">无云端授权，仅供内部标注。</p>
            <p v-else-if="!info.online">云端识别尚未启用。</p>
            <button v-else-if="info.manager&&!['DONE','RUNNING'].includes(item.result?.status)" :disabled="busy" @click="confirm='evaluate'">送云端评估</button>
          </template>
          <button v-if="info.manager&&item.image" :disabled="busy" @click="confirm='withdraw'">撤回样本</button>
          <div v-if="confirm" class="note">
            <p>{{confirm==='withdraw'?'确认撤回图片和标注？已发送的云端请求无法撤销，历史备份按保留策略处理。':'仅发送上方脱敏图至 6.3 Astra，使用极高推理，计入调用额度并可能产生费用。'}}</p>
            <button :disabled="busy" @click="confirm=''">取消</button>
            <button class="accent" :disabled="busy" @click="act(confirm,confirm==='evaluate'?{confirm:true,fingerprint:item.fingerprint}:{confirm:true})">{{confirm==='evaluate'?'确认发送':'确认撤回'}}</button>
          </div>
          <details><summary>操作记录（{{item.history.length}}）</summary>
            <p v-for="h in item.history" :key="h.seq">{{new Date(h.stamp).toLocaleString()}} · {{h.actor}} · {{verbs[h.action]||h.action}}</p>
          </details>
        </article>
        <p v-else>选择样本查看脱敏图、标注与操作记录。</p>
      </div>
    </template>
  </template>
</section>
</template>
<style scoped>
.samples{min-width:0;color:#203c46;overflow-wrap:anywhere;line-height:1.55;font-size:14px;container-type:inline-size}
.samples :deep(*){box-sizing:border-box;min-width:0}
h2,h3,p{margin:0 0 8px}h2{font-size:21px}h3{font-size:17px}
.samples .sample-title,.samples .bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;justify-content:flex-start;padding:0;background:transparent;border:none;min-height:0}
.samples .sample-title{justify-content:space-between}
.samples .filters .accent{margin-left:auto}
.samples :deep(form){display:block;margin:0;padding:0;background:none}
.samples :deep(form label){display:block;white-space:normal;line-height:1.55}
.samples :deep(input[type=checkbox]),.samples :deep(input[type=radio]){width:auto;height:auto;vertical-align:middle}
.samples .grid label{font-weight:600}
.samples .grid select,.samples .grid input{margin-top:4px;font-weight:400}
.samples .grid{grid-template-columns:repeat(auto-fit,minmax(min(200px,100%),1fr))}
.filters{margin:16px 0}.metrics,.layout,.grid{display:grid;gap:12px;grid-template-columns:repeat(2,minmax(0,1fr));margin:10px 0}
.layout{grid-template-columns:minmax(282px,32%) minmax(0,1fr);align-items:start}
.metrics>div,.queue,article{border:1px solid #d9e5e8;border-radius:12px;padding:14px;background:white}
.metrics p{margin:4px 0 0}.metrics strong{font-size:16px}
.note{padding:12px;background:#ebf6f4;border-radius:8px;margin:10px 0}
small,p{color:#526771}small{font-size:13px}[role=alert],.wrong{color:#aa3b1d;font-weight:600}
.samples :deep(button),.samples :deep(select),.samples :deep(input:not([type=checkbox],[type=radio])){max-width:100%;min-height:37px;border:1px solid #bcced3;border-radius:7px;padding:7px 10px;color:#21404a;background:white;font:inherit;white-space:normal}
.samples :deep(button){cursor:pointer}.samples :deep(button:disabled){opacity:.54;cursor:default}
.samples :deep(button.accent),.samples :deep(button.primary),.samples .sample-title button[aria-pressed=true]{background:#106459;border-color:#106459;color:white}
.rows{display:grid;gap:6px;margin-top:10px;max-height:530px;overflow:auto}
.rows button{text-align:left;width:100%}.rows button[aria-pressed=true]{background:#e6f6f3;border-color:#006960}
article img{width:100%;max-height:360px;object-fit:contain;background:#f1f4f6;border-radius:8px;margin:4px 0 14px}
article button{margin:5px 5px 5px 0}.grid select,.grid input{display:block;width:100%}
summary{margin-top:12px;cursor:pointer}
@container(max-width:720px){.layout{grid-template-columns:1fr}.rows{max-height:215px}}
@container(max-width:500px){.metrics,.grid{grid-template-columns:1fr}.queue,article{padding:10px}}
</style>
