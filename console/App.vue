<script setup lang="ts">
import {computed,onMounted,onUnmounted,ref} from 'vue'
import {openPilot,request,type Site,type Status,type Lab,type Candidate,type Walk} from './session'
import Pilot from './Pilot.vue'
import Workbench from './Workbench.vue'
import {route,go,restore} from './workbench'
import Shift from './Shift.vue'
import Rig from './Rig.vue'
import Endurance from './Endurance.vue'
import Appeal from './Appeal.vue'
import Station from './Station.vue'
import Delivery from './Delivery.vue'
import Binding from './Binding.vue'
import Unpack from './Unpack.vue'
import Review from './Review.vue'
import Ops from './Ops.vue'
import Assist from './Assist.vue'
import Labels from './Labels.vue'
import Quality from './Quality.vue'
import Shadow from './Shadow.vue'
import TimeProof from './TimeProof.vue'
import Migration from './Migration.vue'
import Returns from './Returns.vue'
const tabs=['订单联调','工位许可','现场走查','基准回放','审计巡检','售后受理','工位作业','封存与签收','认领审批','退件复核','审核与导出','值班台','辅助复核','质检标注','离线对照','影子评估','时间凭证','升级与回退']
const sections=['D06  /  订单与包裹','D04  /  班次管理','D01  /  工位验证','D02  /  静态样例','D05  /  审计链','D07  /  售后申请','D08—D15  /  工位控制','D14—D18  /  证据管理','D19—D20  /  归属与冻结','D21—D24  /  退件处理','D25—D27  /  实时队列','D28—D30  /  运行状态','二期  /  退件辅助','三期  /  质检样本','三期  /  视觉评估','三期  /  风险模型','三期  /  时间核验','三期  /  版本管理','试点准备  /  现场复验','首班值守  /  双工位联调','设备联调  /  接入前验证','连续运行  /  断网与恢复','申诉材料  /  证据与交付']
const titles=['导入订单，定位包裹','检查工位许可','验证拍摄范围与原片','重放基准订单','核对审计记录','受理申请，核对可退数量','扫码、称量与录像','封存记录与收件凭证','核对归属与变更申请','退件交接与人工复核','审核队列与材料导出','工位值班台','核对退件与发货记录','复核原图与候选框','对照质检结果','评估影子模型','核验封存时间','工位升级与关系查询','首班演练与复验记录','故障处置与交接班','扫码称量与多路试录','连续运行与断网恢复','申诉材料与交付']
const idx=ref(0), lab=ref<Lab>(), busy=ref(false), error=ref('')
const station=ref<Site>('ST-03'), status=ref<Status>(), scan=ref('OUT-0081')
const matches=ref<Candidate[]>(), ack=ref<{status:string,source_version:number}>()
const walk=ref<Walk>(),blocked=ref(false),neighbor=ref(false),retake=ref(false)
const step=ref(18),anchor=ref<{count:number,hash?:string}>()
const time=ref(Date.now())
const clock=setInterval(()=>time.value=Date.now(),1000)
onUnmounted(()=>clearInterval(clock))
const remaining=computed(()=>{
  const seconds=Math.max(0,Math.ceil((Date.parse(status.value?.expires_at||'')-time.value)/1000))
  return seconds ? Math.floor(seconds/60)+' 分 '+seconds%60+' 秒' : '—'
})
const ready=computed(()=>status.value?.state==='READY' && remaining.value!=='—')
const exchange=computed(()=>lab.value?.tape[step.value-1])
const kinds:Record<string,string>={ice:'带冰袋装箱',plain:'普通装箱',reboxed:'换箱退回'}
const names:Record<string,string>={PICK:'拿箱',SCAN:'扫码',WEIGH:'称量',SEAL:'封签',LEAVE:'离台',SEALED_BOX:'拆前',OPEN:'开箱',TARE:'复称'}
async function run(fn:()=>Promise<void>){
  if(busy.value)return
  busy.value=true;error.value=''
  try{await fn()}catch(e){error.value=(e as Error).message}
  finally{busy.value=false}
}
async function refresh(){lab.value=await request('/lab/state');if(lab.value?.pilot)document.title='发货留证 · 试点演练';else if(lab.value?.phase3)document.title='发货留证 · 三期联调台';else if(lab.value?.phase2)document.title='发货留证 · 二期联调台'}
async function inspect(){
  walk.value=await request('/lab/walk?'+new URLSearchParams({blocked:String(blocked.value),neighbor:String(neighbor.value),retake:String(retake.value)}))
}
async function read(site:Site=station.value,offline=false){
  if(!offline)await refresh()
  station.value=site
  status.value=undefined
  status.value=offline ? await request('/lab/offline?station='+site) : await request('/edge/v1/station',lab.value!.auth[site])
}
async function show(tab:number){
  idx.value=tab
  if(tab===1)await read()
  if(tab===2)await inspect()
  if(tab===4)await refresh()
}
async function issue(){
  await refresh()
  const s=station.value
  await request('/v1/shifts',lab.value!.auth[s],lab.value!.shift[s])
  await read()
  await refresh()
}
async function send(two=false){
  await refresh()
  const sample=JSON.parse(JSON.stringify(lab.value!.sample)) as Lab['sample']
  if(two){
    sample.source_version=2
    sample.event_id='00000000-0000-4000-8000-000000000102'
    const second=structuredClone(sample.packages[0])
    second.package_id='P-02'; second.tracking_no='000099'; second.lines[0].package_line_id='L-02'
    sample.packages.push(second)
  }
  matches.value=undefined
  ack.value=await request('/v1/orders/events',lab.value!.auth.source,sample)
  scan.value=two?'000099':'OUT-0081'
  await refresh()
}
async function lookup(){
  matches.value=undefined
  await refresh()
  const target=scan.value
  const rows=(await request('/v1/parcels/lookup',lab.value!.auth['ST-03'],{scan_value:scan.value,carrier:'TEST',shop_id:'SHOP-A',purpose:'SHIPMENT'})).candidates
  if(scan.value===target)matches.value=rows
  await refresh()
}
async function check(){
  anchor.value=undefined
  anchor.value=await request('/lab/anchor',undefined,{})
  await refresh()
}
function engineer(){
  go()
  if(lab.value?.pilot) document.title='发货留证 · 试点演练'
  run(refresh)
}
function pop(){
  restore()
  if(!route.value && lab.value?.pilot)document.title='发货留证 · 试点演练'
}
onMounted(()=>{
  window.addEventListener('popstate',pop)
  run(async()=>{await refresh();if(lab.value?.pilot&&openPilot)idx.value=18})
})
onUnmounted(()=>window.removeEventListener('popstate',pop))
</script>
<template>
<Workbench v-if="lab?.pilot && route" :lab="lab" @engineer="engineer"/>
<div v-else-if="route&&!lab&&!error" role="status" class="connecting">正在打开岗位工作台…</div>
<template v-else>
<header><div class="bar"><div class="brand"><img src="/box.svg" width="36" height="36" alt="">发货留证 <span>{{lab?.pilot?'试点':lab?.phase3?'三期':lab?.phase2?'二期':'一期'}}联调台</span></div><button v-if="lab?.pilot" data-testid="product-entry" class="product-entry" @click="go('shipping')">岗位工作台</button><strong class="mock">模拟环境</strong></div></header>
<main>
<nav aria-label="功能" :class="{second:lab?.phase2}"><button v-for="(t,i) in tabs.slice(0,lab?.phase2?13:12)" :key="t" :disabled="busy" :class="{on:i===idx}" :aria-current="i===idx?'page':undefined" @click="run(()=>show(i))">{{t}}</button></nav>
<nav v-if="lab?.phase3" aria-label="三期联调" class="third"><span>三期</span><button v-for="(t,i) in tabs.slice(13)" :key="t" :disabled="busy" :class="{on:i+13===idx}" :aria-current="i+13===idx?'page':undefined" @click="run(()=>show(i+13))">{{t}}</button><button v-if="lab.pilot" class="toPilot" data-testid="pilot-tab" :class="{on:idx===18}" :aria-current="idx===18?'page':undefined" @click="run(()=>show(18))">试点演练</button><button v-if="lab.pilot" class="toPilot" data-testid="shift-tab" :class="{on:idx===19}" :aria-current="idx===19?'page':undefined" @click="run(()=>show(19))">首班值守</button><button v-if="lab.pilot" class="toPilot" data-testid="rig-tab" :class="{on:idx===20}" :aria-current="idx===20?'page':undefined" @click="run(()=>show(20))">设备联调</button><button v-if="lab.pilot" class="toPilot" data-testid="endurance-tab" :class="{on:idx===21}" :aria-current="idx===21?'page':undefined" @click="run(()=>show(21))">连续运行</button><button v-if="lab.pilot" class="toPilot" data-testid="appeal-tab" :class="{on:idx===22}" :aria-current="idx===22?'page':undefined" @click="run(()=>show(22))">申诉材料</button></nav>
<p v-if="error" role="alert" class="warning">{{error}}</p>
<template v-if="lab">
<div class="heading"><div><small>{{sections[idx]}}</small><h1>{{titles[idx]}}</h1></div><span class="tag">WH1 仓　·　本机临时数据</span></div>
<div class="layout" :style="{gridTemplateColumns:idx>=12?'minmax(0,1fr)':undefined}">
<div class="primary">
<template v-if="idx===0">
<section>
<div class="line"><h2>导入完整快照</h2><code>SHOP-A</code></div>
<p>先导入一箱订单，再追加第二箱。重复导入可检查同一事件是否只生效一次。</p>
<div class="shipment">
<svg viewBox="0 0 106 86" width="110" height="92" aria-hidden="true">
<path d="M8 24 48 5l44 20-40 21z" fill="#e7ceb0"/><path d="M8 24v39l44 20V46z" fill="#cba577"/><path d="M52 46v37l40-21V25z" fill="#af794b"/>
<path d="m24 16 44 21v14l9-5V33L34 11z" fill="#fbedd0"/><path d="m15 40 22 10v14L15 54Z" fill="#fffaf0"/>
<path d="m18 44 15 7m-15-3 10 5" stroke="#977856" stroke-width="2"/>
</svg>
<div><strong>O-2601</strong><p>首箱 P-01　/　商品行 L-01</p><p>第二箱 P-02　/　商品行 L-02</p></div>
</div>
<div class="actions"><button class="solid" :disabled="busy" @click="run(()=>send())">导入首单</button><button :disabled="busy||!lab.orders" @click="run(()=>send())">重复导入</button><button :disabled="busy||!lab.orders" @click="run(()=>send(true))">追加第二箱</button></div>
<p v-if="ack" class="notice" role="status">{{ack.status}}　·　版本 {{ack.source_version}}　·　{{({APPLIED:'已写入',DUPLICATE:'重复事件，未重复写入',REVIEW:'等待人工复核',STALE:'较旧版本，已忽略'} as Record<string,string>)[ack.status]}}</p>
</section>
<section><h2>查找发货包裹</h2><p>店铺 SHOP-A，承运商 TEST。运单号中的前导零会保留。</p>
<form @submit.prevent="run(lookup)"><input aria-label="运单条码" v-model="scan" maxlength="256" required autocomplete="off" @input="matches=undefined"><button :disabled="busy||!scan.trim()" class="solid">查找包裹</button></form>
<template v-if="matches"><p :class="matches.length===1?'notice':'warning'">{{matches.length===1?'已定位包裹':'待对单，需人工确认'}}　·　{{matches.length}} 个候选</p>
<div class="row" v-for="r in matches" :key="r.package_id"><strong>{{r.package_id}}</strong> {{r.order_id}}　尾号 {{r.scan_tail}}　版本 {{r.source_version}}</div></template>
</section>
</template>
<template v-else-if="idx===1">
<section><div class="actions"><button v-for="s in (['ST-03','RC-02'] as Site[])" :key="s" :disabled="busy" :class="{solid:s===station}" @click="run(()=>read(s))">{{s}}</button></div>
<h2 class="space">{{station==='ST-03'?'打包台 · picker':'收货台 · receiver'}}</h2>
<p>使用本地签发的员工身份和模拟设备凭据。备用台 {{lab.sites[station].fallback}}。</p>
<div class="panel"><h3>{{ready?(status?.online?'工位就绪':'离线可用'):'需要有效许可'}}</h3><p>剩余时间　{{remaining}}</p><p>待传文件　{{status?.backlog??0}}　·　可用 {{Math.floor((status?.available_bytes??0)/1073741824)}} GB</p></div>
<div class="actions"><button class="solid" :disabled="busy||status?.online===false" @click="run(issue)">签发许可</button><button :disabled="busy" @click="run(()=>read(station,!!status?.online))">{{status?.online?'模拟断网':'恢复联网'}}</button></div>
<p>模拟断网只读取本机许可与 SQLite。页面倒计时供参考，是否允许新单由工位按单调时钟判定。</p></section>
</template>
<section v-else-if="idx===2 && walk">
<h2>早晚两组最大箱走查</h2><p>用几何范围模拟遮挡和邻单入镜。选中下方条件，查看异常结果。</p>
<div class="actions toggles"><label v-for="(s,i) in ['封签遮挡','邻单入镜','拆前仅有补拍']" :key="s"><input type="checkbox" :disabled="busy" :checked="[blocked,neighbor,retake][i]" @change="()=>{if(!i)blocked=!blocked;else if(i===1)neighbor=!neighbor;else retake=!retake;run(inspect)}">{{s}}</label></div>
<p :class="walk.missing.length?'warning':'notice'">{{walk.missing.length?'缺少拆前原片，保留补拍并转人工复核':'模拟退回材料齐全，正式提交关闭'}}</p>
<p>最短扫码间隔 {{walk.shortest/1000}} 秒　·　最长占台 {{walk.longest/1000}} 秒</p>
<details v-for="w in walk.rows" :key="w.kind+w.lighting">
<summary>{{w.lighting==='morning'?'早':'晚'}}　{{kinds[w.kind]}}　{{w.elapsed_ms/1000}} 秒　<b :class="{bad:!w.readable||w.foreign_label}">{{w.readable?'封签可读':'封签不可读'}} {{w.foreign_label?'· 邻单入镜':''}}</b></summary>
<p>{{w.station}}　<span v-for="(v,k) in w.timeline" :key="k">{{names[k]}} {{v/1000}}s　</span></p></details>
</section>
<section v-else-if="idx===3 && exchange">
<h2>21 次离线交换</h2><p>以下请求和响应均来自只读样例。此处不会调用售后、评分或导出服务。</p>
<div class="steps"><button v-for="x in lab.tape" :key="x.step" :class="{solid:x.step===step}" :aria-label="'第 '+x.step+' 步'" @click="step=x.step">{{x.step}}</button></div>
<h3>第 {{step}} 步　{{exchange.operationId}}</h3>
<code>{{exchange.method}} {{exchange.path}}</code>
<p v-if="step===18" class="notice">风险分 0，仍需人工复核 · MANUAL_REVIEW</p><p v-if="step===21" class="notice">仅可预览 · PREVIEW_ONLY</p>
<pre>{{JSON.stringify(exchange,null,2)}}</pre></section>
<section v-else-if="idx===4">
<h2>独立副本核验</h2><p>逐行校验规范正文、序号和前序摘要，对照本地独立目录中的签名锚点。模拟环境每 20 秒尝试处理待签记录。</p>
<button class="solid" :disabled="busy" @click="run(check)">生成并核验锚点</button>
<div v-if="anchor" class="panel"><h3>{{anchor.count?'核验通过':'尚无审计记录'}}</h3><p>已锚定 {{anchor.count}} 条　·　待锚定 {{Math.max(0,lab.audit-anchor.count)}} 条</p><code>{{anchor.hash}}</code></div>
<h3>最近五条记录</h3><p v-if="!lab.recent.length">先签发许可或导入订单。</p>
<div class="row" v-for="r in lab.recent" :key="r.seq"><b>#{{r.seq}}</b> {{r.action}}　{{r.actor}}</div>
</section>
<Returns v-else-if="idx===5"/>
<Station v-else-if="idx===6"/>
<Delivery v-else-if="idx===7"/>
<Binding v-else-if="idx===8"/>
<Unpack v-else-if="idx===9"/>
<Review v-else-if="idx===10"/>
<Ops v-else-if="idx===11"/>
<Assist v-else-if="idx===12" :lab="lab"/>
<Labels v-else-if="idx===13" :lab="lab"/>
<Quality v-else-if="idx===14" :lab="lab"/>
<Shadow v-else-if="idx===15" :lab="lab"/>
<TimeProof v-else-if="idx===16" :lab="lab"/>
<Migration v-else-if="idx===17" :lab="lab"/>
<Pilot v-else-if="idx===18 && lab.pilot" />
<Shift v-else-if="idx===19 && lab.pilot" />
<Rig v-else-if="idx===20 && lab.pilot" />
<Endurance v-else-if="idx===21 && lab.pilot" />
<Appeal v-else-if="idx===22 && lab.pilot" />
</div>
<aside v-if="idx<12">
<section><div class="line"><h2>联调状态</h2><small>D03</small></div>
<div class="metric"><span>已导入订单</span><b>{{lab.orders}}</b></div><div class="metric"><span>审计记录</span><b>{{lab.audit}}</b></div>
<div class="metric"><span>PostgreSQL</span><b>{{lab.pg}}</b></div><div class="metric"><span>SQLite 结构</span><b>v{{lab.edge}}</b></div>
<button class="quiet" :disabled="busy" @click="run(refresh)">刷新状态</button></section>
<section class="note"><h3>本次联调范围</h3><p>订单、许可和审计请求会写入本机临时数据库。设备信号、操作人员及订单来源均为模拟数据。</p><p>退出启动程序后数据清空。请勿录入真实面单或个人信息。</p></section>
</aside>
</div>
</template>
<p v-else-if="!error">正在连接本机服务…</p>
</main>
</template>
</template>
<style scoped>
.product-entry{padding:6px 12px;margin-left:auto;border-color:#699596;color:#e2fffb;background:#254c5c;white-space:nowrap}
.product-entry:hover{background:#356371}
.connecting{padding:30px;text-align:center}
@media(max-width:500px){.bar:has(.product-entry){gap:6px;padding-inline:10px}.product-entry{font-size:12px;padding:5px 7px}.bar:has(.product-entry) .brand span{display:none}}
</style>
