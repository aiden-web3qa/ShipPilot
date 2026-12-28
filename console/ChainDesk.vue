<script setup lang="ts">
import {computed,onMounted,onUnmounted,ref,watch} from 'vue'
import {request,type Lab} from './session'
import {pollingAllowed} from './identity'
import {desks} from './workbench'
import ChainFiles from './ChainFiles.vue'
import {
 conditions,stages,targets,weighing,formatTime,ongoing,attention,describe,
 type ChainRow,type Mode,type Snapshot,type Command,type Action
} from './chain'

const props=defineProps<{desk:'shipping'|'returns'|'manage',lab:Lab,ticket?:string}>()
const emit=defineEmits<{synced:[ready:boolean]}>()
const central=props.desk==='manage',returns=props.desk==='returns'
const actor=desks[props.desk].actor
const station=central?'central':actor
const auth=()=>props.lab.auth[actor]||{}
const snapshot=ref<Snapshot>(),chosen=ref(''),parcel=ref(props.ticket||''),mode=ref<Mode>('SIMULATED')
const query=ref(''),filter=ref<'any'|'attention'|'SYNCED'|'ARCHIVED'>('any')
const inventory=computed(()=>snapshot.value?.inventory)
const rows=computed(()=>snapshot.value?.rows||[])
const pending=computed(()=>rows.value.filter(attention))
const visible=computed(()=>rows.value.filter(r=>{
 const q=query.value.toUpperCase().trim()
 const ok=filter.value==='attention'?attention(r):filter.value==='any'||r.state===filter.value
 return ok&&[r.station,r.parcel,r.actor,r.receipt].some(v=>v?.toUpperCase().includes(q))
}))
const selected=computed(()=>rows.value.find(r=>r.attempt===chosen.value))
watch(()=>selected.value?.state,state=>emit('synced',state==='SYNCED'))
const condition=ref<ChainRow['condition']>(''),note=ref(''),ice=ref(true),other=ref(false)
const near=ref<HTMLElement>(),historyParcel=ref(props.ticket||'')
const lookupValid=computed(()=>/^[A-Z0-9][A-Z0-9-]{5,39}$/.test(query.value.trim().toUpperCase()))
const ready=computed(()=>!!condition.value&&(condition.value==='INTACT'||!!note.value.trim()))
const valid=computed(()=>/^[A-Z0-9][A-Z0-9-]{5,39}$/.test(parcel.value.trim()))
const error=ref(''),message=ref(''),reading=ref(false),writing=ref(false),stale=ref(false)
const unknown=ref<Command>(),confirming=ref<'archive'|'cancel'|'reject'>()
const locked=computed(()=>writing.value||stale.value||!!unknown.value)
const busy=computed(()=>snapshot.value?.busy||rows.value.some(ongoing))
const instructions:Record<keyof typeof stages,string>={
 CAPTURING:'保持包裹与编号在双路画面内，等待下一步提示。',
 WAITING:'按下方提示摆放实物，完成后再确认。',
 CAPTURED:'先核对收件原片和外包装。按工位提示操作，拆包过程须在双路镜头内。',
 INSPECTING:'分项称重中。请按提示逐项摆放，确认后再移动物品。',
 REVIEW:'核对编号、录像和重量，确认无误后提交签收。提交后无法在工位修改。',
 PENDING:'尚未收到签收回执。保留现场原件，恢复连接后按原单补传，系统每 45 秒自动重试，请勿重拍。',
 SYNCED:'已收到签收回执。交接时请核对编号和回执，按仓库规定保管原片。',
 BLOCKED:'原件或设备核验未通过。请停止交付，保留原片并将实物单独暂存。',
 INTERRUPTED:'采集未完成。请保留现有原片，将实物单独暂存并通知主管。',
 ARCHIVED:'已登记隔离，未提交签收。请保留实物与原件，等待主管处理。'
}
watch(()=>[selected.value?.attempt,selected.value?.state].join(':'),()=>{
 const r=selected.value
 condition.value=r?.condition||''
 note.value=r?.note||''
 ice.value=r?.weights?r.weights.ice_g>0:true
 other.value=!!r?.weights?.other_g
 confirming.value=undefined
})
let serial=0,timer=0
function schedule(){
 clearTimeout(timer)
 timer=window.setTimeout(()=>{
  if(!document.hidden&&pollingAllowed())void refresh()
  else schedule()
 },stale.value?5500:busy.value?1250:selected.value?.state==='PENDING'?5000:20000)
}
function accept(data:Snapshot,captured?:string){
 if(data.station!==station||!Array.isArray(data.rows))throw Error('CHAIN_STALE')
 snapshot.value=data
 if(!data.configured||props.ticket)mode.value='SIMULATED'
 if(captured){
  query.value=''
  filter.value='any'
  chosen.value=data.rows.find(r=>r.parcel===captured)?.attempt||''
  parcel.value=''
  mode.value='SIMULATED'
 }
 if(!selected.value){
  const target=central?data.rows[0]:data.rows.find(ongoing)||pending.value[0]||data.rows[0]
  chosen.value=target?.attempt||''
 }
 stale.value=false
}
async function refresh(manual=false,lookup=historyParcel.value){
 if(writing.value||reading.value)return
 const n=++serial
 reading.value=true
 clearTimeout(timer)
 try{
  const data=await request('/chain/state?station='+station+(lookup?'&parcel='+encodeURIComponent(lookup):''),auth())
  if(n!==serial)return
  if(lookup!==historyParcel.value){
   historyParcel.value=lookup
   filter.value='any'
   query.value=''
  }
  accept(data)
  if(manual)error.value=''
 }catch(e){
  if(n!==serial)return
  stale.value=true
  if(manual||!snapshot.value)error.value=describe((e as Error).message)
 }finally{
  if(n===serial){reading.value=false;schedule()}
 }
}
function wake(){if(!document.hidden&&pollingAllowed())void refresh()}
function choose(r:ChainRow){
 if(writing.value)return
 chosen.value=r.attempt
 message.value=''
 if(!stale.value)error.value=''
 if(window.innerWidth<=800)near.value?.scrollIntoView({block:'start'})
}
async function send(body:Command){
 if(writing.value)return
 const n=++serial
 clearTimeout(timer)
 reading.value=false
 writing.value=true
 confirming.value=undefined
 message.value=''
 error.value=''
 try{
  const data=await request('/chain/actions',auth(),body,body.command_id)
  if(n!==serial)return
  if(historyParcel.value){
   await request('/chain/state?station='+station+'&parcel='+encodeURIComponent(historyParcel.value),auth()).then(result=>{
    if(n===serial)accept(result)
   })
  }else accept(data,body.parcel)
  unknown.value=undefined
  if(body.action==='capture')near.value?.scrollIntoView({block:'nearest'})
  if(body.action==='verify')message.value='中央原件复核通过。'
  if(body.action==='retry'&&selected.value?.state==='PENDING')message.value='尚未收到回执，请检查中央服务连接。'
 }catch(e){
  if(n!==serial)return
  const reason=(e as Error).message
  if(reason.includes('HTTP 4')){
   unknown.value=undefined
   error.value=describe(reason)
  }else{
   unknown.value=body
   stale.value=true
  }
 }finally{
  if(n===serial){
   writing.value=false
   if(error.value||unknown.value)void refresh()
   else schedule()
  }
 }
}
function run(action:Action){
 if(locked.value||confirming.value&&confirming.value!==action)return
 const body:Command={action,station,command_id:crypto.randomUUID()}
 if(action==='inventory'){if(!central&&!busy.value)void send(body);return}
 if(action==='capture'){
  if(!valid.value||busy.value||!snapshot.value||central)return
  body.parcel=parcel.value.trim()
  body.mode=mode.value
 }else{
  const r=selected.value
  if(!r)return
  body.attempt=r.attempt
  if(action==='confirm')body.prompt_id=r.prompt_id
  if(action==='inspect'||action==='approve'){
   if(returns&&!ready.value)return
   body.condition=returns?condition.value:''
   body.note=returns?note.value.trim():''
   if(action==='inspect'){body.ice_present=ice.value;body.other_present=other.value}
  }
 }
 void send(body)
}
onMounted(()=>{
 window.addEventListener('online',wake)
 document.addEventListener('visibilitychange',wake)
 void refresh()
})
onUnmounted(()=>{
 ++serial
 clearTimeout(timer)
 window.removeEventListener('online',wake)
 document.removeEventListener('visibilitychange',wake)
})
</script>
<template>
 <section class="chain" :class="{attached:!!ticket}" data-testid="chain" :data-station="station">
  <div class="heading">
   <h2>{{central?'中央原件台账':returns?'退货拆包与验货':'发货原片采集'}}</h2>
   <span v-if="snapshot" class="muted">签收位置 · {{targets[snapshot.destination]}}</span>
   <button v-if="!central&&!ticket" data-testid="chain-inventory" :disabled="!snapshot||locked||busy" @click="run('inventory')">清点设备</button>
   <button class="refresh" data-testid="chain-refresh" :disabled="writing||reading" @click="refresh(true)">刷新记录</button>
  </div>
  <div v-if="inventory&&!ticket" class="tip" role="status" data-testid="chain-inventory-summary">
   <p v-if="inventory.scanning">正在清点本机串口和视频设备，不打开串口，不录制。</p>
   <template v-else>
    <b>串口候选 {{inventory.serial??'未知'}} · 视频候选 {{inventory.cameras??'未知'}} · {{inventory.matched?'标识匹配':'尚未匹配'}}</b>
    <p v-for="issue in inventory.issues" :key="issue">{{describe(issue)}}</p>
    <small>{{inventory.at?formatTime(inventory.at):''}} 北京时间。仅核对连接，采集前仍须确认相机方向和秤的回零状态。</small>
   </template>
  </div>
  <div v-if="unknown" role="alert" class="notice" data-testid="chain-unknown">
   {{unknown.parcel||'本次'}} 操作结果尚未确认，请先核对列表。按原请求重试会沿用同一操作编号。
   <button :disabled="writing||stale" @click="send(unknown)" data-testid="chain-replay">按原请求重试</button>
  </div>
  <p v-if="error" role="alert" class="notice" data-testid="chain-error">{{error}}</p>
  <p v-if="stale" role="alert" class="notice">没有获取到最新记录，请检查工位连接和授权后刷新。核对前请勿重新采集。</p>
  <p v-else-if="!snapshot" role="status">正在读取原件记录…</p>
  <p v-if="message" class="success" role="status" data-testid="chain-message">{{message}}</p>
  <template v-if="snapshot">
   <form v-if="!central&&!historyParcel" class="new" @submit.prevent="run('capture')">
    <label>隔离编号
     <input v-model="parcel" data-testid="chain-parcel" maxlength="40" autocomplete="off" placeholder="扫描或输入隔离编号" :disabled="locked||busy" :aria-invalid="!!parcel&&!valid" aria-describedby="parcel-hint">
    </label>
    <label>采集方式
     <select v-model="mode" data-testid="chain-mode" :disabled="locked||busy">
      <option value="SIMULATED">模拟设备</option><option value="HARDWARE" :disabled="!snapshot.configured">现场设备</option>
     </select>
    </label>
    <button class="primary" data-testid="chain-capture" type="submit" :disabled="!valid||locked||busy">{{busy?'工位作业中':returns?'开始收件录像':'开始双路录像'}}</button>
    <small id="parcel-hint" :class="{invalid:parcel&&!valid}">输入 6 至 40 位大写字母、数字或短横线，首位不能是短横线。{{!snapshot.configured?'工位未配置现场设备，当前仅可模拟。':mode==='SIMULATED'?'模拟原片仅供流程演练。':'请将隔离编号和实物一同放入双路画面。'}}</small>
   </form>
   <button v-if="ticket&&!rows.length" type="button" class="primary" data-testid="chain-capture" :disabled="!valid||locked||busy||reading" @click="run('capture')">{{returns?'开始模拟收件录像':'开始模拟发货录像'}}</button>
   <div class="grid">
    <aside v-if="!ticket" class="ledger">
     <div class="heading">
      <h3>原件记录 · {{rows.length}}</h3>
      <span v-if="pending.length" class="pill">{{pending.length}} 待处理</span>
     </div>
     <div class="lookup">
      <small v-if="!historyParcel">最近 100 条，输入完整隔离编号可查历史记录。</small>
      <small v-else>历史编号 · {{historyParcel}}</small>
      <input v-model="query" data-testid="chain-search" aria-label="查找编号、工位、操作人或回执" type="search" placeholder="编号、工位、操作人或回执" @keydown.enter.prevent="lookupValid&&refresh(true,query.trim().toUpperCase())">
      <button v-if="lookupValid" data-testid="chain-lookup" :disabled="writing||reading" @click="refresh(true,query.trim().toUpperCase())">按编号查历史</button>
      <button v-if="historyParcel" data-testid="chain-recent" :disabled="writing||reading" @click="refresh(true,'')">返回最近记录</button>
     </div>
     <select v-model="filter" data-testid="chain-filter" aria-label="筛选状态">
      <option value="any">全部状态</option><option value="attention">待处理</option>
      <option value="SYNCED">已签收</option><option value="ARCHIVED">已隔离</option>
     </select>
     <div class="list">
      <p v-if="!visible.length" class="muted">{{rows.length?'没有匹配的记录。':'暂无原件记录。'}}</p>
      <button v-for="r in visible" :key="r.attempt" :data-attempt="r.attempt" :aria-current="chosen===r.attempt?'true':undefined" type="button" :disabled="writing" @click="choose(r)">
       <span class="entry"><b>{{r.parcel}}</b><span class="pill" :class="{done:r.state==='SYNCED',warn:attention(r)}">{{stages[r.state]}}</span></span>
       <small>{{r.station}} · {{formatTime(r.at)}}</small>
      </button>
     </div>
    </aside>
    <section ref="near" class="record" aria-label="原件详情">
     <div v-if="!selected&&!ticket" class="empty">
      <h3>{{historyParcel?'没有查到对应编号':central?'等待工位提交原件':'开始前请核对实物和隔离编号'}}</h3>
      <p v-if="historyParcel">请核对隔离编号和工位，或返回最近记录继续操作。</p>
      <p v-else-if="central">按编号、工位或回执搜索记录，逐单检查两路原片和验货结果。</p>
      <p v-else-if="returns">先录下外包装与收件重量，再按提示拆包，分别称量商品、包装、冰袋和辅材。</p>
      <p v-else>将包裹放在秤上，保持编号和称重过程在镜头内。采集完成后先核对原片，再提交签收。</p>
     </div>
     <template v-else-if="selected">
      <div class="heading">
       <h3 data-testid="chain-current">{{selected.parcel}}</h3>
       <span class="pill" :class="{done:selected.state==='SYNCED',warn:attention(selected)}" data-testid="chain-state" :data-state="selected.state" role="status">{{stages[selected.state]}}</span>
      </div>
      <p class="muted">{{selected.station}} · {{selected.actor}} · {{selected.mode==='HARDWARE'?'现场设备':'模拟设备'}} · {{formatTime(selected.at)}} 北京时间</p>
      <p v-if="!central" :class="attention(selected)?'tip':'muted'">{{instructions[selected.state]}}</p>
      <p v-if="selected.issue" class="notice" data-testid="chain-issue">{{describe(selected.issue)}}</p>
      <p v-if="selected.state==='SYNCED'&&selected.receipt" class="success" data-testid="chain-receipt">签收回执　<code>{{selected.receipt}}</code></p>
      <p v-if="selected.verified_at" class="muted" data-testid="chain-verified">中央复核通过 · {{formatTime(selected.verified_at)}} 北京时间</p>
      <dl v-if="selected.weights||selected.net_g!=null&&(selected.station==='ST-03'||selected.weights)" class="weights" data-testid="chain-weights">
       <div v-if="selected.gross_g!=null"><dt>整包毛重</dt><dd>{{selected.gross_g}} g</dd></div>
       <div v-if="selected.net_g!=null"><dt>扣除包装后净重</dt><dd>{{selected.net_g}} g</dd></div>
       <template v-if="selected.weights">
        <div v-for="(label,key) in weighing" :key="key"><dt>{{label}}</dt><dd>{{selected.weights[key]===0?'确认未放':selected.weights[key]+' g'}}</dd></div>
       </template>
      </dl>
      <p v-if="selected.delta_g!=null" class="muted" data-testid="chain-balance">各项实称合计与毛重相差 {{Math.abs(selected.delta_g)}} g。</p>
      <p v-if="selected.preliminary" class="muted" data-testid="chain-initial">拆包记录 · {{conditions[selected.preliminary.condition]}}　{{selected.preliminary.note}}</p>
      <p v-if="selected.approved_by" class="muted">提交人 · {{selected.approved_by}}</p>
      <form v-if="returns&&(selected.state==='CAPTURED'||selected.state==='REVIEW')" @submit.prevent="run(selected.state==='CAPTURED'?'inspect':'approve')">
       <fieldset v-if="selected.state==='CAPTURED'" :disabled="locked">
        <legend>本次拆包包含</legend>
        <label><input v-model="ice" data-testid="chain-ice" type="checkbox">冰袋</label>
        <label><input v-model="other" data-testid="chain-other" type="checkbox">额外辅材</label>
        <small>没有放入的物品须在镜头前确认。商品和包装必须分别称重。</small>
       </fieldset>
       <label>验货{{selected.state==='CAPTURED'?'初判':'结果'}}
        <select v-model="condition" data-testid="chain-condition" required :disabled="locked">
         <option value="" disabled>请选择，尚未看清可选待查</option>
         <option v-for="(label,k) in conditions" :key="k" :value="k">{{label}}</option>
        </select>
       </label>
       <label>现场说明{{condition==='INTACT'?'（选填）':'（异常必填）'}}
        <textarea v-model="note" :disabled="locked" :required="condition!=='INTACT'" rows="2" maxlength="160" data-testid="chain-note" placeholder="描述外观、数量或差异，请勿填写个人信息"></textarea>
       </label>
       <button v-if="selected.state==='CAPTURED'" class="primary" data-testid="chain-inspect" :disabled="locked||!ready||!!confirming">开始拆包录像与分项称重</button>
       <button v-else class="primary" data-testid="chain-approve" :disabled="locked||!ready||!!confirming">确认验货并提交签收</button>
      </form>
      <p v-else-if="selected.condition" data-testid="chain-result">验货结果 · <b>{{conditions[selected.condition]}}</b>{{selected.note?'　'+selected.note:''}}</p>
      <div v-if="!central&&ongoing(selected)" class="progress" aria-live="polite">
       <p v-if="selected.prompt" data-testid="chain-prompt">{{selected.prompt}}</p>
       <button v-if="selected.state==='WAITING'&&selected.prompt_id" class="primary" data-testid="chain-confirm" :disabled="locked||!!confirming" @click="run('confirm')">已完成，继续</button>
       <button v-if="!confirming" data-testid="chain-cancel" :disabled="locked" @click="confirming='cancel'">中止采集</button>
      </div>
      <div class="actions">
       <button v-if="central&&selected.state==='SYNCED'" class="primary" data-testid="chain-verify" :disabled="locked" @click="run('verify')">复核中央原件</button>
       <button v-if="desk==='shipping'&&selected.state==='REVIEW'" class="primary" data-testid="chain-approve" :disabled="locked||!!confirming" @click="run('approve')">确认原片并提交签收</button>
       <button v-if="!central&&selected.state==='PENDING'" class="primary" data-testid="chain-retry" :disabled="locked" @click="run('retry')">按原单补传</button>
       <button v-if="!central&&!confirming&&(selected.state==='CAPTURED'||selected.state==='REVIEW')" data-testid="chain-reject" :disabled="locked" @click="confirming='reject'">原片或编号不符，隔离</button>
       <button v-if="!central&&!confirming&&(selected.state==='BLOCKED'||selected.state==='INTERRUPTED')" data-testid="chain-archive" :disabled="locked" @click="confirming='archive'">登记隔离</button>
      </div>
      <div v-if="confirming" class="notice">
       <p>{{confirming==='cancel'?'确认中止本次采集？本次记录将无法继续交付。':'确认已隔离实物、保管原件并通知主管？'}}</p>
       <button :disabled="locked" data-testid="chain-execute" @click="run(confirming)">{{confirming==='cancel'?'确认中止':'确认隔离'}}</button>
       <button @click="confirming=undefined">返回</button>
      </div>
      <p v-if="writing" role="status">正在提交，请勿重复操作…</p>
      <ChainFiles v-if="selected.files.length" :key="selected.attempt" :row="selected" :station="station" :auth="auth()"/>
      <details>
       <summary>采集编号与校验信息</summary>
       <code>{{selected.attempt}}</code>
       <p v-if="selected.digest">摘要　<code>{{selected.digest}}</code></p>
      </details>
     </template>
    </section>
   </div>
  </template>
 </section>
</template>
<style scoped src="./chain.css"></style>
