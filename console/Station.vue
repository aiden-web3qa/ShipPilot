<script setup lang="ts">
import {ref,computed,onMounted,onUnmounted} from 'vue'
import {request,type Site,type Lab,type Status} from './session'
type Tare = {packaging_g:number|null,ice_g:number|null,other_tare_g:number|null}
const items={packaging_g:'包材',ice_g:'冰袋',other_tare_g:'其他辅材'}
const amounts=ref<Tare>({packaging_g:180,ice_g:300,other_tare_g:0})
const slot=ref('B-03'),handoff=ref('H-01'),goods=ref(1800)
type Details = {
  admission?:{mode:string,allowed:boolean,remaining:number}
  started?:string,tail?:string,
  outside?:{slot:string,hand_off_id:string},opened?:string,checked_parts?:{matched:boolean,goods_g:number},
  measured?:Partial<Tare>,
  diagnostics:{issues:string[],last_good:string|null,fallback:string,ports:Record<string,number>,firmware:string},
  ticket:string|null,local:Record<string,string>,station_auth:Record<string,string>,offline:boolean,delay?:number,locked?:string,
  sources?:Record<string,{mg:number|null,source:string,first?:number,last?:number}>,matched?:{candidates:{order_id:string,package_id:string}[]},preview:Record<string,string>,
  pending:{id:string,ticket:string}[],weights:{v:number,net:number|null,old:boolean,ref?:string}[],
  active:null|{session_id:string,state:string,session_version:number,weight_version:number|null,
     locked_g:number|null,net_g:number|null,issues:string[],gaps:string[]}
}
const site=ref<Site>('ST-03'),d=ref<Details>(),st=ref<Status>(),working=ref(false),message=ref(''),err=ref('')
const scan=ref('OUT-0081'),ticket=ref('A-01'),seal=ref('S-001'),confirm=ref(''),unreadable=ref(false)
const active=computed(()=>d.value?.active),recording=computed(()=>active.value?.state==='RECORDING')
const emptyConfirmed=ref(false)
const empty=computed(()=>!!active.value?.locked_g&&Object.values(amounts.value).every(v=>v!==null)
  && Number(amounts.value.packaging_g)+Number(amounts.value.ice_g)+Number(amounts.value.other_tare_g)===active.value.locked_g)
const weight=computed(()=>active.value?.weight_version)
const closed=computed(()=>active.value?.state==='CLOSING')
const admission=computed(()=>d.value?.admission)
const canStart=computed(()=>!admission.value||admission.value.allowed)
const stopReason:Record<string,string>={CHECKING:'等待试点检查',PENDING:'等待另一位主管复核',RIG:'设备联调未通过或授权已失效，请到设备联调核对',SHIFT:'首班值守已停单，请核对告警或交接记录',STOPPED:'新单已暂停',EXHAUSTED:'本批名额已用完',EXPIRED:'批次已过期',CHANGED:'工位配置或身份已变更',UNKNOWN:'无法取得批次状态'}
const stopText=computed(()=>stopReason[admission.value?.mode||'']||'当前不能开录')
const pending=computed(()=>d.value?.pending||[])
const faults=computed(()=>[...(d.value?.diagnostics.issues||[]),...(st.value?.problems?.filter(k=>k==='DISK_LOW')||[]),...(active.value?.gaps||[]),...(active.value?.issues||[])])
const states:Record<string,string>={STARTING:'正在等待主路首帧',CLOSING:'正在封存',RECORDING:'双路录制中'}
const labels:Record<string,string>={CAMERA_ID:'机位身份不明',MISSING_MAIN:'主相机未连接',MISSING_SIDE:'侧相机未连接',SCANNER:'扫码回环失败',DISK_OR_CAMERA:'写盘或试录失败',SCALE_CALIBRATION:'参考件试称失败',RECOVERY_REQUIRED:'上次任务待恢复',SIDE_LOST:'侧路缺失',FIRST_FRAME_TIMEOUT:'主路首帧超时',DISK_LOW:'存储余量不足，暂停接单'}
const path=()=>'/lab/device?station='+site.value
const ctl=(action:string)=>request(path()+'&action='+action+'&sid='+(active.value?.session_id||''),undefined,action==='standard'?amounts.value:{})
let generation=0
async function sync(){
  const seq=++generation
  let device:Details=await request(path())
  if(seq!==generation)return
  const status:Status=device.offline ? await request('/lab/offline?station='+site.value) : await request('/edge/v1/station',device.station_auth)
  if(seq===generation&&device.active?.state==='STARTING') device=await request(path())
  if(seq===generation){
    if(active.value?.session_id!==device.active?.session_id || active.value?.weight_version!==device.active?.weight_version)emptyConfirmed.value=false
    if(device.active?.session_id!==d.value?.active?.session_id && device.active?.weight_version){
      amounts.value={packaging_g:null,ice_g:null,other_tare_g:null,...device.measured}
    }
    d.value=device;st.value=status
    if(device.active?.state==='STARTING')setTimeout(()=>{
       if(seq===generation&&!working.value)sync().catch(e=>err.value=e.message)
    },110)
  }
}
async function task(f:()=>Promise<unknown>){
  if(working.value)return
  ++generation;working.value=true;err.value='';message.value=''
  try{await f();await sync()}catch(e){err.value=(e as Error).message;await sync().catch(()=>{})}
  finally{working.value=false}
}
async function choose(s:Site){
  site.value=s;d.value=undefined;st.value=undefined;scan.value=s==='ST-03'?'OUT-0081':'IN-9016'
  unreadable.value=false;confirm.value=''
}
async function issue(){
  const lab=await request('/lab/state') as Lab
  await request('/v1/shifts',lab.auth[site.value],lab.shift[site.value])
}
async function submit(){
  if(!canStart.value)throw Error(stopText.value)
  const r=await request('/edge/v1/scans',d.value!.local,{command_id:crypto.randomUUID(),station_version:st.value!.station_version,shift_ticket_id:d.value!.ticket,
     scan_value:unreadable.value?null:scan.value,source:unreadable.value?'MANUAL':'GUN',purpose:site.value==='ST-03'?'SHIPMENT':'RETURN',local_ticket_id:ticket.value,
     unreadable_reason:unreadable.value?'模拟面单破损':null})
  message.value=({WAITING:'异码已登记，等待核对实物',DUPLICATE:'相同条码，继续原单',STARTING:'扫码已登记'} as Record<string,string>)[r.outcome]
}
async function accept(id:string){
  await request('/edge/v1/scans/'+id+'/accept',d.value!.local,{command_id:crypto.randomUUID(),station_version:st.value!.station_version,
     shift_ticket_id:d.value!.ticket,confirmed_ticket:confirm.value})
  confirm.value=''
}
async function mark(action:string){
  await request(path()+'&action='+action+'&sid='+active.value!.session_id,undefined,{slot:slot.value,hand_off_id:handoff.value,goods_g:goods.value})
}
async function command(action:string,extras:object){
  const sid=active.value!.session_id
  await request('/edge/v1/sessions/'+active.value!.session_id+'/commands',d.value!.local,
    {command_id:crypto.randomUUID(),session_version:active.value!.session_version,controller_epoch:st.value!.controller_epoch,shift_ticket_id:d.value!.ticket,action,...extras})
  if(action==='SEAL'){
    const result=await request('/edge/v1/sessions/'+sid,d.value!.local)
    message.value=result.state==='SEALED'?'本地封存完成，请前往「封存与签收」上传并核验。':'封存未完成，请保留实物并检查故障。'
  }
}
async function tare(ice:number|null){
  const fields={...amounts.value,ice_g:ice}
  let ref:string=crypto.randomUUID()
  if(empty.value){
    if(!emptyConfirmed.value)throw Error('净重为零。请核查实物并确认空箱。')
    ref=(await request(path()+'&action=confirm_empty&sid='+active.value!.session_id,undefined,
      {...fields,weight_version:weight.value})).tare_record_id
  }
  return command('SET_TARE',{...fields,tare_record_id:ref})
}
const fmt=(n:number|null)=>n===null?'—':n.toLocaleString('en-US')+' g'
const stamp=ref(Date.now())
const elapsed=computed(()=>Math.max(0,Math.floor((stamp.value-Date.parse(d.value?.started||""))/1000))||0)
let gun:string|null=null
function scanKey(e:KeyboardEvent){
 if(e.key==='F9'){e.preventDefault();gun='';return}
 if(gun===null)return
 e.preventDefault();e.stopPropagation()
 if(e.key==='Enter'){
  const value=gun.trim();gun=null
  if(value&&canStart.value&&!working.value&&!closed.value&&['READY','BUSY'].includes(st.value?.state||'')){
    scan.value=value;unreadable.value=false;void task(submit)
  }else err.value='扫码暂未受理，请保留实物并核对工位。'
 }else if(e.key==='Escape'||gun.length>256)gun=null
 else if(e.key.length===1)gun+=e.key
}
let polling=false
const ticker=setInterval(async()=>{
 stamp.value=Date.now()
 if(polling||working.value||(!active.value&&!admission.value))return
 polling=true
 const siteAtStart=site.value
 try{await sync()}catch(e){
  if(siteAtStart===site.value&&!working.value){
   if(d.value?.admission)d.value.admission={allowed:false,remaining:0,mode:'UNKNOWN'}
   err.value=(e as Error).message
  }
 }finally{polling=false}
},900)
onMounted(()=>{window.addEventListener('keydown',scanKey,true);void task(sync)});onUnmounted(()=>{window.removeEventListener('keydown',scanKey,true);++generation;clearInterval(ticker)})
</script>
<template>
<p v-if="err" class="warning" role="alert">{{err}}</p>
<section class="operation">
<div class="line"><h2>工位自检</h2><small>{{site}}　{{st?.online?'已联网':'离线'}}</small></div>
<div class="actions"><button v-for="s in (['ST-03','RC-02'] as Site[])" :key="s" :class="{solid:site===s}" :disabled="working" @click="task(()=>choose(s))">{{s==='ST-03'?'打包台':'收货台'}}</button>
<button :disabled="working||!!active||d?.offline" @click="task(issue)">领取班次许可</button>
<button :disabled="working||!!active" @click="task(()=>ctl('check'))">重新自检</button>
<button :disabled="working" @click="task(()=>ctl(d?.offline?'online':'offline'))">{{d?.offline?'联网复查':'离线演练'}}</button></div>
<template v-if="d&&st">
<div v-if="active" class="notice" style="position:sticky;top:4px;z-index:2;overflow-wrap:anywhere">尾号 {{d.tail||'不可读'}}　{{states[active.state]||active.state}}　{{elapsed}} 秒　待传 {{st.backlog}}<br>主路 {{d.preview.top?'有画面':'待核实'}}　侧路 {{d.preview.side?'有画面':'待核实'}}　{{active.locked_g===null?'示值待稳':'已锁定 '+active.locked_g+' g'}}</div>
<p v-if="faults.length" class="warning">保留实物，{{faults.map(k=>labels[k]||k).join('、')}}。备用台 {{d.diagnostics.fallback}}。</p>
<p v-else-if="!canStart" class="warning" data-testid="pilot-block">{{stopText}}。{{active?'请先完成在途包裹的封存。':admission?.mode==='SHIFT'||admission?.mode==='RIG'?'':'请到「试点演练」核对状态。'}}</p>
<p v-else>{{st.state==='UNREADY'?'先领取本班许可':(active?'工位占用中':'设备就绪，可以扫码')}}　·　待传 {{st.backlog}}　·　控制世代 {{st.controller_epoch}}</p>
<p v-if="admission?.mode==='LIMITED' && canStart" class="notice">本批还可开录 {{admission.remaining}} 单。新单受班次许可和限量批次共同约束。</p>
<details><summary>自检明细与故障演练</summary>
<p>{{d.diagnostics.firmware}}　主路接口 {{d.diagnostics.ports.top}}　侧路接口 {{d.diagnostics.ports.side}}<br>上次通过 {{d.diagnostics.last_good||'无'}}</p>
<div class="actions"><button :disabled="!!active||working" @click="task(()=>ctl('main'))">屏蔽主路</button><button :disabled="!!active||working" @click="task(()=>ctl('disk'))">模拟写盘失败</button><button :disabled="working" @click="task(async()=>{message='本机报修记录 '+(await ctl('report')).id})">登记报修</button></div></details>
<form class="scan" @submit.prevent="task(submit)">
<label>实物交接号<input v-model="ticket" required maxlength="80"></label>
<label>扫码值<input v-model="scan" :disabled="unreadable" required maxlength="128"></label>
<button class="solid" :disabled="working||!canStart||!['READY','BUSY'].includes(st.state)||closed">{{active?'登记扫码':'扫码开录'}}</button>
</form>
<label v-if="site==='RC-02'"><input type="checkbox" v-model="unreadable">退件面单破损，无可读条码</label>
<p v-if="message" class="notice" role="status">{{message}}</p>
<div v-if="pending.length"><h3>等待手动接单 · {{pending.length}}</h3>
<p>请对照实物，输入交接号再确认。等待中的条码不会自动开录。</p>
<input v-model="confirm" placeholder="实物交接号" aria-label="核实实物交接号">
<div v-for="r in pending" :key="r.id" class="line row"><code>{{r.ticket}}</code><button :disabled="working||!canStart||!!active||confirm!==r.ticket||st.state!=='READY'" @click="task(()=>accept(r.id))">确认接单</button></div></div>
</template>
</section>
<section v-if="active&&d">
<div class="line"><h2>{{faults.length?'录制异常':states[active.state]}}</h2><small v-if="d.delay!=null">首帧 {{d.delay}} ms</small></div>
<p>{{d.matched?.candidates.length===1?'关联候选 '+d.matched.candidates[0].order_id+' / '+d.matched.candidates[0].package_id:'待对单，请保留实物'}}　·　会话 {{active.session_id.slice(0,8)}}</p>
<p>模拟机位时钟，帧时间估计误差 ±100 ms。现场同步精度待实测。</p>
<div class="cams"><div v-for="view in ['top','side']" :key="view"><img v-if="d.preview[view]" :src="d.preview[view]" :alt="view"><div v-else>{{closed?'临时录像已关闭':'正在等帧'}}</div><small>{{view==='top'?'主路 · 俯视':'侧路 · 封签'}}</small></div></div>
<div class="mass"><div>整箱毛重<strong>{{fmt(active.locked_g)}}</strong></div><div>净重<strong>{{weight && active.net_g===null?'净重待确认':fmt(active.net_g)}}</strong></div><div>重量版本<strong>{{weight||'待重称'}}</strong></div></div>
<p v-if="d.locked&&weight">锁定于 {{d.locked}}　·　已清除硬件去皮</p>
<div v-if="d.sources" class="facts">
  <div v-for="(name,k) in {packaging_g:'包材',ice_g:'冰袋',other_tare_g:'其他辅材'}" :key="k">
    <small>{{name}}</small>
    <p>{{d.sources[k].source==='MEASURED'?d.sources[k].mg! /1000+' g · 实称':(d.sources[k].mg===0?'0 g · 确认未放':'未知')}}</p>
    <small v-if="d.sources[k].first">读数 {{d.sources[k].first}} 至 {{d.sources[k].last}}</small>
  </div>
</div>
<template v-if="recording">
<div v-if="site==='RC-02'" class="panel">
<h3>退件拆前留证</h3>
<p>请依次展示未拆外箱、面单、封签和四周外观。先记库位，称整箱后再开箱。只封存外箱时保留拆箱缺项。</p>
<div class="actions" v-if="!d.outside"><label>库位<input v-model="slot" size="6"></label><label>交接批次<input v-model="handoff" size="7"></label>
<button :disabled="working||!slot||!handoff" @click="task(()=>mark('outside'))">登记拆前外箱</button></div>
<template v-else>
<p>已记库位 {{d.outside.slot}}　批次 {{d.outside.hand_off_id}}，本地保管记录已保存。</p>
<button v-if="!d.opened" :disabled="working||!weight" @click="task(()=>mark('unpack'))">记录开箱</button>
<template v-else>
<p>已记录开箱。请记录分项并复称商品。</p>
<div class="actions" v-if="!d.checked_parts"><label>商品复称 / g<input v-model.number="goods" type="number" min="0" max="30000"></label>
<button :disabled="working||!d.weights[0]?.ref" @click="task(()=>mark('components'))">保存复称结果</button></div>
<p v-else>{{d.checked_parts.matched?'复称一致':'复称有差异，需复核'}}　{{d.checked_parts.goods_g}} g</p>
</template></template></div>
<p>回放前填写分项，模拟秤逐项称量后回零，再称整箱。实称使用 20 至 30,000 的整数克，未放记 0，未知留空。锁定后如需新的实称值，请先重新称量。</p>
<div class="facts"><div v-for="(name,k) in items" :key="k">
<label>{{name}} / g</label>
<input type="number" min="0" max="30000" step="1" :aria-label="name+'模拟克数'" placeholder="未知" :value="amounts[k]??''" @input="e=>{emptyConfirmed=false;const v=(e.target as HTMLInputElement).value;amounts[k]=v===''?null:Number(v)}">
</div></div>
<div class="actions">
<label v-if="empty&&active.net_g!==0"><input type="checkbox" v-model="emptyConfirmed">已核对实物为空箱</label>
<p v-if="active.net_g===0" class="notice">空箱已确认，留待人工复核。</p>
<button class="solid" :disabled="working||!!weight" @click="task(()=>ctl('standard'))">回放称量</button>
<button :disabled="working||!weight" @click="task(()=>tare(amounts.ice_g))">记录分项</button>
<button :disabled="working||!weight" @click="task(()=>{amounts.ice_g=null;return tare(null)})">冰袋未知</button>
<button :disabled="working||!weight" @click="task(()=>{amounts.ice_g=0;return tare(0)})">确认未放冰袋</button>
<button :disabled="working||!weight" @click="task(()=>ctl('drift'))">模拟连续偏移</button>
<button :disabled="working" @click="task(()=>command('REWEIGH',{reason:'实物复称'}))">重新称量</button></div>
<form @submit.prevent="task(()=>command('SEAL',{weight_version:weight,seal_ref:seal}))"><input v-model="seal" required aria-label="封签编号"><button class="solid" :disabled="working||!weight||!d.weights[0]?.ref||faults.length>0">封箱</button><button type="button" :disabled="working" @click="task(()=>command('ABORT',{reason:'停止模拟'}))">中止录制</button></form>
</template>
<p v-if="closed">正在检查文件并封存，请保留实物。</p>
<details v-if="d.weights.length"><summary>历史重量与分项记录</summary>
<p v-for="r in d.weights" :key="r.v">版本 {{r.v}}　{{r.old?'已失效':'当前'}}　净重 {{r.net==null?'未知':r.net/1000+' g'}}　{{r.ref?.slice(0,8)}}</p></details>
</section>
</template>
<style scoped>
.scan label{flex:1;min-width:118px;display:grid;font-size:13px;color:var(--sub)}
.scan{align-items:end}.scan input{width:100%}
.cams{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px;margin:16px 0}
.cams>div{background:#162f41;text-align:center;padding-bottom:6px;color:white;border-radius:9px;overflow:hidden}
.cams img{width:100%;display:block;margin-bottom:4px}.cams small{color:#e1eafa}
.mass{display:flex;flex-wrap:wrap;gap:16px;background:#f2f6f8;padding:14px;border-radius:8px}
.mass>div{flex:1;font-size:13px;color:#526573}.mass strong{display:block;color:#142f40;font-size:19px;white-space:nowrap}
.operation p{overflow-wrap:anywhere}
.facts{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;padding:12px 0;border-block:1px solid #e2e9ee;margin-top:12px}
.facts input{width:100%;margin-top:5px;padding:7px} .facts label{font-size:13px}.facts p{margin:1px 0;color:#253b48}
.facts small{font-size:12px;font-weight:500}
</style>
