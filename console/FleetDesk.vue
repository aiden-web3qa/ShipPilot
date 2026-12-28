<script setup lang="ts">
import { computed, nextTick, onMounted, onUnmounted, ref } from 'vue'
import { pollingAllowed, principal } from './identity'
import { localTime } from './manage'
import {
  actions, describe, devices, eventLabel, eventText, explain, kinds, readFleet, scenarios, serviceStates, stages, status,
  type Action, type Command, type Fleet, type Issue, type Job, type Scenario,
} from './fleet'

const open = ref(false)
const board = ref<Fleet>()
const feed = computed(() => board.value?.feed)
const selected = ref('ST-03')
const current = computed(() => board.value?.stations.find(s => s.station === selected.value))
const stations = computed(() => board.value?.stations || [])
const sites = computed(() => new Map(stations.value.map(s => [s.station,s])))
const issues = computed(() => (board.value?.alerts || []).filter(a => !a.closed))
const earliest = computed(() => issues.value.map(a => a.first).sort()[0])
const totalPending = computed(() => stations.value.reduce((sum,s) => sum + s.pending, 0))
const affected = computed(() => [...new Set(issues.value.map(a => a.station))].join('、'))
const standby = computed(() => stations.value.filter(s => !s.primary && s.ready && !s.busy).map(s => s.station).join('、'))
const active = computed(() => (board.value?.jobs || []).filter(j => j.stage !== 'DONE'))
const tabs = { jobs: '调度演练', alerts: '告警处理', history: '值班记录' }
const tab = ref<keyof typeof tabs>('jobs')
const limit = ref(10)
const parcel = ref('')
const scenario = ref<Scenario>('NORMAL')
const error = ref('')
const message = ref('')
const reading = ref(false)
const writing = ref(false)
const callback = ref<Command>()
const stale = ref(false)
const locked = computed(() => writing.value || !board.value?.writable || stale.value || !!callback.value)
const review = ref<{action:'transfer'|'review'|'close', args:Record<string,string>, label:string}>()
const reason = ref('')
const confirm = ref(false)
const reasonInput = ref<HTMLInputElement>()
const validReason = computed(() => {
  const note = reason.value.trim()
  return [...note].length >= 4 && [...note].length <= 120 && !/[\p{C}\p{Zl}\p{Zp}]|[^\S ]/u.test(note)
})
const cleanParcel = computed(() => parcel.value.trim().toUpperCase())
const validParcel = computed(() => /^[A-Z0-9][A-Z0-9-]{2,39}$/.test(cleanParcel.value))
const duplicate = computed(() => board.value?.jobs.some(j => j.parcel === cleanParcel.value))
const canAssign = computed(() => !locked.value && current.value?.ready && !current.value.busy && validParcel.value && !duplicate.value)
const actor = principal.value!.username
let serial = 0
let timer = 0
let seen = 0

function reset() {
  review.value = undefined
  reason.value = ''
  confirm.value = false
}
function close() {
  serial++
  open.value = false
  board.value = callback.value = undefined
  error.value = message.value = parcel.value = ''
  reading.value = writing.value = stale.value = false
  reset()
  window.clearInterval(timer)
}
function toggle() {
  if (open.value) return close()
  open.value = true
  seen = Date.now()
  void refresh()
  timer = window.setInterval(() => {
    if (document.hidden || writing.value || !pollingAllowed()) return
    if (Date.now() - seen > 12000) stale.value = true
    if (!reading.value) void refresh(true)
  }, 4000)
}
function visible() {
  if (!open.value || document.hidden || writing.value || !pollingAllowed()) return
  stale.value = true
  void refresh()
}
onMounted(() => document.addEventListener('visibilitychange', visible))
onUnmounted(() => {
  document.removeEventListener('visibilitychange', visible)
  close()
})
function choose(site: string) {
  selected.value = site
  scenario.value = 'NORMAL'
  parcel.value = ''
  reset()
}
function switchTab(name: keyof typeof tabs) {
  tab.value = name
  limit.value = 10
  reset()
}
function apply(data: Fleet) {
  const changed = board.value && board.value.revision !== data.revision
  if (changed && review.value) {
    reset()
    message.value = '值班记录有更新，请重新核对所选操作。'
  }
  board.value = data
  seen = Date.now()
  stale.value = false
  error.value = ''
}
function failure(e: unknown) {
  const issue = describe(e)
  error.value = issue.text
  stale.value = true
  if (issue.denied) {
    board.value = callback.value = undefined
    reset()
  }
  return issue
}
async function refresh(auto = false) {
  if (writing.value || !open.value) return
  const batch = ++serial
  reading.value = true
  if (!auto) message.value = ''
  try {
    const result = await readFleet()
    if (batch === serial) apply(result)
  } catch (e) {
    if (batch === serial) failure(e)
  } finally {
    if (batch === serial) reading.value = false
  }
}
async function send(cmd: Command) {
  if (!open.value || writing.value || (locked.value && cmd !== callback.value)) return
  const batch = ++serial
  writing.value = true
  reading.value = false
  error.value = message.value = ''
  try {
    const result = await readFleet(cmd)
    if (batch !== serial) return
    reset()
    callback.value = undefined
    apply(result)
    if (cmd.action === 'assign') parcel.value = ''
    if (cmd.action === 'scenario') scenario.value = 'NORMAL'
    if (cmd.action === 'transfer') choose(String(cmd.station))
    message.value = result.replayed ? '已查回原请求，没有重复办理。' : actions[cmd.action] + '已登记。'
  } catch (e) {
    if (batch !== serial) return
    const problem = failure(e)
    callback.value = problem.uncertain && !problem.denied ? cmd : undefined
    reset()
  } finally {
    if (batch === serial) writing.value = false
  }
}
function run(action: Action, params: Record<string,string>) {
  if (locked.value || !board.value) return
  void send({ action, ...params, id: crypto.randomUUID().replaceAll('-',''), revision: board.value.revision })
}
function ask(value: NonNullable<typeof review.value>) {
  reset()
  review.value = value
  void nextTick(() => reasonInput.value?.focus())
}
function transfer(job: Job) {
  const station = sites.value.get(job.station)?.standby
  if (station) ask({action:'transfer', args:{job:job.id, station}, label:job.parcel+'　'+job.station+' → '+station})
}
function resolve(alert: Issue) {
  ask({action:'close', args:{alert:alert.id}, label:alert.station+' · '+explain(alert.code)[0]})
}
function submit() {
  if (review.value && validReason.value && confirm.value)
    run(review.value.action, {...review.value.args, reason:reason.value.trim()})
}
</script>
<template>
<section class="fleet" data-testid="fleet" :aria-busy="writing">
  <div class="fl-row">
    <div class="fl-heading">
      <svg viewBox="0 0 32 32" width="34" height="34" fill="none" aria-hidden="true">
        <rect width="32" height="32" rx="8" fill="#e1f2ef"/>
        <path d="M6 8h20v13H6zM12 25h8m-4-4v4M9 15h3l2-4 4 7 2-4h3" stroke="#046b60" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"/>
      </svg>
      <div><h2>多工位值班台</h2><p>发货与退货主备调度 · 本机模拟</p></div>
    </div>
    <div class="fl-buttons">
      <button v-if="open" data-testid="fleet-refresh" :disabled="writing || (reading && !stale)" @click="refresh()">刷新看板</button>
      <button data-testid="fleet-toggle" :class="{solid:!open}" :disabled="writing" :aria-expanded="open"
        aria-controls="fleet-content" @click="toggle">{{ open ? '收起看板' : '打开多工位值班台' }}</button>
    </div>
  </div>
  <div v-if="open" id="fleet-content">
    <p v-if="error" class="warning" role="alert" data-testid="fleet-error">{{ error }}</p>
    <p v-else-if="stale" class="warning" role="alert">未取得最新监测结果，操作暂停。请刷新看板。</p>
    <p v-if="callback" class="warning" data-testid="fleet-uncertain">
      {{ actions[callback.action] }}结果待确认，先按相同请求号查回，勿重复派单。
      <button :disabled="writing" data-testid="fleet-retry" @click="send(callback)">按原请求重试</button>
    </p>
    <p v-else-if="message || writing || (!board && reading)" role="status" class="notice" data-testid="fleet-notice">
      {{ writing ? '正在核对指令…' : !board ? '正在读取工位状态…' : message }}
    </p>
    <template v-if="board && current">
      <div class="fl-row fl-time" data-testid="fleet-source">
        <span>{{ board.warehouse }} · {{ board.version }}　{{ localTime(board.at) }} 更新 · 每 4 秒刷新</span>
        <span>模拟调度，未现场签认。调度不会创建业务单、实际录制或签收。</span>
      </div>
      <p v-if="!board.writable" data-testid="fleet-protected" class="warning">当前只读，请联系管理员核对保护状态。</p>
      <dl class="fl-snapshot" data-testid="fleet-summary">
        <div><dt>受影响工位</dt><dd :class="{'fl-warn':issues.length}">{{ affected || '暂无异常' }}</dd></div>
        <div><dt>最早未结告警</dt><dd>{{ earliest ? localTime(earliest) : '无' }}</dd></div>
        <div><dt>可用备用台</dt><dd>{{ standby || '暂无' }}</dd></div>
        <div><dt>待核验包裹</dt><dd>{{ totalPending }} 件</dd></div>
      </dl>
      <div v-if="feed" class="fl-feed" data-testid="fleet-feed">
        <div class="fl-row">
          <strong>原片服务 ST-03 · {{ serviceStates[feed.state] }}</strong>
          <span>最后报告 {{ feed.at ? localTime(feed.at) : '无可用记录' }}</span>
        </div>
        <p v-if="feed.state==='UNAVAILABLE'" class="fl-warn">无法确认设备来源和作业状态，请检查本机原片服务。</p>
        <p v-else>
          上次报告为扫码称重{{ feed.serial_simulated ? '模拟' : '真机' }} · 双路相机{{ feed.camera_simulated ? '模拟' : '真机' }}
          · {{ feed.busy ? '作业中' : '未作业' }} · {{ feed.hold ? '中断待核对' : '无待核对中断' }}
          · 连接代次 {{ feed.epoch }} · 可用 {{ feed.free_mb }} MB
        </p>
        <p v-if="['STALE','OFFLINE','STOPPED'].includes(feed.state)" class="fl-warn">当前不能确认设备可用，请到原片服务窗口核对。</p>
      </div>
      <div class="fl-grid" data-testid="fleet-sites">
        <button v-for="s in stations" :key="s.station" :data-testid="'fleet-site-'+s.station" class="fl-tile"
          :aria-pressed="s.station === selected" :disabled="writing" @click="choose(s.station)">
          <span class="fl-row"><strong>{{ s.station }}</strong><span>{{ kinds[s.kind] }}{{ s.primary ? '主台' : '备用' }}</span></span>
          <span class="fl-status" :class="{'fl-warn':!s.ready || !s.online || s.scenario==='OFFLINE'}">
            <i aria-hidden="true"></i>{{ status(s) }}
          </span>
          <span class="fl-row"><span>待核验 {{ s.pending }}</span><span>余 {{ s.free_mb.toLocaleString() }} MB</span></span>
        </button>
      </div>
      <div class="fl-focus" data-testid="fleet-focus">
        <div>
          <h3>{{ current.station }}　{{ kinds[current.kind] }}{{ current.primary ? '主台' : '备用台' }}</h3>
          <p>负责人 {{ current.owner || '待安排' }}　本机采样心跳 {{ localTime(current.heartbeat) }}</p>
          <div class="fl-devices">
            <span>工作台模拟自检</span>
            <span v-for="(name,k) in devices" :key="k" :class="{'fl-warn':!current.online || !current.devices[k]}">
              {{ name }} {{ !current.online ? '待核对' : current.devices[k] ? '正常' : '异常' }}
            </span>
          </div>
          <p v-if="current.issues.length" class="fl-warn">{{ current.issues.map(k=>explain(k)[0]).join('、') }}。请查看告警处理。</p>
          <p v-else-if="current.scenario==='OFFLINE'" class="fl-warn">模拟心跳已暂停，超时后将告警。</p>
          <p v-else-if="issues.some(a=>a.station===selected)" class="fl-warn">信号已恢复，请在告警处理中认领并复核关闭。</p>
          <p v-else>{{ current.standby ? '可转派至 '+current.standby : '无其他同类空闲工位' }}</p>
        </div>
        <div class="fl-scenario">
          <span>故障演练 · {{ current.scenario==='NORMAL' ? '未注入故障' : scenarios[current.scenario] }}</span>
          <div class="fl-buttons">
            <select aria-label="选择模拟信号" data-testid="fleet-scenario" v-model="scenario" :disabled="locked || !!review">
              <option v-for="(label,key) in scenarios" :value="key" :key="key">{{ label }}</option>
            </select>
            <button :disabled="locked || !!review || scenario===current.scenario" data-testid="fleet-apply"
              @click="run('scenario',{station:selected,scenario})">应用模拟</button>
          </div>
          <p>停机类故障会中断本台演练。恢复信号后仍需复核告警。</p>
        </div>
      </div>
      <div class="fl-tabs" aria-label="值班内容">
        <button v-for="(name,key) in tabs" :key="key" :aria-pressed="tab===key" :disabled="writing"
          :data-testid="'fleet-tab-'+key" @click="switchTab(key)">{{ name }}
          <b v-if="key!=='history'" :class="{'fl-warn':key==='alerts' && issues.length}">{{ key==='jobs'?active.length:issues.length }}</b>
        </button>
      </div>
      <div v-if="review" class="fl-review" data-testid="fleet-review">
        <h3>{{ actions[review.action] }} · {{ review.label }}</h3>
        <input ref="reasonInput" v-model="reason" @input="confirm=false" data-testid="fleet-reason" aria-label="操作依据"
          placeholder="填写 4 至 120 字操作依据" maxlength="120" :disabled="locked">
        <label><input type="checkbox" data-testid="fleet-confirm" :disabled="locked || !validReason" v-model="confirm">
          {{ review.action==='close' ? '已核对工位和恢复情况，确认可以关闭此告警' :
             review.action==='review' ? '已核对实物和中断记录，确认未重复办理' : '已核对包裹与接收工位，确认转派' }}
        </label>
        <div class="fl-buttons">
          <button data-testid="fleet-submit" class="solid" :disabled="locked || !validReason || !confirm" @click="submit">确认{{ actions[review.action] }}</button>
          <button data-testid="fleet-cancel" :disabled="writing" @click="reset">取消</button>
        </div>
      </div>
      <template v-if="tab==='jobs'">
        <div class="fl-assignment">
          <label>派至 {{ current.station }}<input v-model="parcel" data-testid="fleet-parcel" :disabled="locked || !!review"
            maxlength="40" aria-label="模拟包裹编号" placeholder="输入模拟包裹编号" autocapitalize="characters"></label>
          <button class="solid" :disabled="!canAssign || !!review" data-testid="fleet-assign"
            @click="run('assign',{station:selected,parcel:cleanParcel})">派单演练</button>
        </div>
        <p data-testid="fleet-guidance">
          {{ !validParcel && parcel ? '请输入 3 至 40 位字母、数字或短横线，以字母或数字开头。' :
             duplicate ? '该编号已有任务，请核对现有进度，勿重复办理。' :
             !current.ready ? '当前工位暂停接单，请核对告警或改选同类工位。' :
             current.busy ? '工位已占用，完成当前作业后再派单。' : '仅使用测试编号，不要输入真实运单号。首次派单确定业务类型。' }}
        </p>
        <article v-for="j in active" :key="j.id" class="fl-entry fl-row" :data-testid="'fleet-job-'+j.parcel">
          <div>
            <strong>{{ j.parcel }}</strong> · {{ j.station }} · {{ kinds[j.kind] }}
            <p :class="{'fl-warn':j.stage==='HOLD'}">{{ stages[j.stage] }}　{{ j.actor }}　{{ localTime(j.at) }}</p>
            <p v-if="j.stage==='HOLD'" class="fl-warn">请先核对实物和中断记录，恢复后再开录或转派。</p>
          </div>
          <div class="fl-buttons">
            <template v-if="j.stage==='ASSIGNED'">
              <button data-testid="fleet-start" class="solid" :disabled="locked || !!review || !sites.get(j.station)?.ready" @click="run('start',{job:j.id})">模拟开录</button>
              <button data-testid="fleet-transfer" :disabled="locked || !!review || !sites.get(j.station)?.standby" @click="transfer(j)">
                {{ sites.get(j.station)?.standby ? '转派至 '+sites.get(j.station)?.standby : '暂无可转派工位' }}
              </button>
            </template>
            <button v-if="j.stage==='CAPTURING'" data-testid="fleet-finish" class="solid" :disabled="locked || !!review" @click="run('finish',{job:j.id})">完成演练</button>
            <button v-if="j.stage==='HOLD'" data-testid="fleet-hold" :disabled="locked || !!review"
              @click="ask({action:'review',args:{job:j.id},label:j.parcel+' · '+j.station})">核对中断</button>
          </div>
        </article>
        <p v-if="!active.length">暂无在办调度任务。</p>
        <details v-if="board.jobs.length>active.length">
          <summary>已完成的演练（{{ board.jobs.length-active.length }}）</summary>
          <p v-for="j in board.jobs.filter(j=>j.stage==='DONE')" :key="j.id">{{ j.parcel }} · {{ j.station }} · {{ localTime(j.at) }} · {{ j.actor }}</p>
        </details>
      </template>
      <template v-if="tab==='alerts'">
        <p v-if="!issues.length" data-testid="fleet-empty">当前没有未结告警。</p>
        <article v-for="a in issues" :key="a.id" class="fl-entry" :data-testid="'fleet-alert-'+a.station+'-'+a.code">
          <div class="fl-row">
            <strong><span class="fl-pill" :class="{recovered:a.cleared}">{{ a.cleared ? '待复核' : a.level==='STOP' ? '停机' : '预警' }}</span>
              {{ a.station }} · {{ explain(a.code)[0] }}</strong>
            <div class="fl-buttons">
              <button data-testid="fleet-find" :disabled="writing" @click="choose(a.station)">查看工位</button>
              <button v-if="a.claimed!==actor" data-testid="fleet-claim" :disabled="locked || !!review"
                @click="run('claim',{alert:a.id})">{{ a.claimed ? '接手告警' : '认领告警' }}</button>
              <button v-else data-testid="fleet-close" class="solid" :disabled="locked || !!review || !a.cleared"
                @click="resolve(a)">复核关闭</button>
            </div>
          </div>
          <p>{{ a.cleared ? '异常信号已消失。请核对恢复情况后关闭本条记录。' : explain(a.code)[1] }}</p>
          <p>负责人 {{ a.owner || '待安排' }}　{{ a.claimed ? '已认领 '+a.claimed : '待认领' }}　累计 {{ a.count }} 次</p>
          <p>首次 {{ localTime(a.first) }}　最近 {{ localTime(a.last) }}</p>
        </article>
        <details v-if="board.alerts.length>issues.length" data-testid="fleet-closed">
          <summary>已关闭告警（{{ board.alerts.length-issues.length }}）</summary>
          <p v-for="a in board.alerts.filter(a=>a.closed)" :key="a.id">{{ a.station }} · {{ explain(a.code)[0] }} · 首次 {{ localTime(a.first) }} · {{ a.claimed }}</p>
        </details>
      </template>
      <template v-if="tab==='history'">
        <p v-if="!board.events.length">暂无记录。</p>
        <article v-for="(e,index) in board.events.slice(0,limit)" :key="index" class="fl-entry" data-testid="fleet-event">
          <div class="fl-row"><strong>{{ e.station }} · {{ eventLabel(e.action) }}</strong><span>{{ e.actor==='system' ? '系统' : e.actor }} · {{ localTime(e.at) }}</span></div>
          <p>{{ eventText(e) }}</p>
        </article>
        <button v-if="board.events.length>limit" @click="limit+=10">再看 10 条</button>
      </template>
    </template>
  </div>
</section>
</template>

<style scoped src="./fleet.css"></style>
