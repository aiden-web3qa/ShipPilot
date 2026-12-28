<script setup lang="ts">
import {computed,onMounted,onUnmounted,ref} from 'vue'
import type {Principal} from './identity'
import {request} from './session'
import {stamp,kind} from './storage'
import {groups,scenarios,outcomes,sampleLabels,eventName,describe,issueLabel,concern,summary,download,type ContinuityState,type Point} from './continuity'

const props=defineProps<{user:Principal}>()
const state=ref<ContinuityState>()
const focus=ref(''),notice=ref(''),error=ref(''),running=ref('')
const reviewing=ref(false),reason=ref(''),confirmed=ref(false)
const reasonInput=ref<HTMLTextAreaElement>()
const points=computed(()=>(state.value?.points||[]).slice().sort((a,b)=>Date.parse(b.at)-Date.parse(a.at)))
const chosen=computed(()=>points.value.find(p=>p.id===focus.value))
const report=computed(()=>chosen.value?.result)
const release=computed(()=>state.value?.protection&&report.value?.incident_id===state.value.protection.id&&report.value.review?.actor===props.user.username&&report.value.current&&!report.value.stale&&!concern(report.value))
const busy=computed(()=>!!running.value)
const locked=computed(()=>busy.value||reviewing.value)
const authorized=computed(()=>!!chosen.value?.available&&!!report.value&&!report.value.stale&&!report.value.review&&report.value.actor!==props.user.username)
const valid=computed(()=>{
 const text=reason.value.trim()
 return [...text].length>=4&&text.length<=200&&!/[\p{C}\p{Zl}\p{Zp}]/u.test(text)
})
let live=true
function reset(){
 reviewing.value=false
 reason.value=''
 confirmed.value=false
}
function review(){
 if(busy.value||!authorized.value||error.value)return
 reset()
 notice.value=''
 reviewing.value=true
 window.requestAnimationFrame(()=>reasonInput.value?.focus())
}
function select(id:string){
 if(locked.value)return
 focus.value=id
 notice.value=''
 reset()
}
function chooseText(p:Point){
 if(!p.available)return '材料缺失'
 if(p.result)return p.result.stale?'需重新核查':p.result.review?'已复核':'待复核'
 return p.eligible?'待核查':'历史恢复点'
}
async function run(action:'load'|'inspect'|'review'|'report'|'resolve'='load'){
 if(!live||busy.value||(reviewing.value&&action!=='review'))return
 if(action!=='load'&&(!chosen.value||error.value))return
 if(action==='review'&&(!authorized.value||!reviewing.value||!confirmed.value||!valid.value))return
 if(action==='report'&&!report.value?.review)return
 if(action==='resolve'&&(!release.value||!confirmed.value||!valid.value))return
 if(action==='inspect'&&!chosen.value?.available)return
 error.value=''
 notice.value=''
 running.value=action
 try{
  const body=action==='load'?undefined:{
    action,id:focus.value,...(action==='resolve'?{incident_id:state.value?.protection?.id}:{}),...(action==='review'||action==='resolve'||action==='report'?{run_id:report.value!.run_id}:{}),
    ...(action==='review'||action==='resolve'?{reason:reason.value.trim()}:{})
  }
  const payload=await request('/continuity/'+(body?'actions':'state'),{},body)
  if(!live)return
  if(action==='report'){
    download(payload,report.value!,state.value!.fingerprint)
    notice.value='已发起签名报告下载。请通过独立渠道核对公钥指纹。'
    return
  }
  state.value=payload
  if(!chosen.value)focus.value=points.value[0]?.id||''
  if(action==='inspect')notice.value='核查已结束，当前业务库未切换。'
  if(action==='resolve')notice.value='核对通过，已解除本次异常拦截。'
  if(action==='review')notice.value='已记录复核意见，未变更业务权限。'
  reset()
 }catch(err){
  if(!live)return
  error.value=describe((err as Error).message)
  reset()
 }finally{running.value=''}
}
onMounted(()=>void run())
onUnmounted(()=>{live=false})
</script>

<template>
<div class="continuity" data-testid="continuity" :aria-busy="busy">
 <div class="barline">
  <p>在隔离库重建备份，逐件核对原件和签收凭证。核查与复核均不会切换业务库或批准上线。</p>
  <button :disabled="locked" data-testid="continuity-refresh" @click="run()">刷新</button>
 </div>
 <p v-if="error" role="alert" class="flag" data-testid="continuity-error">{{error}} 请刷新后再操作。</p>
 <p v-else-if="busy||notice" role="status" class="note" data-testid="continuity-notice">
  {{running==='inspect'?'正在重建隔离库并核对清单，业务请求可能需要等待。':busy?'正在读取核查记录…':notice}}
 </p>
 <template v-if="state">
 <div v-if="state.protection" class="flag" data-testid="continuity-protection">
  <strong>当前库有 {{state.protection.count}} 项完整性异常，已暂停下载与导出。</strong>
  <p v-if="state.protection.stations.length">{{state.protection.stations.join('、')}} 已暂停接新单。进行中的录像仍可封存。</p>
  <p>请保留原件，排查并修复后选择当前恢复点重新核查。另一名管理员复核通过后可单独解除拦截。</p>
 </div>
 <section class="sheet">
  <div class="picker">
   <label for="recovery-point">恢复点 <span>北京时间</span></label>
   <select id="recovery-point" data-testid="continuity-picker" :value="focus" :disabled="locked||!points.length" @change="select(($event.target as HTMLSelectElement).value)">
    <option v-for="p in points" :key="p.id" :value="p.id">{{stamp(p.at)}} · {{kind(p.kind)}} · {{p.id.slice(0,8)}} · {{chooseText(p)}}</option>
    <option v-if="!points.length" value="">暂无备份</option>
   </select>
   <button class="primary" :disabled="locked||!chosen?.available||!!error" data-testid="continuity-inspect" @click="run('inspect')">
    {{running==='inspect'?'核查中…':report?'重新核查':'开始核查'}}
   </button>
  </div>
  <template v-if="chosen">
   <div class="pointmeta">
    <code data-testid="continuity-id">{{chosen.id}}</code>
    <span>{{chosen.eligible?'当前业务版本':'历史业务版本'}}</span>
    <span :class="{amber:!chosen.available}">{{chosen.available?'有独立清单':'未找到备份或独立清单'}}</span>
    <span>{{state.external_witness?'清单另设目录':'清单保存在本机'}}</span>
    <span>{{state.external?'已指定其他备份目录':'备份保存在本机'}}</span>
   </div>
   <p v-if="!chosen.available" class="flag">请核对备份和清单目录。旧版本缺少清单时，可在「备份与恢复」中新建备份。</p>
   <p v-else-if="!report" class="empty" data-testid="continuity-empty">此恢复点还没有核查结果。请在工位停止录制后开始核查。</p>
  </template>
  <p v-else class="empty">请在「备份与恢复」创建备份后刷新此页。</p>

  <div v-if="report" :key="report.run_id" class="analysis" data-testid="continuity-result">
   <div class="headline" :class="{warn:report.stale||concern(report)||!report.current}">
    <div>
     <h2 data-testid="continuity-summary">{{summary(report)}}</h2>
     <p>{{report.actor}} 核查于 {{stamp(report.at)}}　耗时 {{report.seconds}} 秒　距备份 {{report.snapshot_age_s}} 秒</p>
    </div>
    <button data-testid="continuity-report" :disabled="locked||!!error||!report.review" @click="run('report')">下载签名报告</button>
   </div>
   <p v-if="report.stale" class="flag" data-testid="continuity-stale">下方为历史结果，请重新核查后再复核。</p>
   <p v-if="!report.current" class="flag" data-testid="continuity-history">核查时业务已更新。请核对新增记录与限制，不能用此恢复点覆盖当前库。</p>
   <div class="checks" data-testid="continuity-checks">
    <div>
     <h3>独立清单核对</h3>
     <p :class="{amber:!report.consistent}">{{report.consistent?'恢复点重建一致':'恢复点重建有差异'}}</p>
     <p :class="{amber:!report.anchored}">{{report.anchored?'审计锚点核验通过':report.audit?'审计锚点待核实':'暂无审计锚点'}}　{{report.audit}} 条记录</p>
    </div>
    <div>
     <h3>限制重放</h3>
     <p>冻结 {{report.replay.holds}}　撤销 {{report.replay.revocations}}　限制 {{report.replay.restricted}}</p>
     <p :class="{amber:report.replay.unresolved}">未解决 {{report.replay.unresolved}} 项</p>
    </div>
    <div>
     <h3>影响范围</h3>
     <p :class="{amber:report.lost_receipts.length}">无法恢复的签收凭证 {{report.lost_receipts.length}} 份</p>
     <p :class="{amber:report.blocked_stations.length}">受影响工位　{{report.blocked_stations.join('、')||'无'}}</p>
    </div>
   </div>
   <div class="comparison">
    <h3>逐件差异 <span>{{report.differences.length}} 项</span></h3>
    <div class="diff" v-if="report.differences.length" data-testid="continuity-differences" tabindex="0" role="region" aria-label="逐件差异清单">
     <div class="diffrow" v-for="(d,i) in report.differences" :key="i">
      <b>{{groups[d.kind]||d.kind}} · {{issueLabel(d.issue)}}</b>
      <code>{{d.id}}</code>
      <span v-if="d.station">工位 {{d.station}}</span>
      <span v-if="d.evidence_id&&d.id!==d.evidence_id">证据 <code>{{d.evidence_id}}</code></span>
     </div>
    </div>
    <p v-else>本次核查未列出逐件差异。</p>
    <details v-if="report.lost_receipts.length">
     <summary>查看无法恢复的签收凭证</summary>
     <code v-for="id in report.lost_receipts" :key="id">{{id}}</code>
    </details>
    <div class="facts">
     <div>
      <h3>核查数量</h3>
      <dl class="counts">
       <div v-for="(name,key) in groups" :key="key"><dt>{{name}}</dt><dd>{{report.counts[key]}}</dd></div>
      </dl>
     </div>
     <div data-testid="continuity-samples">
      <h3>记录核查 <span>已查 / 总数</span></h3>
      <dl v-for="sample in report.samples" :key="sample.kind" class="samples">
       <dt>{{sampleLabels[sample.kind]||sample.kind}}</dt><dd>{{sample.total?sample.checked+' / '+sample.total:'无样本'}}</dd>
      </dl>
     </div>
    </div>
   </div>
   <section data-testid="continuity-reproduction">
    <h3>案件导出重放</h3>
    <p>每类最多核验一份内部材料。限制重放或没有可用样本时，仍需另行复验。</p>
    <dl class="samples" v-for="s in report.scenarios" :key="s.kind">
     <dt>{{scenarios[s.kind]}} · {{s.candidates}} 笔</dt>
     <dd :class="{amber:s.status!=='READY'}">{{outcomes[s.status]}}</dd>
    </dl>
   </section>
   <div class="review">
    <h3>独立复核</h3>
    <p v-if="report.review" data-testid="continuity-reviewed"><b>{{report.review.actor}}</b> 于 {{stamp(report.review.at)}} 复核<br>{{report.review.reason}}</p>
    <p v-else-if="report.stale">核查已失效，不能复核。</p>
    <p v-else-if="!chosen?.available">核验材料不完整，不能复核。</p>
    <p v-else-if="!authorized" data-testid="continuity-self">请另一名管理员核对本次结果并记录意见，复核后可下载签名报告。</p>
    <form v-else-if="reviewing" @submit.prevent="run('review')">
     <label>复核意见
      <textarea data-testid="continuity-reason" v-model="reason" ref="reasonInput" rows="2" required :disabled="busy" maxlength="200" placeholder="填写 4 至 200 字核对依据或差异处理意见，勿录入个人资料"/>
     </label>
     <p v-if="reason&&!valid" class="amber">请在一行内填写 4 至 200 字意见。</p>
     <label class="agreement"><input type="checkbox" v-model="confirmed" data-testid="continuity-confirm" :disabled="busy"/>我已核对所选恢复点、逐件差异和限制重放结果</label>
     <div class="foot">
      <button type="submit" :disabled="busy||!valid||!confirmed" data-testid="continuity-submit" class="primary">提交复核意见</button>
      <button type="button" :disabled="busy" data-testid="continuity-close" @click="reset">取消</button>
     </div>
    </form>
    <button v-else :disabled="locked||!!error" class="primary" data-testid="continuity-review" @click="review()">填写复核意见</button>
   </div>
   <form v-if="release" class="review" @submit.prevent="run('resolve')">
    <h3>解除异常拦截</h3>
    <label>复工依据<textarea v-model="reason" maxlength="200" rows="2" placeholder="填写核实过的修复和复工依据，不含个人信息" /></label>
    <label class="agreement"><input type="checkbox" v-model="confirmed"/>确认受影响原件已修复，已核对工位和当前恢复点。</label>
    <button type="submit" :disabled="locked||!!error||!confirmed||!valid" class="primary">解除本次异常拦截</button>
   </form>
   <p v-if="report.review" class="note">重新核查会更新本页结果。需要留存本次记录时，请先下载签名报告。</p>
   <details class="signature">
    <summary>核查编号与报告公钥指纹</summary>
    <code>{{report.run_id}}</code><code>{{state.fingerprint}}</code>
   </details>
  </div>
 </section>
 <section class="history" v-if="state.events.length">
  <h2>近期核查记录</h2>
  <div v-for="(e,i) in state.events" :key="i" class="event">
   <time>{{stamp(e.at)}}</time><b>{{eventName(e.action)}}</b><span>{{e.actor}}</span><div><code>{{e.id}}</code><p v-if="e.reason">{{e.reason}}</p></div>
  </div>
 </section>
 </template>
</div>
</template>
<style scoped src="./continuity.css"></style>
