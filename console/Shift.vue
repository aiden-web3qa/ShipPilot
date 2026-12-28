<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { request, type Lab, type Site } from './session'
import {
  actions, alerts, duration, errors, incidentLabels, moment, pilotModes, supervisors,
  type Action, type Actor, type Archive, type Kind, type ShiftState,
} from './shift'
import ShiftProof from './ShiftProof.vue'

const stations: Record<Site, string> = { 'ST-03': '发货', 'RC-02': '退件' }
const station = ref<Site>('ST-03')
const actor = ref<Actor>('lead')
const state = ref<ShiftState>()
const current = computed(() => state.value?.incident)
const monitor = computed(() => state.value?.snapshot)
const transfer = computed(() => state.value?.handover)
const owner = computed(() => state.value?.owner === actor.value)
const kind = ref<Kind>('CAMERA')
const scenario = ref('NORMAL')
const busy = ref(false)
const failure = ref('')
const note = ref('')
const pin = ref('')
const archive = ref<Archive>()
const archiveError = ref(false)
const left = ref(0)
const now = ref('')
const canWork = computed(() => !busy.value && !transfer.value && !monitor.value?.shop_paused)
const canCheck = computed(() => canWork.value && !monitor.value?.active && current.value?.claimed === actor.value)
const canResume = computed(() => canWork.value && !!current.value?.check?.passed && left.value > 0
  && current.value.scenario === 'NORMAL' && !monitor.value?.problems.length
  && !!current.value.claimed && actor.value !== current.value.claimed && !monitor.value?.active && !monitor.value?.pending)
let timer = 0
let deadline = 0
let generation = 0
let archiveRequest = 0
let polling = false

async function auth() {
  const user = actor.value
  const lab: Lab = await request('/lab/state')
  if (!lab.auth[user]) throw Error('当前模拟身份不可用，请重新打开联调台。')
  return lab.auth[user]
}
function update(data: ShiftState) {
  if (data.station !== station.value) throw Error('工位不符，请重新选择工位。')
  if (current.value?.id !== data.incident?.id || current.value?.claimed !== data.incident?.claimed) {
    scenario.value = 'NORMAL'
  }
  if (data.incident) kind.value = data.incident.kind
  if (state.value?.revision !== data.revision) note.value = ''
  state.value = data
  left.value = data.incident?.remaining_s || 0
  deadline = performance.now() + left.value * 1000
  now.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
}
async function load(id: number) {
  const data: ShiftState = await request('/shift/state?station=' + station.value, await auth())
  if (id === generation) update(data)
}
async function loadArchive() {
  const id = ++archiveRequest
  archiveError.value = false
  try {
    const result: Archive = await request('/shift/chain', await auth())
    if (id === archiveRequest) archive.value = result
  } catch {
    if (id === archiveRequest) {
      archive.value = undefined
      archiveError.value = true
    }
  }
}
async function poll() {
  if (busy.value || polling || !state.value || document.hidden) return
  const id = ++generation
  polling = true
  try { await load(id) }
  catch {
    if (id === generation) {
      state.value = undefined
      failure.value = '无法更新工位状态，已停止操作。请检查本机服务，再点刷新。'
    }
  } finally { polling = false }
}
async function run(command: (id: number) => Promise<void>) {
  if (busy.value) return
  const id = ++generation
  busy.value = true
  failure.value = note.value = ''
  try { await command(id) }
  catch (e) {
    if (id !== generation) return
    const message = (e as Error).message
    failure.value = errors[message.split(' ')[0]] || ('请核对最新记录后再试。' + message)
    try { await load(id) }
    catch { state.value = undefined }
  } finally { busy.value = false }
}
function select(site: Site, user: Actor) {
  if (busy.value) return
  if (site !== station.value) {
    kind.value = 'CAMERA'
    pin.value = ''
  }
  if (user !== actor.value) {
    archive.value = undefined
    actor.value = user
    void loadArchive()
  }
  station.value = site
  state.value = undefined
  void run(load)
}
function act(action: Action) {
  const before = state.value
  if (!before) return
  const extra = action === 'ALERT' ? { kind: kind.value } : action === 'CHECK' ? { scenario: scenario.value } : {}
  const body = { action, station: before.station, revision: before.revision, ...extra }
  void run(async (id) => {
    const data: ShiftState = await request('/shift/actions', await auth(), body)
    if (id !== generation) return
    update(data)
    if (action === 'RESUME') note.value = '本次告警已解除。原限量批次不会恢复，请在「试点演练」建新批次并复核九项。'
    else if (action === 'ACCEPT' && data.incident) note.value = '已接班。请新负责人重新认领告警并复测。'
    else note.value = '已记录本次操作 · ' + actions[action]
  })
}
function exportReport() {
  void run(async (id) => {
    const data = await request('/shift/report?station=' + station.value, await auth())
    if (id !== generation) return
    if (data.report.state.station !== station.value) throw Error('导出记录与工位不符。')
    pin.value = data.fingerprint
    const a = document.createElement('a')
    a.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
    a.download = 'shift-' + station.value + '-v' + data.report.state.revision + '.json'
    a.click()
    setTimeout(() => URL.revokeObjectURL(a.href), 1500)
  })
}
onMounted(() => {
  void run(load)
  void loadArchive()
  let ticks = 0
  timer = window.setInterval(() => {
    left.value = Math.max(0, Math.ceil((deadline - performance.now()) / 1000))
    if (++ticks % 5 === 0) void poll()
  }, 1000)
  document.addEventListener('visibilitychange', poll)
})
onUnmounted(() => {
  generation++
  archiveRequest++
  clearInterval(timer)
  document.removeEventListener('visibilitychange', poll)
})
</script>

<template>
  <section class="shift">
    <div class="lineup">
      <div class="controls" role="group" aria-label="切换工位">
        <button v-for="(title, site) in stations" :key="site" :disabled="busy"
          :data-testid="'shift-site-' + site" :aria-pressed="station === site" @click="select(site, actor)">
          {{ title }} {{ site }}
        </button>
      </div>
      <div class="controls">
        <label>模拟身份
          <select :value="actor" data-testid="shift-actor" :disabled="busy"
            @change="select(station, ($event.target as HTMLSelectElement).value as Actor)">
            <option v-for="(title, user) in supervisors" :value="user" :key="user">{{ title }}</option>
          </select>
        </label>
        <button data-testid="shift-refresh" :disabled="busy" @click="run(load)">刷新</button>
        <button data-testid="shift-export" :disabled="busy || !state" @click="exportReport">导出签名记录</button>
      </div>
    </div>
    <p v-if="failure" role="alert" class="warning">{{ failure }}</p>
    <p v-if="busy || note" class="notice" role="status">{{ busy ? '正在核对值守记录…' : note }}</p>
    <p v-if="pin">请单独保存本次导出的公钥指纹 <code data-testid="shift-pin">{{ pin }}</code></p>
    <template v-if="state && monitor">
      <div class="overview" :class="{ stopped: state.blocked }">
        <div class="lineup">
          <h2>WH1 仓 · {{ stations[station] }} {{ station }}</h2>
          <strong data-testid="shift-blocked">
            {{ current ? '告警中，暂停新单' : transfer ? '交接中，暂停新单' : state.blocked ? '值守已暂停新单' : '值守未拦截' }}
          </strong>
        </div>
        <dl class="stats">
          <div><dt>最早异常</dt><dd>{{ current ? moment(current.at) : '暂无告警' }}</dd></div>
          <div><dt>当班负责人</dt><dd data-testid="shift-owner">{{ supervisors[state.owner] }}</dd></div>
          <div><dt>备用台 · 待确认</dt><dd>{{ state.fallback }}</dd></div>
          <div><dt>封存待核验</dt><dd>{{ monitor.pending }} 单</dd></div>
        </dl>
      </div>
      <dl class="counters">
        <div><dt>在途</dt><dd>{{ monitor.active }}</dd></div>
        <div><dt>候单</dt><dd>{{ monitor.waiting }}</dd></div>
        <div><dt>已封存</dt><dd>{{ monitor.sealed }}</dd></div>
        <div><dt>已核验</dt><dd>{{ monitor.verified }}</dd></div>
        <div><dt>最久待核验</dt><dd>{{ monitor.pending ? duration(monitor.oldest_s) : '—' }}</dd></div>
        <div><dt>剩余磁盘</dt><dd>{{ monitor.free_mb.toLocaleString() }} MB</dd></div>
      </dl>
      <p>更新于 {{ now }} · 试点状态为{{ pilotModes[monitor.pilot_mode] || monitor.pilot_mode }}。开录还需有效工位许可及店铺、试点准入。备用台只作提示，未自动转单。</p>
      <p v-if="monitor.shop_paused" class="warning">店铺已暂停新增。可先登记告警，再到「值班台」核实原因。</p>
      <p v-if="monitor.problems.length" class="warning">复工前请先处理工位异常 · {{ monitor.problems.map(code => alerts[code] || code).join('、') }}</p>
      <details v-if="monitor.discrepancies.length">
        <summary>需复核的材料编号（{{ monitor.discrepancies.length }}）</summary>
        <p v-for="ref in monitor.discrepancies" :key="ref"><code>{{ ref }}</code></p>
      </details>
    </template>
  </section>

  <template v-if="state && monitor">
    <section class="shift">
      <div class="lineup">
        <h2>告警处置</h2>
        <div class="controls">
          <select v-model="kind" data-testid="shift-kind" aria-label="模拟告警" :disabled="busy || !!current">
            <option v-for="(title, key) in incidentLabels" :key="key" :value="key">{{ title }}</option>
          </select>
          <button class="alarm" data-testid="shift-alert" :disabled="busy" @click="act('ALERT')">
            {{ current ? '追加同类告警' : '模拟告警并停单' }}
          </button>
        </div>
      </div>
      <p v-if="!current">仅暂停所选工位的新单，在途包裹仍可封存。告警须由当班主管认领和复测，另一位主管确认后才能解除。</p>
      <template v-else>
        <div class="incident" data-testid="shift-incident">
          <h3>{{ incidentLabels[current.kind] }} · 累计 {{ current.times }} 次</h3>
          <p>{{ current.action }}</p>
          <p>{{ supervisors[current.by] }} 登记 · {{ current.claimed ? supervisors[current.claimed] + ' 已认领' : '等待' + supervisors[state.owner] + '认领' }}。追加同类告警会使原复测失效。</p>
          <details v-if="current.affected.length">
            <summary>首次告警时最近的材料编号（{{ current.affected.length }}）</summary>
            <p v-for="ref in current.affected" :key="ref"><code>{{ ref }}</code></p>
          </details>
        </div>
        <p v-if="transfer" class="warning">请先在下方完成交接或撤回交班，再继续处理告警。</p>
        <p v-if="monitor.active">请先在「工位作业」封存在途包裹，再开始复测。</p>
        <div class="controls space" v-if="!current.claimed">
          <button class="solid" data-testid="shift-claim" :disabled="!canWork || !owner" @click="act('CLAIM')">认领告警</button>
          <span v-if="!owner">请切换到{{ supervisors[state.owner] }}。</span>
        </div>
        <template v-else>
          <div class="controls space">
            <label>复测场景
              <select v-model="scenario" data-testid="shift-scenario" :disabled="!canCheck">
                <option v-for="(title, key) in state.scenarios" :key="key" :value="key">{{ title }}</option>
              </select>
            </label>
            <button class="solid" data-testid="shift-check" :disabled="!canCheck || !state.scenarios[scenario]" @click="act('CHECK')">执行复测</button>
          </div>
          <p v-if="actor !== current.claimed && (!current.check?.passed || !left)">请由{{ supervisors[current.claimed] }}执行复测。</p>
          <ShiftProof v-if="current.check" :result="current.check" :kind="current.kind"
            :scene="state.scenarios[current.scenario || ''] || current.scenario || '未记录场景'" />
          <p v-if="current.check?.passed && current.scenario !== 'NORMAL'" class="warning">请先选择正常复测，才能申请复工。</p>
          <p v-else-if="current.check?.passed && left">复测结果将在 {{ duration(left) }} 后失效，请由{{ current.claimed === 'lead' ? '主管乙' : '主管甲' }}核对上方记录并确认复工。</p>
          <p v-else-if="current.check?.passed" class="warning">五分钟复核期已过，请认领人重新复测。</p>
          <p v-else-if="current.check">核对异常原因后，选择正常场景重新复测。</p>
          <p v-if="monitor.pending" class="warning">本机仍有 {{ monitor.pending }} 单待核验。复工前请前往「封存与签收」核对。</p>
          <div class="controls space">
            <button class="solid" data-testid="shift-resume" :disabled="!canResume" @click="act('RESUME')">确认复工</button>
            <span>原限量批次保持停止，需重新申请。</span>
          </div>
        </template>
      </template>
    </section>

    <section class="shift">
      <div class="lineup">
        <h2>班次交接</h2>
        <template v-if="transfer">
          <button data-testid="shift-cancel" :disabled="busy || !owner || monitor.shop_paused" @click="act('CANCEL')">撤回交班</button>
          <button data-testid="shift-accept" class="solid" :disabled="busy || actor !== transfer.to || monitor.shop_paused" @click="act('ACCEPT')">确认接班</button>
        </template>
        <button v-else data-testid="shift-handover" :disabled="!canWork || !owner || !!monitor.active" @click="act('HANDOVER')">发起交班并暂停新单</button>
      </div>
      <p v-if="transfer">{{ moment(transfer.at) }}，{{ supervisors[transfer.from] }} 发起交班。请切换到{{ supervisors[transfer.to] }}，核对工位状态、在途及待核验单量后接班。</p>
      <p v-else>由{{ supervisors[state.owner] }}交班，另一位主管接班。交接期间暂停本工位新单，不会签发班次许可。</p>
      <p v-if="monitor.active">请先封存所有在途包裹，再发起交班。</p>
      <p v-if="current" class="warning">当前告警会移交给新负责人，接班后须重新认领和复测。</p>
      <div class="lineup recent"><h3>最近操作</h3><small>版本 {{ state.revision }}</small></div>
      <div data-testid="shift-history">
        <p v-if="!state.recent.length">暂无值守记录。</p>
        <div v-for="row in state.recent" :key="row.revision" class="entry">
          <span>{{ moment(row.at) }}</span>
          <b>{{ actions[row.action] || row.action }}<template v-if="row.info?.kind"> · {{ incidentLabels[row.info.kind] }}</template>
            <template v-if="row.info?.result"> · {{ row.info.result.passed ? '通过' : '未通过' }}</template>
          </b>
          <span>{{ supervisors[row.actor] || row.actor }}</span><small>#{{ row.revision }}</small>
        </div>
      </div>
      <p>仅供本机模拟。退出前请分别导出两个工位的签名记录，现场放行保持关闭。</p>
    </section>
  </template>

  <section class="shift" data-testid="shift-chain">
    <div class="lineup">
      <h2>跨岗联调存档</h2>
      <button v-if="archiveError" :disabled="busy" @click="loadArchive">重读存档</button>
      <strong v-if="archive" :class="{ problem: !archive.passed }">{{ archive.passed ? '模拟通过' : '待复查' }}</strong>
    </div>
    <p>以下记录来自独立测试环境中的一笔样例，与上方工位当前的订单和告警分开记录。</p>
    <template v-if="archive">
      <p>{{ moment(archive.at) }} · {{ archive.summary }}</p>
      <details v-for="item in archive.steps" :key="item.id" :data-testid="'shift-step-' + item.id">
        <summary><b>{{ item.id }}　{{ item.role }}</b> · {{ item.title }}
          <strong :class="{ problem: !item.passed }">{{ item.passed ? '通过' : '待复查' }}</strong>
        </summary>
        <p>{{ item.summary }}</p>
        <pre>{{ JSON.stringify(item.metrics, null, 2) }}</pre>
      </details>
      <p v-for="line in archive.limitations" :key="line">{{ line }}</p>
      <details><summary>核对批次与追溯标识</summary>
        <p>批次 {{ archive.run_id }} · {{ archive.version }}</p>
        <p>SHA-256　<code>{{ archive.sha256 }}</code></p>
        <pre>{{ JSON.stringify(archive.trace, null, 2) }}</pre>
      </details>
    </template>
    <p v-else-if="archiveError" class="warning">暂时无法核对存档，未计入通过。请核对存档文件及校验值后重试。</p>
    <p v-else>正在读取跨岗记录…</p>
  </section>
</template>

<style scoped>
.shift{overflow-wrap:anywhere;min-width:0;font-variant-numeric:tabular-nums}
.lineup,.controls,.entry{display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:0}
.lineup{justify-content:space-between}
.shift button,.shift select{padding:8px 13px;max-width:100%;min-width:0;min-height:42px}
.shift label{min-width:0;max-width:100%;flex-wrap:wrap}
.shift select{border:1px solid #b4c4cd;background:#fff;color:#223e4e;font:inherit;border-radius:7px}
.shift select:focus-visible{outline:3px solid #dd963b;outline-offset:2px}
.shift button[aria-pressed=true]{background:var(--teal);border-color:var(--teal);color:#fff}
.controls span,dt,.entry span{font-size:14px;color:var(--sub)}
.overview,.incident{margin-top:17px;padding:16px 20px;border-radius:9px;background:#f0f6f6}
.shift strong{color:var(--teal)}
.overview.stopped,.incident{background:#fff3e6}
.stopped strong,.incident h3,.shift .problem{color:#913c12}
.alarm{border-color:#ca8058;color:#953912}
.alarm:hover{background:#fff4e9}
dl{display:grid;gap:10px;margin:14px 0 0}
.stats{grid-template-columns:1.3fr 1fr 1fr 1fr}
.counters{grid-template-columns:repeat(4,minmax(0,1fr)) 1.4fr 1.4fr;padding:0 20px 12px;border-bottom:1px solid var(--edge)}
dd{margin:2px 0 0;font-size:17px;font-weight:600}
.recent{margin:22px 0 8px}
.entry{border-top:1px solid var(--edge);padding:10px 0;font-size:14px}
.entry b{flex:1}
summary strong{margin-left:14px}
@media(max-width:760px){
  .stats,.counters{grid-template-columns:repeat(2,minmax(0,1fr))}
  .overview,.incident{padding:13px}
  .counters{padding-inline:13px}
  .shift button,.shift select{font-size:14px;padding:8px}
  .lineup,.controls,.entry{gap:7px}
  dt,.controls span,.entry span{font-size:13px}
  dd{font-size:15px}
  .entry span:first-child{width:100%}
}
</style>
