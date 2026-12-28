<script setup lang="ts">
import {computed,ref,onMounted,onUnmounted} from 'vue'
import {request,type Lab,type Site,type Status} from './session'
import {pollingAllowed,secure} from './identity'
import {trialNotice,type Lane,type TrialState} from './trial'
import {floorCase,floorError,grams,localTime,meaning,type ReturnDesk} from './floor'

const props=defineProps<{station:Site,focusId?:string,trial?:boolean}>()
const emit=defineEmits<{(event:'archive',ticket:string):void}>()
const back=props.station==='RC-02'
const parts={packaging_g:'包材',ice_g:'冰袋',other_tare_g:'其他辅材'}
type Tare=Record<keyof typeof parts,number|null>
type Head={order_id:string,package_id:string,return_id?:string}
type Device={busy?:boolean,supervisor_ready?:boolean,
 admission:{mode:string,allowed:boolean,remaining:number},offline:boolean,ticket:string|null,local:Record<string,string>,station_auth:Record<string,string>,
 diagnostics:{issues:string[],fallback:string,last_good:string|null},tail?:string,active_ticket?:string,started?:string,delay?:number,
 active:null|{state:string,session_id:string,session_version:number,locked_g:number|null,reading_g:number|null,
  net_g:number|null,weight_version:number|null,issues:string[],gaps:string[],views:{camera_id:string,writing:boolean}[]},
 preview:Record<string,string>,pending:{id:string,ticket:string}[],matched?:{candidates:Head[],truncated:boolean},
 measured?:Partial<Tare>,weights:{v:number,net:number|null,old:boolean,ref?:string}[],
 outside?:{slot:string,hand_off_id:string},opened?:string,checked_parts?:{matched:boolean,goods_g:number,weight_version:number}
}
const device=ref<Device>(),status=ref<Status&{active_session_id:string|null}>()
const active=computed(()=>device.value?.active),rec=computed(()=>active.value?.state==='RECORDING')
const lock=computed(()=>active.value?.weight_version)
const entered=computed(()=>!!lock.value&&!!device.value?.weights[0]?.ref)
const gotCheck=computed(()=>device.value?.checked_parts?.weight_version===lock.value&&!!lock.value)
const pending=computed(()=>device.value?.pending||[])
const single=computed(()=>device.value?.matched?.candidates.length===1&&!device.value?.matched?.truncated?device.value.matched.candidates[0]:undefined)
const faults=computed(()=>[...new Set([...(device.value?.diagnostics.issues||[]),...(status.value?.problems||[]).filter(x=>x!=='SHIFT_REQUIRED'),...(active.value?.issues||[]),...(active.value?.gaps||[])])])
const stops:Record<string,string>={SHIFT:'值守暂停，请联系主管核对交接与告警',RIG:'设备联调尚未通过或许可已过期',CHECKING:'等待试点检查',PENDING:'等待主管复核',STOPPED:'新单已暂停',LIMITED:'本批名额已用完',EXPIRED:'批次已过期',CHANGED:'工位身份或配置已变更'}
const scan=ref(back?'IN-9016':'OUT-0081'),unreadable=ref(false),confirm=ref(''),advice=ref(''),err=ref(''),syncErr=ref(''),busy=ref(false)
const makeId=()=>crypto.randomUUID().slice(0,8).toUpperCase()
const ticket=ref((back?'IN-':'OUT-')+makeId()),seal=ref('S-'+makeId()),slot=ref('B-03'),batch=ref('H-01'),goods=ref<number|''>(1800)
const reason=ref(''),emptyOK=ref(false),allowMissing=ref(false),lastTicket=ref(''),time=ref(Date.now()),caseHint=ref<ReturnDesk>(),hintError=ref('')
const defaultAmounts=():Tare=>({packaging_g:180,ice_g:300,other_tare_g:0})
const amounts=ref<Tare>(defaultAmounts())
const sum=computed(()=>Object.values(amounts.value).reduce<number>((total,v)=>total+(v||0),0))
const unknown=computed(()=>Object.values(amounts.value).includes(null))
const empty=computed(()=>!!lock.value&&!unknown.value&&sum.value===active.value?.locked_g)
const invalid=computed(()=>Object.values(amounts.value).some(v=>v!=null&&v!==0&&(!Number.isInteger(v)||v<20||v>30000)))
const valid=computed(()=>!!status.value?.expires_at&&Date.parse(status.value.expires_at)>time.value&&!!device.value?.ticket)
const lane=ref<Lane>(),laneError=ref(false)
const trialReady=computed(()=>!props.trial||!!lane.value?.allowed&&!laneError.value)
const ready=computed(()=>trialReady.value&&!!device.value?.admission.allowed&&!device.value?.busy&&valid.value&&!syncErr.value&&!faults.value.length&&
 ['READY','BUSY'].includes(status.value?.state||'')&&active.value?.state!=='CLOSING')
const stopText=computed(()=>stops[device.value?.admission.mode||'']||'暂不可开录，请核对工位')
const dual=computed(()=>rec.value&&active.value?.views.length===2&&active.value.views.every(x=>x.writing))
const elapsed=computed(()=>Math.max(0,Math.floor((time.value-Date.parse(device.value?.started||''))/1000))||0)
const canSeal=computed(()=>!syncErr.value&&entered.value&&!!dual.value&&!faults.value.length&&!!seal.value.trim()&&
 (!back||!!device.value?.opened&&(gotCheck.value||active.value?.net_g==null&&allowMissing.value)))
const steps=computed(()=>back?['收件','拆前外箱','称毛重','开箱','分项','复称','封存']:['扫码','称毛重','分项去皮','封存'])
const step=computed(()=>{
 if(!active.value)return lastTicket.value?steps.value.length:0
 if(back)return !device.value?.outside?1:!lock.value?2:!device.value.opened?3:!entered.value?4:!gotCheck.value&&!allowMissing.value?5:6
 return !lock.value?1:!entered.value?2:3
})
const path='/lab/device?station='+props.station
let revision=0,disposed=false,reading=false
const awaitingSeal=ref<{id:string,ticket:string}>()
const codeOk=(value:string)=>/^[A-Za-z0-9._:+/=\-]{1,128}$/.test(value)
const scanValid=computed(()=>unreadable.value||codeOk(scan.value.trim()))
const nextTicket=()=>(back?'IN-':'OUT-')+makeId()
let nextLane=0
const canRefresh=()=>!disposed&&(!secure.value||pollingAllowed())
async function refreshLane(){
 if(!props.trial||!canRefresh())return
 try{
   const view:TrialState=await request('/trial/state')
   if(disposed)return
   lane.value=view.lanes[props.station]
   if(lane.value?.controlled)unreadable.value=false
   laneError.value=!lane.value
 }catch{if(!disposed)laneError.value=true}
 nextLane=Date.now()+(lane.value?.controlled||laneError.value?5000:15000)
}
async function sync(){
 if(!canRefresh())return
 const token=++revision
 const d:Device=await request(path)
 if(!canRefresh()||token!==revision)return
 const st=await (d.offline?request('/lab/offline?station='+props.station):request('/edge/v1/station',d.station_auth))
 if(!canRefresh()||token!==revision)return
 if((d.active?.session_id||null)!==(st.active_session_id||null)){
  syncErr.value='工位状态已变化，正在核对当前实物。';return
 }
 const a=d.active
 const changed=active.value?.session_id!==a?.session_id
 if(changed){
  allowMissing.value=false;emptyOK.value=false;reason.value=''
  seal.value='S-'+makeId();goods.value=1800
  if(a)lastTicket.value=''
  if(!a){
   amounts.value=defaultAmounts()
   scan.value='';unreadable.value=false
   slot.value='B-03';batch.value='H-01'
  }
 }
 if(d.active_ticket===ticket.value.trim()||d.pending.some(p=>p.ticket===ticket.value.trim())){
   // A lost scan response can still leave a committed ticket on this station.
   ticket.value=nextTicket()
 }
 if(a?.weight_version&&(changed||lock.value!==a.weight_version)){
  const old=amounts.value
  const next:Tare={packaging_g:null,ice_g:null,other_tare_g:null,...d.measured}
  // Measured fields omit zeroes until the operator explicitly confirms absence.
  if(!changed&&!lock.value)for(const k of Object.keys(parts) as (keyof Tare)[]){
   if(next[k]==null&&old[k]===0)next[k]=0
  }
  amounts.value=next
 }
 if(lock.value!==a?.weight_version){allowMissing.value=false;emptyOK.value=false}
 device.value=d;status.value=st;syncErr.value=''
 if(awaitingSeal.value)await reconcileSeal(token,d)
}
async function reconcileSeal(token:number,d:Device){
 const expected=awaitingSeal.value
 if(!expected)return
 const result=await request('/edge/v1/sessions/'+expected.id,d.local)
 if(!canRefresh()||revision!==token||awaitingSeal.value!==expected)return
 if(result.state==='CLOSING')return
 awaitingSeal.value=undefined
 if(result.state==='SEALED'){
  lastTicket.value=expected.ticket
  err.value=''
  advice.value='已按原录制记录查回本地封存。请核验签收，核验前保留原件。'
 }else if(result.state==='RECORDING'){
  err.value='原记录仍在录制，请核对交接号和封签后再操作。'
 }else err.value='未查到有效封存，请核对原交接号并联系主管。'
}
async function refresh(){
 try{await sync();if(!disposed&&Date.now()>=nextLane)await refreshLane()}catch(e){if(!disposed)syncErr.value=floorError(e)}
}
async function run(action:()=>Promise<void>){
 if(busy.value||disposed||awaitingSeal.value)return
 busy.value=true;++revision;err.value='';advice.value=''
 try{await action()}catch(e){err.value=floorError(e)}
 finally{if(!disposed){nextLane=0;await refresh()}busy.value=false}
}
async function issue(){
 const lab:Lab=await request('/lab/state')
 await request('/v1/shifts',lab.auth[props.station],lab.shift[props.station])
 advice.value='已领取本班许可。请核对工位和面单。'
}
async function seed(){
 const lab:Lab=await request('/lab/state')
 const result=await request('/v1/orders/events',lab.auth.source,lab.sample)
 scan.value='OUT-0081';advice.value='模拟订单 O-2601 已核对，来源版本 '+result.source_version+'。请扫 OUT-0081。'
}
function checked(){
 if(!ready.value||disposed)throw Error('工位尚未就绪，请保留实物。')
 return {command_id:crypto.randomUUID(),station_version:status.value!.station_version,shift_ticket_id:device.value!.ticket}
}
async function start(){
 const id=ticket.value.trim()
 const value=unreadable.value?null:scan.value.trim()
 if(!id||!scanValid.value||active.value&&id===device.value?.active_ticket||pending.value.some(p=>p.ticket===id))throw Error('请核对条码，并为下一件实物使用新的交接号。')
 const r=await request('/edge/v1/scans',device.value!.local,{...checked(),scan_value:value,source:unreadable.value?'MANUAL':'GUN',
  purpose:back?'RETURN':'SHIPMENT',local_ticket_id:id,unreadable_reason:unreadable.value?'面单破损，现场无可读条码':null})
 advice.value=({WAITING:'已登记异码。请完成当前包裹，再核实交接号接单。',DUPLICATE:'检测到相同条码，继续当前录制。',STARTING:'已收码，请等待主路首帧。'} as Record<string,string>)[r.outcome]
 if(r.outcome!=='DUPLICATE')ticket.value=nextTicket()
 unreadable.value=false
}
async function accept(id:string){
 await request('/edge/v1/scans/'+id+'/accept',device.value!.local,{...checked(),confirmed_ticket:confirm.value.trim()})
 confirm.value=''
}
async function control(action:string,body:object={}){
 const r=await request(path+'&action='+action+'&sid='+(active.value?.session_id||''),undefined,body)
 if(action==='report')advice.value='报修已登记，编号 '+r.id
}
async function command(action:string,extra:object){
 const a=active.value!,d=device.value!
 const url='/edge/v1/sessions/'+a.session_id
 if(action==='SEAL'){
  if(!canSeal.value)return
  awaitingSeal.value={id:a.session_id,ticket:d.active_ticket||''}
 }
 await request(url+'/commands',d.local,{command_id:crypto.randomUUID(),session_version:a.session_version,
  controller_epoch:status.value!.controller_epoch,shift_ticket_id:d.ticket,action,...extra})
 if(action==='SEAL'){
  const result=await request(url,d.local)
  if(result.state==='SEALED'){
   awaitingSeal.value=undefined
   lastTicket.value=d.active_ticket||'';advice.value='本地已封存。核验签收前请保留原件。'
  }
 }else if(action==='ABORT')advice.value='已中止录制，原因已记录。请单独保管实物并安排补录。'
}
async function tare(){
 const a=active.value!,fields={...amounts.value}
 let id:string=crypto.randomUUID()
 if(empty.value){
  if(!emptyOK.value)throw Error('请核对空箱。')
  id=(await request(path+'&action=confirm_empty&sid='+a.session_id,undefined,{...fields,weight_version:a.weight_version})).tare_record_id
  if(disposed||a.session_id!==active.value?.session_id)return
 }
 await command('SET_TARE',{...fields,tare_record_id:id})
}
let gun:string|null=null
let gunAt=0,gunJob:string|undefined
function cancelScan(){gun=null}
function keydown(e:KeyboardEvent){
 if(document.hidden||document.querySelector('dialog[open]')){gun=null;return}
 if(e.key==='F9'){
  e.preventDefault();e.stopPropagation()
  if(!e.repeat){gun='';gunAt=Date.now();gunJob=active.value?.session_id}
  return
 }
 if(gun===null)return
 e.preventDefault();e.stopPropagation()
 if(e.key==='Escape'){gun=null;err.value='扫码已取消，请按 F9 重新扫码。';return}
 if(e.key==='Shift')return
 // Consume invalid frames through Enter. A trailing Enter must never submit the focused form.
 if(Date.now()-gunAt>3000||gunJob!==active.value?.session_id||e.isComposing||e.ctrlKey||e.metaKey||e.altKey)gun='!'
 gunAt=Date.now()
 if(e.key==='Enter'){
  const value=gun;gun=null
  if(!codeOk(value)||!ready.value||busy.value||awaitingSeal.value){err.value='工位未就绪或条码不完整，请保留实物并按 F9 重扫。';return}
  scan.value=value;unreadable.value=false;void run(start)
 }else if(e.key.length===1&&gun.length<128)gun+=e.key
 else gun='!'
}
const poll=setInterval(async()=>{
 time.value=Date.now()
 if(disposed||busy.value||reading||document.hidden)return
 reading=true
 try{await refresh()}finally{reading=false}
},900)
onMounted(()=>{
 window.addEventListener('keydown',keydown,true)
 window.addEventListener('blur',cancelScan)
 document.addEventListener('visibilitychange',cancelScan)
 void refresh()
 if(back&&props.focusId)void floorCase(props.focusId).then(row=>{caseHint.value=row}).catch(e=>{hintError.value=floorError(e)})
})
onUnmounted(()=>{
 disposed=true;++revision;clearInterval(poll)
 window.removeEventListener('keydown',keydown,true)
 window.removeEventListener('blur',cancelScan)
 document.removeEventListener('visibilitychange',cancelScan)
})
</script>
<template>
<div class="flow" data-testid="floor-capture">
 <div class="strip spread">
  <div class="flexline">
   <b class="code">{{station}}</b>
   <span class="dot" :class="{amber:!ready}"></span>
   <b data-testid="floor-state">{{syncErr?'等待刷新':!status?'核对中':active?active.state==='STARTING'?'等待主路首帧':rec?dual?'双路录制中':'核对机位':'正在封存':faults.length?'请检查设备':!trialReady?'试点待确认':!device?.admission.allowed?'暂停接单':!valid?'待领班次许可':'可以扫码'}}</b>
   <span v-if="status">{{status.online?'已联网':'离线'}} · 待传 {{status.backlog}}</span>
  </div>
  <span v-if="device?.admission.mode==='LIMITED'">本批还可开录 {{device.admission.remaining}} 单</span>
  <span v-if="valid">许可至 {{localTime(status!.expires_at!)}}</span>
  <button v-if="device&&!active&&(!valid||lane?.controlled&&trialReady)" data-testid="floor-issue" class="solid" :disabled="busy||device.offline||device.busy||!trialReady" @click="run(issue)">{{valid?'重新领取本班许可':'领取班次许可'}}</button>
 </div>
 <div v-if="trial&&(laneError||lane?.controlled)" data-testid="floor-trial" :class="trialReady?'notice':'warning'" class="spread">
  <div v-if="laneError">班次状态暂不可用。请刷新后再接单。</div>
  <div v-else-if="lane">
   <b>试点工位</b>　{{lane.allowed?'请核对本批订单，还可开录 '+lane.remaining+' 单。':trialNotice(lane.code)}}
   {{active?'在录作业可继续收尾。':'请在「我的班次」中查看排班。'}}
  </div>
  <button :disabled="busy" @click="refreshLane">刷新班次</button>
 </div>
 <div v-if="syncErr" role="alert" class="warning spread">{{syncErr}}<button :disabled="busy" @click="refresh">刷新工位</button></div>
 <p v-if="awaitingSeal" data-testid="floor-confirming" class="warning" role="status">正在查回 {{awaitingSeal.ticket}} 的封存状态。请保留实物，不要重复封存或开录下一件。</p>
 <p v-else-if="err" class="warning" role="alert">{{err}}</p>
 <p v-if="back&&device?.supervisor_ready===false" class="warning" role="status">暂时没有可接收异常待办的主管。请联系管理员确认主管账号已启用并完成首次改密。已封存的退件请保留在本机，待主管就绪后再上传。</p>
 <p v-if="device?.busy" class="warning">工位正在使用。请原操作员完成作业，或联系主管登记异常交接。</p>
 <p v-if="faults.length" class="warning">请保留实物，{{faults.map(meaning).join('、')}}。备用台 {{device?.diagnostics.fallback}}。</p>
 <p v-if="device&&!device.admission.allowed" class="warning">{{stopText}}。{{active?'请完成在途包裹。':'请联系主管核实后再开录。'}}</p>
 <p v-if="device?.offline" class="warning">离线期间按本班许可录制，归属与签收需联网复查。</p>
 <p v-if="caseHint" class="note-box">交接目标 {{caseHint.order_id}} · 退件号尾号 {{caseHint.tails.join(' / ')||'未知'}}。请扫描实物单号，核对关联候选。</p>
 <p v-else-if="hintError" class="warning">{{hintError}}</p>
 <div v-if="lastTicket||advice&&(!active||!advice.includes('等待主路首帧'))" class="notice spread" role="status">
  <div><b v-if="lastTicket">{{lastTicket}}　</b>{{advice}}</div>
  <button v-if="lastTicket" data-testid="floor-open-archive" class="solid" @click="emit('archive',lastTicket)">去核验签收</button>
 </div>
 <div v-if="device&&status" class="station-grid" :inert="!!awaitingSeal">
  <div class="flow">
   <section v-if="!active" class="flow">
    <div class="spread">
     <h2>{{back?'扫描退件面单':'扫描发货面单'}}</h2>
     <button v-if="!back" data-testid="floor-seed" class="quiet-link" :disabled="busy||device.offline" @click="run(seed)">载入模拟订单 O-2601</button>
    </div>
    <form class="flow" @submit.prevent="run(start)">
     <label class="field">实物交接号<input v-model="ticket" :disabled="busy" maxlength="80" required></label>
     <label class="field scan-entry">{{back?'退件号':'发货单号'}}
      <span class="scan-box"><svg viewBox="0 0 38 32" aria-hidden="true"><path d="M1 8V1h7m22 0h7v7M1 24v7h7m22 0h7v-7" fill="none" stroke="currentColor" stroke-width="2"/><path d="M6 7v18m6-18v18m3-18v18m7-18v18m5-18v18m5-18v18" stroke="currentColor" stroke-width="2"/><path d="M9 7v18m10-18v18m10-18v18" stroke="currentColor"/></svg>
       <input v-model="scan" data-testid="floor-scan" :disabled="busy||unreadable" maxlength="128" autocomplete="off" required>
      </span>
     </label>
     <label v-if="back&&!lane?.controlled"><input type="checkbox" v-model="unreadable" :disabled="busy">面单破损，无号收件，交风控认领</label>
     <p v-if="scan.trim()&&!scanValid" class="warning" role="alert">条码包含无效字符。请切换至英文输入法并重扫。</p>
     <button data-testid="floor-start" :disabled="busy||!ready||!ticket.trim()||!scanValid" class="solid start">{{unreadable?'无号件开录':'扫码开录'}}</button>
    </form>
    <p v-if="lane?.controlled">仅接收本班白名单内能唯一匹配的面单。无号或错绑包裹请保留实物并通知主管。</p>
    <p v-else-if="!valid">请先领取本班许可。{{back?'新退件先由售后受理，已到货的无号件可以登记保管。':'首次演练请载入模拟订单，再扫对应面单。'}}</p>
    <p v-else>扫码枪模拟支持 F9、条码、回车。看到收码提示后，请等待主路出现画面再操作。</p>
   </section>
   <section v-else class="flow">
    <div class="spread"><h2>尾号 {{device.tail||'不可读'}} · {{device.active_ticket}}</h2>
     <small v-if="rec" class="recording">{{elapsed}} 秒 · {{dual?'双路录制中':'机位待核对'}}</small>
    </div>
    <div v-if="single" class="note-box" data-testid="floor-match">
     关联候选　{{single.order_id}} / {{single.package_id}}<p v-if="single.return_id">{{single.return_id}}</p>
     <p v-if="caseHint&&single.return_id!==caseHint.return_id" class="warning">与选择的退件不一致，请立即核对面单和实物。</p>
    </div>
    <p v-else-if="rec" class="warning">未找到唯一候选，材料需交风控认领。请保留交接号和实物。</p>
    <div class="scales">
     <div><span>{{lock?'锁定毛重':'秤当前示值'}}</span><strong data-testid="floor-gross">{{grams(active.locked_g??active.reading_g)}}</strong></div>
     <div><span>商品净重</span><strong data-testid="floor-net">{{entered&&active.net_g==null?'未知':grams(active.net_g)}}</strong></div>
    </div>
    <div v-if="active.state==='STARTING'" class="notice">已收码，等待主路首帧。请勿移动或开箱。</div>
    <p v-if="device.delay!=null&&device.delay>1000" class="warning">首帧延迟 {{device.delay}} ms，超过一秒，请核查录制起点。</p>
    <template v-if="rec">
     <form v-if="back&&!device.outside" class="flow" @submit.prevent="run(()=>control('outside',{slot:slot.trim(),hand_off_id:batch.trim()}))">
      <h3>拆前外箱留证</h3>
      <p>箱体保持未拆状态，向镜头展示面单、封签及四周。</p>
      <div class="pair">
       <label class="field">保管库位<input v-model="slot" :disabled="busy" required></label>
       <label class="field">交接批次<input v-model="batch" :disabled="busy" required></label>
      </div>
      <button data-testid="floor-outside" class="solid" :disabled="busy||!slot.trim()||!batch.trim()||!dual">记录拆前外箱</button>
     </form>
     <template v-else>
      <div v-if="device.outside">库位 {{device.outside.slot}} · {{device.outside.hand_off_id}} · {{device.opened?'已开箱':'尚未开箱'}}</div>
      <template v-if="!entered">
       <h3>{{!lock?'称量模拟参数':'核对分项'}}</h3>
       <div class="amounts">
        <label class="field" v-for="(label,key) in parts" :key="key">{{label}} / g
         <input type="number" :value="amounts[key]??''" min="0" max="30000" step="1" placeholder="未知"
          :disabled="busy||!!lock&&device.measured?.[key]!=null"
          @input="e=>{emptyOK=false;const raw=(e.target as HTMLInputElement).value;amounts[key]=raw===''?null:Number(raw)}">
        </label>
       </div>
       <p v-if="!lock">模拟秤按上述分项回放，再锁定整箱毛重。实称填 20 至 30,000 的整数克，未放填 0，未知留空。{{back?'请保持外箱未拆，开箱后再核对分项。':''}}</p>
       <p v-if="invalid" class="warning" role="alert">请核对克数，实称至少 20 g，未放填 0。</p>
       <button v-if="!lock" data-testid="floor-weigh" class="solid" :disabled="busy||invalid||!dual" @click="run(()=>control('standard',{...amounts}))">{{busy?'等待稳定读数…':'模拟称量并锁定毛重'}}</button>
       <button v-else-if="back&&!device.opened" data-testid="floor-unpack" class="solid" :disabled="busy||!dual" @click="run(()=>control('unpack'))">记录开箱</button>
       <template v-else>
        <p v-if="sum>active.locked_g!" class="warning">分项合计大于毛重，请核实后重称。</p>
        <label v-if="empty"><input type="checkbox" v-model="emptyOK">净重为零，已核对实物为空箱</label>
        <p v-if="unknown" class="warning">有分项未知，无法计算商品净重。确认未放时请填 0。</p>
        <button data-testid="floor-tare" class="solid" :disabled="busy||invalid||sum>active.locked_g!||empty&&!emptyOK" @click="run(tare)">确认分项与净重</button>
       </template>
      </template>
      <template v-else>
       <div class="note-box">
        <b>重量版本 {{lock}}</b>
        <div class="spread"><span v-for="(name,k) in parts" :key="k">{{name}} {{amounts[k]===0?'未放':amounts[k]==null?'未知':grams(amounts[k])}}</span></div>
       </div>
       <p v-if="active.net_g===0" class="warning">空箱已确认，请交人工复核。</p>
       <p v-if="active.net_g==null" class="warning">净重未知，材料将保留缺项。</p>
       <template v-if="back">
        <label v-if="active.net_g==null"><input type="checkbox" v-model="allowMissing">缺少分项，无法复称比对，已安排人工复核</label>
        <div v-else-if="!gotCheck" class="flow">
         <label class="field">商品独立复称 / g<input type="number" v-model.number="goods" :disabled="busy" min="0" max="30000" step="1"></label>
         <button class="solid" data-testid="floor-components" :disabled="busy||goods===''||!Number.isInteger(goods)||goods<0||goods>30000" @click="run(()=>control('components',{goods_g:goods}))">保存商品复称</button>
        </div>
        <p v-else-if="device.checked_parts" :class="device.checked_parts.matched?'notice':'warning'" data-testid="floor-rechecked">
         商品独立复称 {{grams(device.checked_parts.goods_g)}} · {{device.checked_parts.matched?'与净重一致':'与净重不一致，请保留原始读数，交人工复核'}}
        </p>
       </template>
       <form v-if="!back||gotCheck||allowMissing" class="flow" @submit.prevent="run(()=>command('SEAL',{weight_version:lock,seal_ref:seal.trim()}))">
        <label class="field">{{back?'保管封签编号':'封签编号'}}<input v-model="seal" required :disabled="busy" maxlength="80"></label>
        <button data-testid="floor-seal" class="solid start" :disabled="busy||!canSeal">停录并封存</button>
       </form>
      </template>
      <div class="flexline" v-if="lock&&!device.opened">
       <button :disabled="busy" @click="run(()=>command('REWEIGH',{reason:'现场重称'}))">重新称量</button>
       <button :disabled="busy" data-testid="floor-drift" @click="run(()=>control('drift'))">模拟连续偏移</button>
      </div>
      <p v-if="device.weights.length&&!lock" class="warning">原锁定已失效，请重新称量。</p>
     </template>
    </template>
    <p v-if="active.state==='CLOSING'">正在核对文件并封存，请保留实物。</p>
    <details v-else><summary>中止本次录制</summary>
     <label class="field details-fields">中止与交接原因<input v-model="reason" :disabled="busy"></label>
     <button class="bad space" data-testid="floor-abort" :disabled="busy||!reason.trim()" @click="run(()=>command('ABORT',{reason:reason.trim()}))">确认中止录制</button>
    </details>
   </section>
   <section v-if="pending.length" class="flow" data-testid="floor-pending">
    <h2>等待接单 · {{pending.length}}</h2>
    <p>不会自动开录。请核实实物交接号后，逐件接单。</p>
    <label class="field">核实交接号<input v-model="confirm" :disabled="busy" autocomplete="off"></label>
    <div v-for="p in pending" class="spread" :key="p.id"><b class="code">{{p.ticket}}</b><button :disabled="busy||!ready||!!active||p.ticket!==confirm.trim()" @click="run(()=>accept(p.id))">确认接单</button></div>
   </section>
  </div>
  <div class="flow">
   <section class="flow">
    <div class="spread"><h2>机位监看</h2><small>{{active&&device.delay!=null?'首帧 '+device.delay+' ms':'模拟双机位'}}</small></div>
    <div v-if="!active" class="camera idle">
     <svg viewBox="0 0 320 164" fill="none" aria-hidden="true">
      <path d="M16 37V16h21m246 0h21v21M16 127v21h21m246 0h21v-21" stroke="#89b9b7" stroke-width="2"/>
      <g stroke="#89b9b7" stroke-linejoin="round" stroke-width="1.6"><path d="m113 53 47-21 47 21v55l-47 23-47-23z" fill="#214758"/>
      <path d="M113 53l47 23 47-23M160 76v55M132 45l47 22v19l10-5V62l-47-22" />
      <path d="m125 78 24 11v15l-24-11zM130 82v10m4-8v10m3-8v10m5-8v10m3-9v10"/></g>
     </svg>
     <span>等待首帧 · 暂未录制</span>
    </div>
    <template v-else>
     <div class="camera" v-for="view in ['top','side']" :key="view">
      <img v-if="device.preview[view]" :src="device.preview[view]" :alt="view==='top'?'主路俯视预览':'侧路封签预览'">
      <span>{{view==='top'?'主路 · 俯视':'侧路 · 封签'}}　{{device.preview[view]?'模拟画面':'等待画面'}}</span>
     </div>
    </template>
    <ol><li v-for="(title,i) in steps" :key="title" :class="{current:step===i,done:step>i}">{{title}}</li></ol>
   </section>
   <section class="flow">
    <div class="spread"><h2>设备与交接</h2><small>{{faults.length?'需排查':'自检无异常'}}</small></div>
    <button v-if="status.backlog" :disabled="busy" @click="emit('archive','')">查看待传材料 · {{status.backlog}}</button>
    <div class="flexline">
     <button :disabled="busy||!!active" @click="run(()=>control('check'))">重新自检</button>
     <button :disabled="busy" data-testid="floor-network" @click="run(()=>control(device?.offline?'online':'offline'))">{{device.offline?'联网复查':'离线演练'}}</button>
    </div>
    <details><summary>设备异常与报修</summary>
     <div class="flexline details-fields"><button :disabled="busy||!!active" data-testid="floor-main-fail" @click="run(()=>control('main'))">模拟主路断开</button>
     <button :disabled="busy" @click="run(()=>control('report'))">登记报修</button></div>
    </details>
   </section>
  </div>
 </div>
</div>
</template>

<style scoped>
.strip{background:#e7f1ef;padding:11px 17px;border:1px solid #c7dfdb;border-radius:9px;font-size:14px}
.strip .code{font-size:18px;margin-right:4px}
.dot{border-radius:50%;width:9px;height:9px;background:#10725c;box-shadow:0 0 0 4px #10725c18}
.dot.amber{background:#a85913;box-shadow:0 0 0 4px #a8591318}
.station-grid{display:grid;grid-template-columns:minmax(0,1.58fr) minmax(275px,1fr);gap:16px}
.station-grid form,.station-grid p,.station-grid h3{margin:0}
.station-grid .start{min-height:52px;font-size:17px}
.station-grid .scan-box{display:flex;align-items:center;border:2px solid var(--teal);padding:8px 13px;gap:13px;border-radius:7px;color:var(--teal)}
.station-grid .scan-box svg{width:33px;flex-shrink:0}
.station-grid .scan-box input{border:none;background:none;padding:7px 4px;font:600 clamp(20px,2.2vw,30px)/1.25 Consolas,monospace;min-width:0}
.camera{background:var(--ink);color:#e0eeef;border-radius:6px;text-align:center;font-size:13px;overflow:hidden;padding-bottom:10px}
.camera img,.camera svg{width:100%;display:block;margin:0 auto 6px}
.camera svg{max-width:375px;margin:0 auto}
.camera.idle{padding:6px 6px 16px}
.recording{color:#a94324}
.scales,.pair,.amounts{display:grid;gap:12px;grid-template-columns:repeat(2,minmax(0,1fr))}
.amounts{grid-template-columns:repeat(3,minmax(0,1fr))}
.scales{color:#dbefed;background:var(--ink);font-size:13px;border-radius:6px;padding:14px 18px}
.scales strong{display:block;font:600 clamp(20px,2.5vw,33px)/1.45 Consolas,"Microsoft YaHei",monospace;color:white}
.scales>div+div{border-left:1px solid #587182;padding-left:18px}
.scales>div+div strong{color:#92e4ce}
ol{display:flex;gap:7px 13px;flex-wrap:wrap;padding:0;margin:0;color:#607281;font-size:13px;list-style:none}
li{border-top:3px solid #ccd8dc;padding-top:4px}
li.current{color:var(--teal);border-color:var(--teal);font-weight:650}
li.done{border-color:#77b5ab;color:#236258}
@media(max-width:840px){.station-grid{grid-template-columns:minmax(0,1fr)}}
@media(max-width:480px){.strip{padding:10px}.pair,.amounts{grid-template-columns:minmax(0,1fr)}.scales{padding:12px;gap:8px}.scales>div+div{padding-left:8px}.scales strong{font-size:18px}}
</style>
