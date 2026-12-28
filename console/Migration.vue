<script setup lang="ts">
import {onMounted,ref} from 'vue'
import {request,type Lab} from './session'
const props=defineProps<{lab:Lab}>()
const user=props.lab.auth.lead
const station=ref<any>(),graph=ref<any>(),pending=ref(false),warning=ref(''),cases=ref<string[]>([]),rid=ref('')
const status:Record<string,string>={IDLE:'尚未升级',SWITCHED:'试用读取器已通过',ROLLED_BACK:'已回退至旧版',KEPT_CURRENT:'保持现版',WAIT_SEAL:'等待工位封存'}
const path='/v3/migration'
let replay:{body:any,key:string}|undefined
async function action(op='',again=false){
 if(pending.value)return
 pending.value=true;warning.value=''
 try{
   if(!op&&!again){
     station.value=await request(path,user)
     const rows=await request('/v1/returns?limit=25',user)
     cases.value=rows.items.map((i:any)=>i.return_id)
     if(!cases.value.includes(rid.value)){rid.value=cases.value[0]||'';graph.value=undefined}
   }else{
     const local=['TRY','FAIL','ROLLBACK'].includes(op)
     if(!again)replay={key:crypto.randomUUID(),body:local?{action:op,revision:station.value.revision}:{action:op,revision:graph.value?.revision??0,rid:rid.value}}
     const result=await request(path,user,replay!.body,replay!.key)
     replay=undefined
     if(result.station)station.value=result.station
     if(result.graph)graph.value=result.graph
   }
 }catch(e){
   warning.value=(e as Error).message
   if(/HTTP 4/.test(warning.value))replay=undefined
 }finally{pending.value=false}
}
onMounted(()=>action())
</script>
<template>
<section>
 <div class="line"><h2>工位读取器升级演练</h2><button @click="action()" :disabled="pending">刷新工位</button></div>
 <p>共用本机工位队列。演练只切换队列读取器版本，不安装系统服务。正在录像时会延后，待传素材保留在原目录。</p>
 <p role="alert" v-if="warning" class="warning">{{warning}} <button v-if="replay" @click="action('',true)">按原键查回</button></p>
 <template v-if="station">
 <div class="stats"><div>当前版本<b>{{station.version}}</b></div><div>未结束会话<b>{{station.active}}</b></div><div>待传任务<b>{{station.backlog}}</b></div><div>回退版本<b>{{station.rollback}}</b></div></div>
 <p data-testid="upgrade-state" class="notice">{{status[station.outcome]}} · 队列格式 v{{station.queue_schema}} · 可用空间 {{(station.available_bytes/1024**3).toFixed(1)}} GiB</p>
 <div class="actions">
 <button data-testid="upgrade-try" class="solid" :disabled="pending||!!replay||station.version!=='1.1'" @click="action('TRY')">试用 1.2 读取器</button>
 <button data-testid="upgrade-fail" :disabled="pending||!!replay||station.version!=='1.1'" @click="action('FAIL')">模拟新版启动失败</button>
 <button data-testid="upgrade-back" :disabled="pending||!!replay||station.version!=='1.2'" @click="action('ROLLBACK')">切回 1.1</button>
 </div>
 <details v-if="station.matched"><summary>查看升级前后检查结果</summary>
 <p>模拟签名已核验，备份已在独立文件试恢复。共核验 {{station.asset_count}} 份本地素材，事件顺序、锁重、清单及待传记录一致。</p><p v-for="(s,k) in station.checks" :key="k">{{k}}　<code>{{s}}</code></p>
 </details>
 </template>
</section>
<section>
 <h2>关系查询对照</h2>
 <p>选取本店一笔退件，对照同一时刻的 NetworkX 基线和 PostgreSQL 事件投影。只有这一笔能切换试读，事件滞后或结果不同就回到旧读。</p>
 <div class="actions" v-if="cases.length">
 <select aria-label="试读退件" v-model="rid" @change="graph=undefined" :disabled="pending||!!replay"><option v-for="c in cases" :key="c">{{c}}</option></select>
 <button :disabled="pending||!!replay" data-testid="graph-compare" @click="action('COMPARE')">同窗核对</button>
 <button :disabled="pending||!!replay||!graph?.equal||graph?.selected==='projection'" class="solid" data-testid="graph-canary" @click="action('CANARY')">仅本案试读</button>
 <button :disabled="pending||!!replay||graph?.selected!=='projection'" data-testid="graph-back" @click="action('ROLLBACK_GRAPH')">切回旧读</button>
 </div>
 <p v-else>请先在「辅助复核」创建模拟退件，再点「刷新工位」。</p>
 <template v-if="graph">
 <p class="notice" data-testid="graph-mode">{{graph.selected==='projection'?'本案使用事件投影':'当前使用旧读'}} · {{graph.equal?'两路一致':graph.reason||'已停止试读'}}<span v-if="!graph.stopped"> · 已追到 {{graph.cursor}} / {{graph.generation}}</span></p>
 <template v-if="!graph.stopped">
 <p>截止 {{graph.cutoff}} · {{graph.node_count}} 个节点 · {{graph.edge_count}} 条边 · {{graph.elapsed_ms}} ms</p>
 <div class="stats"><div v-for="(label,k) in {baseline:'基线',candidate:'投影'}" :key="k">{{label}}同址申请 / 签收<b>{{graph[k]?.ratio.numerator??'—'}} / {{graph[k]?.ratio.denominator??'—'}}</b>连通账号 {{graph[k]?.component_size??'—'}}</div></div>
 </template>
 </template>
</section>
</template>
<style scoped>
.stats{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(45%,180px),1fr));gap:12px;margin-top:18px}
.stats div{background:#f1f6f7;padding:15px;border-radius:8px;color:#4c626f;font-size:14px}.stats b{display:block;font-size:24px;color:#132f3c}
select{font:inherit;padding:10px;max-width:100%;border:1px solid #c6d2d9;color:inherit;border-radius:6px}
.actions,details{margin-top:16px}.line{flex-wrap:wrap}p{overflow-wrap:anywhere}
</style>
