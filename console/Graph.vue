<script setup lang="ts">
import {can} from './identity'
import {computed, ref, watch} from 'vue'
import {request} from './session'

type Vertex = {id:string, label:string, kind:string, public:boolean, target:boolean}
type Link = {source:string, target:string, first:string|null, last:string|null, orders:number, source_group:string}
type Snapshot = {
  generation:number, as_of:string, window_start:string, age_s:number, elapsed_ms:number,
  nodes:Vertex[], edges:Link[], truncated:boolean, reason:string|null,
  metrics:{address_accounts:number|null, device_accounts:number|null, component_size:number,
    ratio:{numerator:number|null, denominator:number|null, value:number|null}},
  g01:{points:number, reason:string}, batch:string, logistics:string,
  history:{action:string, at:string}[]
}
const props=defineProps<{base:string,auth:Record<string,string>,refreshToken:number}>()
const data=ref<Snapshot>(),busy=ref(false),error=ref(''),saved=ref('')
const selected=ref(''),link=ref<Link>(),action=ref(''),reason=ref('')
const labels:Record<string,string>={PUBLIC:'标记公共节点',WRONG:'标记错误归一化',BATCH:'登记同批次集中损耗',
  WITHDRAW:'撤回授权',ROTATE:'轮换密钥',RETIRE:'停用旧密钥',CANCEL:'撤销事件'}
const cuts:Record<string,string>={TIMEOUT:'查询超时',NODE_LIMIT:'节点达到上限',EDGE_LIMIT:'连线达到上限'}
const kinds:Record<string,string>={address:'地址',phone:'电话',device:'设备',ip:'网络'}
const local=(value:string|null)=>value?new Date(value).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'未知'
const nodes=computed(()=>data.value?.nodes||[])
const byId=computed(()=>new Map(nodes.value.map(n=>[n.id,n])))
const fields=computed(()=>nodes.value.filter(n=>n.kind!=='account'))
const accounts=computed(()=>nodes.value.filter(n=>n.kind==='account'))
const focus=computed(()=>byId.value.get(selected.value))
const activeLinks=computed(()=>data.value?.edges.filter(e=>e.target===selected.value||e.source===selected.value)||[])
const height=computed(()=>Math.max(fields.value.length,accounts.value.length)*60)
const y=(group:Vertex[],id:string)=>height.value*(group.findIndex(n=>n.id===id)+.5)/group.length
const ratio=computed(()=>{
  const r=data.value?.metrics.ratio
  if(!r||r.denominator===null||r.numerator===null)return '未知'
  return (r.value===null?'无法计算':(100*r.value).toFixed(1)+'%')+'（'+r.numerator+' / '+r.denominator+'）'
})
function select(id:string,edge?:Link){
  selected.value=id
  link.value=edge
  action.value=''
  reason.value=''
}
let epoch=0
async function load(correct=false){
  const ticket=++epoch
  const previous=data.value?.generation
  const body=correct?{node_id:selected.value,action:action.value,reason:reason.value.trim()}:undefined
  busy.value=true
  error.value=''
  saved.value=''
  data.value=undefined
  select('')
  try{
    const result:Snapshot=await request(props.base+'/graph',props.auth,body)
    if(ticket!==epoch)return
    data.value=result
    select(fields.value[0]?.id||'')
    if(correct)saved.value='更正已保存，快照从 v'+previous+' 更新至 v'+result.generation+'。'
  }catch(e){
    if(ticket!==epoch)return
    const detail=e instanceof Error?e.message:'请求失败'
    error.value=(detail.includes('STALE_NODE')?'其他人已更新关系，请刷新后重新核对。':
      correct?'未能确认更正结果，请先刷新核对记录。':'暂时无法读取关系，请继续人工复核。')+' '+detail
  }finally{
    if(ticket===epoch)busy.value=false
  }
}
watch([()=>props.base,()=>props.auth.Authorization],()=>{void load()},{immediate:true})
watch(()=>props.refreshToken,async()=>{
 if(busy.value)return
 const ticket=++epoch
 try{
  const next:Snapshot=await request(props.base+'/graph',props.auth)
  if(ticket!==epoch)return
  const changed=next.generation!==data.value?.generation
  data.value=next
  error.value=''
  if(changed||!nodes.value.some(n=>n.id===selected.value)){
   select(fields.value[0]?.id||'')
   saved.value=''
  }else if(link.value){
   const old=link.value
   link.value=next.edges.find(e=>e.source===old.source&&e.target===old.target)
  }
 }catch{
  if(ticket!==epoch)return
  data.value=undefined;select('');saved.value=''
  error.value='关系快照未更新，请刷新关系或继续人工复核。'
 }
})
</script>

<template>
<section data-testid="graph" class="graph">
  <div class="line">
    <h2>04　关联核查 <small>模拟数据</small></h2>
    <button data-testid="graph-refresh" :disabled="busy" @click="load()">刷新关系</button>
  </div>
  <p v-if="busy" role="status">正在核对近 168 小时内已知的记录…</p>
  <p v-if="error" role="alert" class="warning">{{error}}</p>
  <p v-if="saved" data-testid="graph-saved" role="status" class="notice">{{saved}}</p>
  <template v-if="data">
    <p>{{data.batch}}。{{data.logistics}}。</p>
    <p>北京时间 {{local(data.window_start)}} 至 {{local(data.as_of)}}，不含截止时刻及本案。
      快照 v{{data.generation}} 在查询时已生成 {{data.age_s}} 秒，查询用时 {{data.elapsed_ms}} 毫秒。</p>
    <p v-if="data.truncated" class="warning" role="alert">{{cuts[data.reason||'']||'范围不完整'}}，仅展示已见关系。请转人工核查。</p>
    <div class="stats">
      <div>同址申请账号<b>{{data.metrics.address_accounts??'未知'}}</b></div>
      <div>同设备账号<b>{{data.metrics.device_accounts??'未知'}}</b></div>
      <div>局部连通账号（含本案）<b>{{data.truncated?'已见 ':''}}{{data.metrics.component_size}}</b></div>
      <div>同址售后订单 / 签收订单<b>{{ratio}}</b></div>
    </div>
    <p>同一订单只计一次。设备和网络字段默认关闭。公共节点只作背景提示，不展开其他账号。</p>
    <p class="notice">G01 · {{data.g01.points}} 分　{{data.g01.reason}}。同一表单的地址和电话仅算一个来源，线索不用于直接定责。</p>
    <div v-if="fields.length" class="private">
      <div>
        <h3>两跳范围 · {{data.nodes.length}} 个节点，{{data.edges.length}} 条连线</h3>
        <p>选择账号或字段，再点击连线查看依据。</p>
        <div v-if="height<=600" class="map" :style="{height:height+'px'}">
          <div v-for="(group,i) in [accounts,fields]" :key="i" class="column" :class="{right:i}">
            <button v-for="n in group" :key="n.id" :class="{shared:n.public}"
              :data-testid="'graph-node-'+n.kind" :aria-pressed="selected===n.id" @click="select(n.id)">
              {{n.label}}{{n.public?' · 收起':''}}
            </button>
          </div>
          <svg :viewBox="'0 0 100 '+height" preserveAspectRatio="none" aria-hidden="true">
            <g v-for="e in data.edges" :key="e.source+e.target" @click="select(e.target,e)">
              <line v-for="pass in ['visible','hit']" :key="pass" x1="0" x2="100"
                :y1="y(accounts,e.source)" :y2="y(fields,e.target)"
                :class="[pass,{active:activeLinks.includes(e),chosen:e===link,folded:byId.get(e.target)?.public}]" />
            </g>
          </svg>
        </div>
        <label v-else>选择节点
          <select :value="selected" @change="select(($event.target as HTMLSelectElement).value)">
            <option v-for="(n,index) in nodes" :key="n.id" :value="n.id">{{index+1}} · {{n.label}}{{n.public?'（收起）':''}}</option>
          </select>
        </label>
        <div class="links">
          <button v-for="e in activeLinks" :key="e.source+e.target" data-testid="graph-edge"
            :aria-pressed="e===link" @click="link=e">{{byId.get(e.source)?.label}} — {{byId.get(e.target)?.label}}</button>
        </div>
        <div v-if="link" class="evidence" data-testid="graph-detail">
          <strong>{{kinds[byId.get(link.target)?.kind||'']}} · {{link.source_group}} · {{link.orders}} 笔订单</strong>
          <p>首次 {{local(link.first)}}<br>最近 {{local(link.last)}}</p>
        </div>
      </div>
      <div v-if="can('approve')">
        <h3>主管更正</h3>
        <p v-if="data.truncated">范围不完整，请刷新后再更正。</p>
        <p v-else-if="!focus||focus.kind==='account'">选择一个需要核实的字段节点后可提交更正。</p>
        <form v-else @submit.prevent="load(true)">
          <div>当前节点　<strong>{{focus.label}}</strong>（{{kinds[focus.kind]}}）</div>
          <select v-model="action" required aria-label="更正类型" data-testid="graph-action">
            <option disabled value="">请选择更正类型</option>
            <option v-if="!focus.public" value="PUBLIC">{{labels.PUBLIC}}</option>
            <option value="WRONG">{{labels.WRONG}}</option>
            <option value="BATCH">{{labels.BATCH}}</option>
          </select>
          <input v-model="reason" data-testid="graph-reason" required maxlength="160" aria-label="关系更正依据" placeholder="填写核查依据，请勿输入个人信息">
          <button data-testid="graph-apply" :disabled="busy||!reason.trim()||!action" class="solid">提交更正并重算</button>
        </form>
      </div>
    </div>
    <p v-else-if="!data.truncated">当前没有可用于核查的字段节点。</p>
    <details v-if="data.history.length">
      <summary>最近变更（{{data.history.length}}）</summary>
      <p v-for="(h,i) in data.history" :key="i">{{local(h.at)}} · {{labels[h.action]||h.action}}</p>
    </details>
  </template>
</section>
</template>

<style scoped>
.graph{container-type:inline-size;overflow-wrap:anywhere}
.line{flex-wrap:wrap}
.stats,.private{display:grid;gap:12px;margin-top:16px}
.stats{grid-template-columns:repeat(4,minmax(0,1fr));font-size:13px;color:var(--sub)}
.stats>div,.evidence{border-radius:8px;background:#f4f7f9;padding:12px}
.stats b{display:block;color:#192e3d;font-size:17px;margin-top:4px;font-variant-numeric:tabular-nums}
.private{grid-template-columns:minmax(0,1.35fr) minmax(0,1fr);gap:24px;padding-top:16px;border-top:1px solid var(--edge)}
.map{display:flex;justify-content:space-between;position:relative;margin:12px 0}
.column{display:flex;flex-direction:column;justify-content:space-around;width:37%}
.column.right{width:44%}
.map svg{position:absolute;left:37%;width:19%;height:100%;top:0}
line{stroke:#bccbd3;stroke-width:2;vector-effect:non-scaling-stroke}
line.folded{stroke-dasharray:5 4}
line.active{stroke:var(--teal)}
line.chosen{stroke-width:4}
line.hit{stroke:transparent;stroke-width:13;stroke-dasharray:none;cursor:pointer}
.map button,.links button{padding:6px 2px;font-size:13px;min-height:40px}
button.shared{border-style:dashed}
button[aria-pressed=true]{border-color:var(--teal);background:#e6f4ef;color:#0e594e;font-weight:600}
.links{display:flex;gap:6px;flex-wrap:wrap;max-height:220px;overflow:auto;padding:4px}
.links button{padding:6px 10px}
.evidence{margin-top:10px;font-size:14px}
form{display:grid;grid-template-columns:minmax(0,1fr);margin-top:12px}
select{font:inherit;padding:9px;border-radius:7px;background:white;color:inherit;border:1px solid #c6d2d9;max-width:100%}
@container (max-width:720px){.stats{grid-template-columns:repeat(2,minmax(0,1fr))}.private{grid-template-columns:minmax(0,1fr)}}
@container (max-width:330px){.map button,.stats{font-size:12px}.stats{gap:6px}.stats>div{padding:9px}.stats b{font-size:14px}}
@media print{.graph{display:none}}
</style>
