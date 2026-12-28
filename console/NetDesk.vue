<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { pollingAllowed, principal } from './identity'
import {
  eventDetail, eventLabel, exchange, explain, explainError, isFree, labels, lanes, stages, stamp, status, runtimeNames,
  type Action, type Alert, type Command, type Job, type Site, type State,
} from './net'

const tabs = { tasks:'任务调度', alerts:'告警处理', done:'签收记录', events:'操作记录' }
const checks = {
  review:'已核实原设备的待传记录、签收和实物，确认没有重复办理',
  resume:'已核对实物和原工位，确认重新派单',
  transfer:'已核对包裹去向与接收工位，确认转派',
  close:'已核对故障原因和恢复情况，确认关闭告警',
}
type Review = { action:keyof typeof checks, target:string, fields:Record<string,string> }
const actor = principal.value!.username
const open = ref(false)
const board = ref<State>()
const selected = ref<Site['station']>('ST-03')
const tab = ref<keyof typeof tabs>('tasks')
const limit = ref(10)
const parcel = ref('')
const reviewing = ref<Review>()
const reason = ref('')
const confirmed = ref(false)
const input = ref<HTMLInputElement>()
const reading = ref(false)
const writing = ref(false)
const stale = ref(false)
const dormant = ref(false)
const retry = ref<Command>()
const notice = ref('')
const error = ref('')
const selectedSite = computed(() => board.value?.stations.find(s=>s.station===selected.value))
const sites = computed(() => new Map(board.value?.stations.map(s=>[s.station,s])))
const total = computed(() => board.value?.stations.reduce((n,s)=>n+s.pending,0) || 0)
const online = computed(() => board.value?.stations.filter(s=>s.online).length || 0)
const runtime = computed(() => board.value?.runtime)
const paused = computed(() => runtime.value?.ready===false)
const free = computed(() => paused.value ? '' : board.value?.stations.filter(isFree).map(s=>s.station).join('、'))
const tasks = computed(() => board.value?.jobs.filter(j=>j.stage!=='DONE') || [])
const done = computed(() => board.value?.jobs.filter(j=>j.stage==='DONE') || [])
const alerts = computed(() => board.value?.alerts.filter(a=>!a.closed) || [])
const earliest = computed(() => alerts.value.length ? Math.min(...alerts.value.map(a=>a.first)) : 0)
const affected = computed(() => [...new Set(alerts.value.map(a=>a.station))].join('、'))
const locked = computed(() => !board.value?.writable || stale.value || writing.value || !!retry.value)
const mark = computed(() => parcel.value.trim().toUpperCase())
const valid = computed(() => /^[A-Z0-9][A-Z0-9-]{2,39}$/.test(mark.value))
const duplicate = computed(() => board.value?.jobs.some(j=>j.parcel===mark.value))
const validReason = computed(() => {
  const text = reason.value.trim()
  return [...text].length>=4 && [...text].length<=120 && !/[\p{C}\p{Zl}\p{Zp}]|[^\S ]/u.test(text)
})
const guidance = computed(() => {
  const site = selectedSite.value
  if (!site) return ''
  if (paused.value) return '暂停新派单，请先联系运维核查中央服务和备份状态。'
  if (!site.device) return explain('UNBOUND')[1]
  if (!site.online) return site.last ? '工位离线，请先核对本地作业与待传记录。' : explain('WAITING')[1]
  if (site.health!=='OK') return explain(site.health)[1]
  if (site.pending) return '工位尚有待传事件，请等待补传后再派单。'
  if (site.job) return '当前有在途任务，请先核对下方进度。'
  if (!site.ready) return '暂停派单，请先核对未结告警。'
  if (!valid.value && parcel.value) return '请输入 3 至 40 位英文字母、数字或短横线。首位须为字母或数字。'
  if (duplicate.value) return '该编号已有记录，请核对任务和签收情况。'
  return '仅使用测试编号，勿输入真实面单或个人信息。'
})
let timer = 0
let generation = 0
let seen = 0
function cancel() {
  reviewing.value = undefined
  confirmed.value = false
  reason.value = ''
}
function choose(station:Site['station']) {
  selected.value = station
  parcel.value = ''
  cancel()
}
function switchTab(value:keyof typeof tabs) {
  tab.value = value
  limit.value = 10
  cancel()
}
function canPoll() {
  return open.value && pollingAllowed() && actor===principal.value?.username && !document.hidden
}
function close() {
  generation++
  open.value = reading.value = writing.value = stale.value = dormant.value = false
  error.value = notice.value = ''
  board.value = retry.value = undefined
  choose('ST-03')
  switchTab('tasks')
  window.clearInterval(timer)
}
function toggle() {
  if (open.value) return close()
  open.value = true
  seen = Date.now()
  void read()
  timer = window.setInterval(() => {
    if (!canPoll() || writing.value || dormant.value) return
    if (Date.now()-seen >= 10000) stale.value = true
    if (!reading.value) void read(true)
  },3000)
}
function visible() {
  if (open.value && !writing.value) {
    stale.value = true
    if (canPoll()) void read()
  }
}
onMounted(() => document.addEventListener('visibilitychange',visible))
onUnmounted(() => {
  document.removeEventListener('visibilitychange',visible)
  close()
})
function update(data?:State) {
  if ((!data?.writable || board.value?.revision!==data.revision) && reviewing.value) {
    cancel()
    notice.value = '工位或任务已更新，请重新核对操作。'
  }
  board.value = data
  dormant.value = !data
  stale.value = false
  seen = Date.now()
  error.value = ''
}
function failure(e:unknown) {
  const issue = explainError(e)
  stale.value = true
  error.value = issue.note
  cancel()
  if (issue.denied) {
    board.value = retry.value = undefined
    dormant.value = true
  }
  return issue
}
async function read(auto=false) {
  if (!canPoll() || writing.value) return
  const batch = ++generation
  if (!auto) notice.value = ''
  reading.value = true
  try {
    const data = await exchange()
    if (batch===generation) update(data)
  } catch(e) {
    if (batch===generation) failure(e)
  } finally {
    if (batch===generation) reading.value = false
  }
}
async function send(cmd:Command) {
  if (!canPoll() || writing.value || (locked.value && cmd!==retry.value)) return
  const batch = ++generation
  reading.value = false
  writing.value = true
  notice.value = error.value = ''
  try {
    const state = await exchange(cmd)
    if (batch!==generation) return
    cancel()
    retry.value = undefined
    update(state)
    if (!state) return
    if (cmd.action==='assign') {
      parcel.value = ''
      switchTab('tasks')
    }
    if (cmd.action==='transfer') choose(cmd.station as Site['station'])
    notice.value = state.replayed ? '已查回原请求，没有重复办理。' : labels[cmd.action]+'已登记。'
  } catch(e) {
    if (batch!==generation) return
    const issue = failure(e)
    retry.value = issue.uncertain && !issue.denied ? cmd : undefined
  } finally {
    if (batch===generation) writing.value = false
  }
}
function run(action:Action, fields:Record<string,string>) {
  if (locked.value || !board.value) return
  if (Date.now()-seen >= 10000) {
    stale.value = true
    return
  }
  void send({id:crypto.randomUUID().replaceAll('-',''), revision:board.value.revision, action, ...fields})
}
function spare(job:Job) {
  const source = sites.value.get(job.station)
  return board.value?.stations.find(s=>s.station!==job.station && s.kind===source?.kind && isFree(s))
}
function ask(action:Review['action'], target:string, fields:Record<string,string>) {
  if (locked.value) return
  reviewing.value = { action, target, fields }
  void nextTick(() => input.value?.focus())
}
function transfer(job:Job) {
  const to = spare(job)
  if (to) ask('transfer',job.parcel+' · '+job.station+' → '+to.station,{job:job.id,station:to.station})
}
function resolve(alert:Alert) {
  ask('close',alert.station+' · '+explain(alert.code)[0],{alert:alert.id})
}
function submit() {
  if (!reviewing.value || !validReason.value || !confirmed.value) return
  run(reviewing.value.action,{...reviewing.value.fields, reason:reason.value.trim()})
}
</script>

<template>
<section class="netdesk" data-testid="network" :aria-busy="writing || reading">
  <div class="net-row">
    <div class="net-title">
      <svg width="34" height="34" viewBox="0 0 34 34" fill="none" aria-hidden="true">
        <rect width="34" height="34" rx="8" fill="#153c49"/>
        <g stroke="#aff4dc" stroke-width="1.7" stroke-linejoin="round">
          <rect x="12" y="7" width="10" height="6" rx="1"/>
          <path d="M17 13v5M8 22v-4h18v4M17 18v4"/>
          <rect v-for="x in [5.5,14.5,23.5]" :key="x" :x="x" y="22" width="5" height="4.5" rx=".8"/>
        </g>
      </svg>
      <div><h2>中央联网调度台</h2><p>独立节点 · 跨机派单与补传核对</p></div>
    </div>
    <div class="net-actions">
      <button v-if="open" data-testid="net-refresh" :disabled="writing || (reading && !stale)" @click="read()">刷新状态</button>
      <button data-testid="net-toggle" :disabled="writing" :aria-expanded="open" aria-controls="net-main"
        :class="{solid:!open}" @click="toggle">{{ open ? '收起调度台' : '打开中央调度台' }}</button>
    </div>
  </div>
  <div v-if="open" id="net-main">
    <p v-if="error" class="warning" role="alert" data-testid="net-error">{{ error }}</p>
    <p v-else-if="dormant" class="warning" role="alert" data-testid="net-disabled">未启用中央服务，请核对工作台的启动配置。</p>
    <p v-else-if="stale" class="warning" role="alert">未取得最新状态，已暂停操作。请刷新后核对。</p>
    <p v-if="retry && !dormant" class="warning" data-testid="net-uncertain">
      {{ labels[retry.action] }}结果待确认，请先查回原请求，避免重复办理。
      <button :disabled="writing" data-testid="net-retry" @click="send(retry)">按原请求重试</button>
    </p>
    <p v-else-if="writing || (!board && reading) || (notice && !error && !dormant)" role="status" class="notice" data-testid="net-notice">
      {{ writing ? '正在核对指令…' : !board ? '正在读取中央状态…' : notice }}
    </p>
    <template v-if="board && selectedSite">
      <div class="net-row net-time" data-testid="net-source">
        <span>{{ board.warehouse }} · 在线 {{ online }}/{{ board.stations.length }}　{{ stamp(board.at) }} 更新 · 每 3 秒刷新</span>
        <span>模拟设备和包裹 · 未开放生产 · 与本机演练分开记录</span>
      </div>
      <p v-if="!board.writable" class="warning" data-testid="net-protected">当前只读，请联系管理员核对保护状态。</p>
      <aside v-if="runtime" class="net-health" :class="{paused}" data-testid="net-runtime" aria-label="中央服务与备份">
        <strong><i aria-hidden="true"></i>{{ runtimeNames[runtime.state] }}</strong>
        <span>上次备份<b>{{ stamp(runtime.last_success) }}</b></span>
        <span>下次检查<b>{{ stamp(runtime.next_due) }}</b></span>
        <span :class="{'net-warn': runtime.expires && runtime.expires - board.at <= 2592000}">
          证书到期<b>{{ stamp(runtime.expires) }}</b>
        </span>
        <p v-if="paused" role="alert">暂停新派单。请核对服务心跳和备份记录，保留各工位待传材料。</p>
        <p v-if="runtime.expires && runtime.expires - board.at <= 2592000" class="net-warn">证书已到期或距到期不足 31 天，请安排停机轮换。</p>
      </aside>
      <dl class="net-overview" data-testid="net-summary">
        <div><dt>未结告警工位</dt><dd :class="{'net-flag':affected}">{{ affected || '暂无' }}</dd></div>
        <div><dt>最早未结告警</dt><dd>{{ stamp(earliest) }}</dd></div>
        <div><dt>可派单工位</dt><dd>{{ free || '暂无' }}</dd></div>
        <div><dt>上次报告待传</dt><dd>{{ total }} 条事件</dd></div>
      </dl>
      <div class="net-stations" data-testid="net-sites">
        <button v-for="s in board.stations" :key="s.station" :aria-pressed="s.station===selected" class="net-site"
          :data-testid="'net-site-'+s.station" :disabled="writing" @click="choose(s.station)">
          <span class="net-row"><strong>{{ s.station }}</strong><span>{{ lanes[s.kind] }}</span></span>
          <span class="net-status" :class="{'net-muted':!s.device,'net-warn':s.device && (!s.online || s.health!=='OK' || s.pending)}">
            <i aria-hidden="true"></i>{{ paused && isFree(s) ? '暂停派单' : status(s) }}
          </span>
          <span class="net-row"><span>待传 {{ s.pending }} 条</span><span>{{ !s.device ? '未登记' : s.online ? '在线' : '未连接' }}</span></span>
        </button>
      </div>
      <div class="net-current" data-testid="net-focus">
        <div>
          <h3>{{ selected }} · {{ lanes[selectedSite.kind] }}工位</h3>
          <p>设备标识 {{ selectedSite.device ? selectedSite.device.slice(0,4) + '…' + selectedSite.device.slice(-6) : '未绑定' }}　最近心跳 {{ stamp(selectedSite.last) }}</p>
          <p v-if="!selectedSite.online" class="net-warn">未收到有效心跳，待传数无法反映当前工位情况。</p>
          <p v-else>工位领取任务后独占办理权。要转派，请先在原工位交回并确认已同步。</p>
        </div>
        <div class="net-assign">
          <label for="net-parcel">派至 {{ selected }}</label>
          <div class="net-actions">
            <input id="net-parcel" data-testid="net-parcel" v-model="parcel" maxlength="40" autocomplete="off" autocapitalize="characters"
              :disabled="locked || !!reviewing" placeholder="输入模拟包裹编号" aria-describedby="net-hint">
            <button class="solid" data-testid="net-assign"
              :disabled="locked || paused || !!reviewing || !isFree(selectedSite) || !valid || duplicate"
              @click="run('assign',{station:selected,parcel:mark})">中央派单</button>
          </div>
          <p id="net-hint" data-testid="net-guidance">{{ guidance }}</p>
        </div>
      </div>
      <div class="net-tabs" aria-label="联网记录">
        <button v-for="(title,name) in tabs" :key="name" :data-testid="'net-tab-'+name"
          :aria-pressed="name===tab" :disabled="writing" @click="switchTab(name)">{{ title }}<b v-if="name==='tasks'"> {{ tasks.length }}</b><b v-if="name==='alerts'"> {{ alerts.length }}</b></button>
      </div>
      <div v-if="reviewing" class="net-check" data-testid="net-review">
        <strong>{{ labels[reviewing.action] }} · {{ reviewing.target }}</strong>
        <input ref="input" v-model="reason" data-testid="net-reason" maxlength="120" aria-label="操作依据" autocomplete="off"
          :disabled="locked" @input="confirmed=false" placeholder="填写 4 至 120 字操作依据">
        <label class="net-cols">
          <input type="checkbox" data-testid="net-confirm" v-model="confirmed" :disabled="locked || !validReason">
          {{ checks[reviewing.action] }}
        </label>
        <div class="net-actions">
          <button class="solid" data-testid="net-submit" :disabled="locked || !validReason || !confirmed" @click="submit">确认{{ labels[reviewing.action] }}</button>
          <button data-testid="net-cancel" :disabled="writing" @click="cancel">取消</button>
        </div>
      </div>
      <template v-if="tab==='tasks'">
        <p v-if="!tasks.length" data-testid="net-empty">暂无在途任务。选择可派单的工位，输入新的模拟包裹编号。</p>
        <div v-for="j in tasks" :key="j.id" class="net-record net-row" :data-testid="'net-job-'+j.parcel">
          <div>
            <div class="net-cols">
              <strong>{{ j.parcel }} · {{ j.station }}</strong>
              <span class="net-stage" :class="{'net-warn':j.stage==='HOLD'}">{{ stages[j.stage] }}</span>
            </div>
            <p>{{ stamp(j.at) }}<span v-if="j.stage==='LEASED' || j.stage==='CAPTURING'"> · 由原工位继续办理或交回</span>
              <span v-if="j.stage==='HOLD'"> · 请到原设备核对实物、待传记录和签收</span></p>
          </div>
          <div class="net-actions" v-if="j.stage==='QUEUED' || j.stage==='RELEASED'">
            <button v-if="j.stage==='RELEASED'" data-testid="net-resume"
              :disabled="locked || !!reviewing || !isFree(sites.get(j.station)!)"
              @click="ask('resume',j.parcel+' · '+j.station,{job:j.id})">重新派至 {{ j.station }}</button>
            <button data-testid="net-transfer" :disabled="locked || !!reviewing || !spare(j)" @click="transfer(j)">
              {{ spare(j) ? '转派至 '+spare(j)!.station : '暂无同类空闲工位' }}
            </button>
          </div>
          <button v-if="j.stage==='HOLD'" data-testid="net-hold" :disabled="locked || !!reviewing"
            @click="ask('review',j.parcel+' · '+j.station,{job:j.id})">核对中断</button>
        </div>
      </template>
      <template v-if="tab==='alerts'">
        <p v-if="!alerts.length" data-testid="net-no-alerts">暂无未结告警。</p>
        <div v-for="a in alerts" :key="a.id" class="net-record" :data-testid="'net-alert-'+a.station+'-'+a.code">
          <div class="net-row">
            <div class="net-cols">
              <strong>{{ a.station }} · {{ explain(a.code)[0] }}</strong>
              <span class="net-stage" :class="{'net-warn':!a.cleared}">{{ a.cleared ? '已恢复，待复核' : '待排查' }}</span>
            </div>
            <div class="net-actions">
              <button data-testid="net-find" :disabled="writing" @click="choose(a.station)">查看工位</button>
              <button v-if="a.claimed!==actor" data-testid="net-claim" :disabled="locked || !!reviewing"
                @click="run('claim',{alert:a.id})">{{ a.claimed ? '接手告警' : '认领告警' }}</button>
              <button v-else data-testid="net-close" :disabled="locked || !!reviewing || !a.cleared" @click="resolve(a)">复核关闭</button>
            </div>
          </div>
          <p>{{ explain(a.code)[1] }}</p>
          <p>首次 {{ stamp(a.first) }}　{{ a.claimed ? '认领人 '+a.claimed : '待认领' }}</p>
        </div>
      </template>
      <template v-if="tab==='done'">
        <p v-if="!done.length" data-testid="net-no-receipts">暂无中央签收记录。</p>
        <div v-for="j in done.slice(0,limit)" :key="j.id" class="net-record" :data-testid="'net-receipt-'+j.parcel">
          <div class="net-row"><strong>{{ j.parcel }} · {{ j.station }}</strong><span>{{ stamp(j.at) }}</span></div>
          <p>模拟凭证编号 <code>{{ j.receipt }}</code></p>
        </div>
      </template>
      <template v-if="tab==='events'">
        <p v-if="!board.events.length">暂无操作记录。</p>
        <div v-for="(e,i) in board.events.slice(0,limit)" :key="i" class="net-record" data-testid="net-event">
          <div class="net-row"><strong>{{ e.station }} · {{ eventLabel(e.action) }}</strong>
            <span>{{ e.actor==='system' ? '系统' : e.actor }} · {{ stamp(e.at) }}</span>
          </div>
          <p>{{ eventDetail(e) }}</p>
        </div>
      </template>
      <button v-if="(tab==='events' && board.events.length>limit) || (tab==='done' && done.length>limit)"
        class="net-extra" data-testid="net-extra" @click="limit+=10">再看 10 条</button>
    </template>
  </div>
</section>
</template>
<style scoped src="./net.css"></style>
