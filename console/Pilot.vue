<script setup lang="ts">
import {computed,onMounted,onUnmounted,ref} from 'vue'
import {request,type Lab,type Site} from './session'
import PilotDevices from './PilotDevices.vue'
import PilotOutage from './PilotOutage.vue'

const station=ref<Site>('ST-03'),busy=ref(false),err=ref(''),note=ref(''),st=ref<any>()
const actor=ref('lead'),limit=ref(1),pin=ref(''),left=ref(0)
const group=ref('equipment'),scenario=ref('NORMAL')
const fields:Record<string,[string,number,number]>={orders_per_hour:['每小时单量',1,120],uplink_mbps:['上行 Mbit/s',1,100],free_gb:['可用空间 GB',2,1000],review_per_hour:['每小时人工量',0,200]}
const defaults={orders_per_hour:50,uplink_mbps:24,free_gb:160,review_per_hour:60}
const options=ref<Record<string,number>>({...defaults})
const verifiedPlan=computed(()=>st.value?.results.capacity?.metrics.plan)
const dirty=computed(()=>st.value?.mode==='CHECKING'&&(limit.value!==st.value.limit||(verifiedPlan.value&&Object.keys(fields).some(k=>options.value[k]!==verifiedPlan.value[k]))))
const groups:Record<string,string>={equipment:'机位与称量',capacity:'断网与人力',documents:'读图与回执',archive:'恢复与切换'}
const scenarios:Record<string,Record<string,string>>={
 equipment:{PORT_SWAP:'端口对调',WRONG_DEVICE:'设备不匹配',OCCLUDED:'视野遮挡',FOREIGN_FRAME:'混入邻单',CAMERA_GAP:'录像中断',SCALE_DRIFT:'秤值漂移',SCALE_DISCONNECT:'电子秤离线',SCAN_SPLIT:'扫码报文分段'},
 capacity:{NO_RENEWAL:'单张许可到期',NO_HANDOVER:'缺少交班许可',LOW_DISK:'剩余空间不足',SLOW_UPLINK:'上行不足',UNDERSTAFFED:'人工不足',WRONG_RECEIPT:'回执错绑'},
 documents:{MISREAD:'误读净重',DUPLICATE:'重复答卷',MASK_LEAK:'遮罩遗漏',WRONG_TARGET:'错收件方',WRONG_HASH:'摘要不符',REVOKED:'授权撤销',WRONG_RECEIPT:'回执损坏'},archive:{}}
const modes:Record<string,string>={TRAINING:'普通联调',CHECKING:'等待核验',PENDING:'等待复核',LIMITED:'限量开录',STOPPED:'已暂停',EXHAUSTED:'名额用完',EXPIRED:'时限已到'}
const actions:Record<string,string>={ARM:'开始新批次',TRAINING:'恢复普通联调',CHECK_BEGIN:'开始复测',CHECK:'执行检查',REQUEST:'申请限量',APPROVE:'批准模拟批次',START:'扫码开录',STOP:'暂停新单'}
const problems:Record<string,string>={RIG_BUSY:'设备联调尚未通过，请核对当前工位的复测和批准记录。',SHIFT_BUSY:'请先在首班值守完成告警处置或交接班。',GATE_CLOSED:'值班台已暂停店铺新增，请先核对停用原因。',STALE_REVISION:'操作未生效，其他窗口已更新，请核对最新批次。',RECHECK_REQUIRED:'检查中断，原通过记录已失效，请排查后重试。',USED_TRIAL:'该编号已使用或正在读图，请换一个编号。',WAIT_SEAL:'先封存正在录制的包裹。',TRIAL_EXPIRED:'答题超时，请重新开始。',OPTIONS:'请按输入框的上下限填写整数。',STOP_FIRST:'请先暂停新单。'}
const archives=['H06','H07','H09']
const testGroup=(k:string)=>['H01','H02'].includes(k)?'equipment':['H03','H08'].includes(k)?'capacity':archives.includes(k)?'archive':'documents'
const r=computed(()=>st.value?.results||{})
const disabled=computed(()=>busy.value||['PENDING','LIMITED'].includes(st.value?.mode))
const used=computed<number[]>(()=>st.value?.reading.participants||[])
const participant=ref(1),trial=ref<any>(),shown=ref(false),visible=ref(false)
const answer=ref({topic:'',delta:null as number|null,basis:''})
let timer=0,clock=0,deadline=0,seq=0,poll=0
function choose(k:string){group.value=k;scenario.value='NORMAL';note.value=''}
async function auth(user:string){const lab:Lab=await request('/lab/state');return lab.auth[user]}
async function sync(){
 const ticket=++seq
 const data=await request('/pilot/state?station='+station.value,await auth(actor.value))
 if(ticket!==seq)return
 const reset=!st.value||data.station!==st.value.station||data.batch!==st.value.batch||data.mode!==st.value.mode||data.checks.H03?.time!==st.value.checks.H03?.time
 st.value=data
 if(reset){
  limit.value=data.limit||1
  options.value={...(verifiedPlan.value||defaults)}
 }
 left.value=data.remaining_s
 deadline=performance.now()+left.value*1000
 if(used.value.includes(participant.value))participant.value=Array.from({length:10},(_,i)=>i+1).find(v=>!used.value.includes(v))||1
}
async function run(work:()=>Promise<void>){
 if(busy.value)return
 busy.value=true;err.value='';note.value=''
 try{await work()}catch(e){
  const msg=(e as Error).message
  if(msg.includes('TRIAL_EXPIRED'))close()
  err.value=problems[msg.split(' ')[0]]||msg
  try{await sync()}catch{st.value=undefined}
 }finally{busy.value=false}
}
async function post(action:string,args:Record<string,unknown>={},user=actor.value){
 return request('/pilot/actions',await auth(user),{action,station:station.value,revision:st.value.revision,...args})
}
function act(action:string,args:Record<string,unknown>={}){
 return run(async()=>{
  await post(action,action==='STOP'&&st.value.batch?{batch:st.value.batch}:args)
  await sync()
  note.value=action==='CHECK'?(st.value.blockers.length?'待检查或需复查的项目还有 '+st.value.blockers.length+' 项。':'九项检查均通过，仅供模拟演练。'):actions[action]+'已记录。'
 })
}
function selectSite(site:Site){
 run(async()=>{station.value=site;st.value=undefined;pin.value='';choose('equipment');await sync()})
}
function save(){
 run(async()=>{
  const data=await request('/pilot/report?station='+station.value,await auth(actor.value))
  pin.value=data.fingerprint
  const a=document.createElement('a')
  a.href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}))
  a.download='pilot-'+station.value+'-v'+data.report.state.revision+'.json'
  a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1500)
 })
}
function cancel(){
 close()
 err.value='读图中断，本次未计分。两分钟后可重新使用该编号。'
}
function close(){
 clearTimeout(timer);trial.value=null;visible.value=false;shown.value=false
}
function interrupt(){
 if(document.hidden&&trial.value)cancel()
}
function start(){
 run(async()=>{
  answer.value={topic:'',basis:'',delta:null}
  trial.value=await post('VIEW',{participant:participant.value},'reviewer')
  interrupt()
 })
}
function openDialog(node:any){node.el.showModal()}
function timed(){
 shown.value=true;visible.value=true
 timer=window.setTimeout(()=>{visible.value=false;if(trial.value)delete trial.value.image},5000)
}
function submit(){
 run(async()=>{
  const row=await post('ANSWER',{...answer.value,token:trial.value.token,participant:trial.value.participant},'reviewer')
  close();await sync();note.value='本次复述'+(row.correct?'正确':'有误')+'，本机练习已记录。'
 })
}
onMounted(()=>{
 document.addEventListener('visibilitychange',interrupt)
 run(sync)
 clock=window.setInterval(()=>{
  if(st.value?.mode==='LIMITED'){
   left.value=Math.max(0,Math.ceil((deadline-performance.now())/1000))
  }
  if((++poll%4===0||(st.value?.mode==='LIMITED'&&left.value===0))&&!busy.value&&!trial.value){
    sync().catch(()=>{err.value='无法刷新，请核对工位状态。'})
  }
 },1000)
})
onUnmounted(()=>{document.removeEventListener('visibilitychange',interrupt);clearInterval(clock);close()})
</script>
<template>
<section class="pilot">
 <div class="top">
  <div class="switch"><button v-for="site in (['ST-03','RC-02'] as Site[])" :key="site" :data-testid="'site-'+site" :disabled="busy" :aria-pressed="station===site" @click="selectSite(site)">{{site==='ST-03'?'发货':'退件'}} {{site}}</button></div>
  <div class="tools"><button :disabled="busy" @click="run(sync)">刷新</button><button data-testid="export-report" :disabled="busy||!st" @click="save">导出签名记录</button></div>
 </div>
 <p v-if="err" role="alert" class="bad">{{err}}</p>
 <p v-if="pin">请单独保存本次会话的公钥指纹 <code data-testid="pin">{{pin}}</code></p>
 <template v-if="st">
  <div class="status">
   <div><small>当前工位 · {{station}}</small><h2 data-testid="pilot-mode">{{modes[st.mode]}} <small v-if="st.mode==='LIMITED'">还剩 {{left}} 秒</small></h2></div>
   <div><small>检查通过</small><h2 data-testid="score">{{9-st.blockers.length}} / 9</h2></div>
   <div><small>已开录 / 限额</small><h2>{{st.used}} / {{st.limit||'—'}}</h2></div>
   <div><small>现场签认</small><h2 class="hold">待复验</h2></div>
  </div>
  <p>模拟操作员 {{st.operator}}，备用台 {{st.fallback}}。仅在本机生效，现场放行保持关闭。演练结束前请导出记录。</p>
  <div class="tools rowline">
   <template v-if="!['LIMITED','PENDING'].includes(st.mode)">
    <label>限额 <select v-model.number="limit" data-testid="limit" :disabled="busy"><option v-for="i in 5" :value="i" :key="i">{{i}} 单</option></select></label>
    <button data-testid="arm" :disabled="busy" :class="{go:st.mode!=='CHECKING'}" @click="act('ARM',{limit})">{{st.mode==='CHECKING'?'重建批次并清空检查':'开始限量演练'}}</button>
   </template>
   <button v-if="st.mode==='CHECKING'" class="go" data-testid="check-all" :disabled="busy" @click="act('CHECK',{group:'all',scenario:'NORMAL',options})">检查全部九项</button>
   <label>模拟身份 <select v-model="actor" data-testid="actor" :disabled="busy"><option value="lead">主管甲</option><option value="both">主管乙</option></select></label>
   <button v-if="st.mode==='CHECKING'" data-testid="request" :disabled="busy||!st.eligible||dirty" @click="act('REQUEST')">申请限量开录</button>
   <button v-if="st.mode==='PENDING'" class="go" data-testid="approve" :disabled="busy||actor===st.requester" @click="act('APPROVE')">复核并批准</button>
   <button v-if="!['STOPPED','TRAINING'].includes(st.mode)" data-testid="stop" class="bad" :disabled="busy" @click="act('STOP')">暂停新单</button>
  </div>
  <p v-if="verifiedPlan">已核验参数为每小时 {{verifiedPlan.orders_per_hour}} 单、上行 {{verifiedPlan.uplink_mbps}} Mbit/s、可用 {{verifiedPlan.free_gb}} GB、人工每小时 {{verifiedPlan.review_per_hour}} 单。批次限额 {{st.limit||'—'}} 单。</p>
  <p v-if="dirty" class="hold" data-testid="draft">尚有未核验的修改。更改限额请重建批次，更改容量参数请重新检查。</p>
  <p v-if="st.mode==='TRAINING'">当前沿用原有模拟流程。开始演练后，本工位暂停新单，九项通过且两名模拟主管分别确认后才可扫码开录。</p>
  <p v-else-if="st.mode==='PENDING'">请切换到另一位主管复核。批准只对本工位、当前批次有效，最长 15 分钟。</p>
  <p v-else-if="st.mode==='LIMITED'">请前往「工位许可」和「工位作业」继续原流程。开录即占用名额，暂停后仍可完成在途包裹。</p>
  <p v-else-if="st.mode==='CHECKING'">一键检查采用下方的容量参数和正常场景。重建批次会清空本批检查，历史操作仍可导出。</p>
  <p v-else>新单已关闭。在途包裹仍可封存。重新开始需另建批次并重新检查。</p>
  <p role="status" class="notice" v-if="busy||note">{{busy?'正在核对本地记录，请稍候…':note}}</p>
  <div class="cards">
   <button v-for="(name,key) in st.names" :key="key" :data-testid="'item-'+key" :class="{picked:group===testGroup(String(key))}" @click="choose(testGroup(String(key)))">
    <small>{{key}}</small><b>{{name}}</b><span :class="st.checks[key]?.passed?'good':st.checks[key]?'bad':''">{{st.checks[key]?(st.checks[key].passed?(archives.includes(String(key))?'存档通过':'模拟通过'):'需复查'):'未检查'}}</span>
   </button>
  </div>
 </template>
</section>
<section class="pilot" v-if="st">
 <div class="top"><h2>{{groups[group]}}</h2>
  <div class="tools">
   <select aria-label="检查场景" data-testid="scenario" v-model="scenario" :disabled="disabled">
    <option value="NORMAL">正常场景</option><option v-for="(label,id) in scenarios[group]" :key="id" :value="id">{{label}}</option>
   </select>
   <button class="go" :disabled="disabled" data-testid="run-group" @click="act('CHECK',{group,scenario,...(group==='capacity'?{options}:{})})">执行本组检查</button>
  </div>
 </div>
 <p v-if="['PENDING','LIMITED'].includes(st.mode)">检查结果已锁定。如需重测，请先暂停新单。</p>
 <p v-else>从上方选择项目查看同组结果。更换场景后请重新执行检查。</p>
 <div class="inputs" v-if="group==='capacity'">
  <label v-for="(field,k) in fields" :key="k">{{field[0]}}<input type="number" :disabled="disabled" v-model.number="options[k]" :min="field[1]" :max="field[2]" :aria-label="field[0]"><small>{{field[1]}} 至 {{field[2]}}</small></label>
 </div>
 <div v-for="(check,k) in st.checks" :key="k">
  <p v-if="testGroup(String(k))===group">
   <b :class="check.passed?'good':'bad'">{{k}} · {{check.passed?'通过':'需复查'}}</b>
  　{{scenarios[group][check.scenario]||'正常场景'}}　{{new Date(check.time).toLocaleTimeString()}}
  </p>
 </div>
 <template v-if="group==='equipment'">
  <p v-if="!r.equipment">检查双路视频、光照、扫码枪及电子秤。画面与串口数据来自模拟器，实际执行编码、读回和逐帧核对。</p>
  <PilotDevices :result="r.equipment"/>
 </template>
 <template v-if="group==='capacity'">
  <p>使用虚拟时钟推演跨班补传。单张许可不能覆盖一天，正常场景额外模拟了分段授权。参数只在检查时应用。</p>
  <PilotOutage :result="r.capacity"/>
 </template>
 <template v-if="group==='documents'">
  <h3>H04 · 读图与遮罩</h3>
  <p v-if="r.reading">固定模拟答卷答对 {{r.reading.metrics.correct}} / {{r.reading.metrics.n}}，把毛重当净重 {{r.reading.metrics.gross_errors}} 次。遮罩检查{{r.reading.metrics.masked?'通过':'失败'}}。</p>
  <p>下方是单独的本机练习。图片显示五秒，随后在两分钟内填写。当前已答 {{st.reading.n}} 人次，正确 {{st.reading.correct}} 人次。编号仅用于去重，不作真人验收。</p>
  <div class="tools rowline">
   <label>编号 <select v-model.number="participant"><option v-for="n in 10" :key="n" :disabled="used.includes(n)" :value="n">{{n}}</option></select></label>
   <button data-testid="view" :disabled="busy||used.length===10" @click="start">开始五秒读图</button>
  </div>
  <h3>H05 · 内部包与模拟回执</h3>
  <template v-if="r.handoff">
   <p>签名包已核对 {{r.handoff.metrics.verified_files}} 件，收件方 {{r.handoff.metrics.recipient}}，未对外发送。</p>
   <p v-if="r.handoff.passed" class="good">收到 {{r.handoff.metrics.reference}}，补正 {{r.handoff.metrics.correction}}，授权已撤销。</p>
   <p v-else class="bad">{{r.handoff.metrics.needs_reconciliation?'对方可能已经收件，请先人工对账，勿重复提交。':r.handoff.issues.join(' ')}}</p>
  </template>
 </template>
 <template v-if="group==='archive'">
  <p>本页只复核固定验收记录的摘要与关键结果。实际恢复、升级和联合故障由独立测试执行。</p>
  <div v-for="k in archives" :key="k">
   <h3>{{k}} · {{st.names[k]}}</h3>
   <p v-if="r[k]">{{r[k].summary}} {{r[k].issues.join(' ')}}</p>
   <p v-if="k==='H06'&&r[k]?.passed">隔离首单用时 {{r[k].metrics.simulated_rto_seconds}} 秒，核对 {{r[k].metrics.verified_files}} 件，已再次关闭。</p>
  </div>
 </template>
 <template v-for="(res,k) in r" :key="k">
  <details v-if="(group==='archive'&&archives.includes(String(k)))||(group==='documents'&&['reading','handoff'].includes(String(k)))||k===group">
   <summary>{{res.summary}} · 检查明细</summary><pre>{{JSON.stringify(res,null,2)}}</pre>
  </details>
 </template>
</section>
<section v-if="st" class="pilot">
 <div class="top"><h2>最近操作</h2><small>版本 {{st.revision}} · 最多显示八条</small></div>
 <p v-if="!st.recent.length">本工位尚未开始演练。</p>
 <div class="history" v-for="e in st.recent" :key="e.revision">
  <span>{{new Date(e.at).toLocaleTimeString()}}</span><b>{{actions[e.action]}}</b>
  <span>{{e.actor==='lead'?'主管甲':e.actor==='both'?'主管乙':e.actor}}</span><small>#{{e.revision}}</small>
 </div>
</section>
<Teleport to="body">
 <dialog v-if="trial" class="veil" aria-label="读图练习" @vue:mounted="openDialog" @cancel.prevent="cancel">
  <section v-if="visible||!shown" class="picture"><img :src="trial.image" data-testid="picture" alt="本次练习的摘要图" @load="timed" @error="cancel"><button type="button" @click="cancel">取消读图</button></section>
  <section v-else class="pilot">
   <h2>复述刚才看到的内容</h2>
   <form @submit.prevent="submit">
    <label>主要争议<select required data-testid="topic" v-model="answer.topic"><option value="">请选择</option><option value="DAMAGE">破损</option><option value="WEIGHT">重量</option><option value="OTHER">其他</option></select></label>
    <label>差额（克）<input required type="number" min="0" max="99999" data-testid="delta" v-model.number="answer.delta"></label>
    <label>计算依据<select required data-testid="basis" v-model="answer.basis"><option value="">请选择</option><option value="GROSS">毛重</option><option value="NET">净重</option><option value="UNKNOWN">不确定</option></select></label>
    <p v-if="err" role="alert" class="bad">{{err}}</p>
    <div class="tools"><button type="button" @click="cancel">取消</button><button class="go" :disabled="busy" data-testid="submit-trial">提交答案</button></div>
   </form>
  </section>
 </dialog>
</Teleport>
</template>
<style scoped>
.pilot{overflow-wrap:anywhere}
.top,.tools,.switch,.cards button,.history{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.top,.history{justify-content:space-between}
.tools button,.switch button,.pilot input,.pilot select{font:inherit;padding:8px 12px;border-radius:7px;min-width:0;max-width:100%;line-height:1.6}
.pilot input,.pilot select{color:#213f50;border:1px solid #b3c4cc;background:white}
.switch button[aria-pressed=true],.go{background:#126d5f;border-color:#126d5f;color:white}
.switch{gap:6px}
.status,.inputs{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:14px;margin:18px 0 10px}
.status{background:#f0f5f6;border-radius:8px;padding:16px 20px}
.status h2{margin-top:3px;font-size:21px}
.hold{color:#976019}
.good{color:#086756}
.bad{color:#a02e1d}
.rowline{margin-top:16px}
.notice{color:var(--teal);font-weight:600}
.cards{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:9px;margin-top:18px}
.cards button{font-size:14px;gap:9px;text-align:left;padding:13px}
.cards button.picked{border-color:#609f97;background:#f0f8f6}
.cards span{font-size:13px;margin-left:auto}
.history{border-top:1px solid var(--edge);padding:9px 0;font-size:14px;margin-top:5px}
.history b{flex:1}
.inputs input,form select,form input{display:block;width:100%;margin:4px 0}
details{margin-top:14px}
.veil::backdrop{background:#132a3beb}.veil{border:0;background:transparent;color:inherit;padding:6px;overflow:auto;max-width:100%;max-height:100%}
.veil section{max-width:100%;min-width:0}
.picture{padding:0;text-align:center;overflow:hidden}.picture button{margin:5px}
.picture img{display:block;max-width:100%;max-height:85vh;width:auto}
form{margin-top:15px;flex-direction:column}
@media(max-width:960px){.cards{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:680px){.cards{grid-template-columns:1fr}.status,.inputs{grid-template-columns:repeat(2,minmax(0,1fr));padding:10px}.status h2{font-size:18px}.status h2 small{display:block}.tools button,.switch button,.pilot input,.pilot select{font-size:14px;padding:8px 9px}.tools,.top,.history{gap:7px}.cards button{padding:9px}}
</style>
