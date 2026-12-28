<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { request, type Site, type Lab } from './session'
import { alerts, duration, incidentLabels, moment, supervisors, type Actor } from './shift'
import { actions, causes, errors, groups, inScope, type Action, type Endurance, type Group, type Plan } from './endurance'
import EnduranceProof from './EnduranceProof.vue'

const sites = { 'ST-03': '发货', 'RC-02': '退件' }
const defaults = { orders_per_hour: 50, uplink_mbps: 24, free_gb: 160 }
const site = ref<Site>('ST-03')
const actor = ref<Actor>('lead')
const state = ref<Endurance>()
const tab = ref<Group>('model')
const scene = ref({ model: 'NORMAL', samples: 'NORMAL' })
const plan = ref<Plan>({ ...defaults })
const options = computed(() => ({
  orders_per_hour: plan.value.orders_per_hour,
  uplink_mbps: scene.value.model === 'SLOW_UPLINK' ? 1 : plan.value.uplink_mbps,
  free_gb: scene.value.model === 'LOW_DISK' ? 2 : plan.value.free_gb,
}))
const valid = computed(() => {
  const { orders_per_hour: orders, uplink_mbps: speed, free_gb: disk } = options.value
  return [orders, speed, disk].every(Number.isInteger) && orders >= 1 && orders <= 100 &&
    speed >= 1 && speed <= 100 && disk >= 2 && disk <= 1000
})
const operation = ref('')
const busy = computed(() => !!operation.value)
const error = ref('')
const notice = ref('')
const pin = ref('')
const updated = ref('')
const confirm = ref(false)
const snapshot = computed(() => state.value?.snapshot)
const result = computed(() => state.value?.[tab.value])
const stale = computed(() => tab.value === 'ledger' && state.value?.ledger_stale)
const changed = computed(() => {
  const previous = state.value?.model
  if (tab.value === 'samples') return state.value?.samples?.scenario !== scene.value.samples
  if (tab.value !== 'model' || !previous) return false
  return previous.scenario !== scene.value.model ||
    (Object.keys(options.value) as (keyof Plan)[]).some(key => previous.metrics.plan[key] !== options.value[key])
})
const mayAlert = computed(() => state.value?.can_alert && !state.value.incident &&
  !state.value.handover)
let version = 0
let timer = 0
let polling = false

function status(group: Group) {
  const record = state.value?.[group]
  if (!record) return '未执行'
  if (group === 'ledger') {
    if (state.value?.ledger_stale) return '待重查'
    if (state.value?.ledger?.metrics.checked === 0) return '暂无记录'
  }
  return record.passed ? '通过' : '未通过'
}
async function auth() {
  const user = actor.value
  const lab: Lab = await request('/lab/state')
  if (!lab.auth[user]) throw Error('请从本机启动窗口重新进入。')
  return lab.auth[user]
}
function update(data: Endurance) {
  if (!inScope(data, site.value)) {
    state.value = undefined
    throw Error('未能确认模拟工位，请刷新。')
  }
  const old = state.value
  if (!old) {
    scene.value = { model: data.model?.scenario || 'NORMAL', samples: data.samples?.scenario || 'NORMAL' }
    plan.value = { ...(data.model?.metrics.plan ?? defaults) }
    // The latest report stores effective settings. Do not carry forced fault values into a normal run.
    if (scene.value.model === 'SLOW_UPLINK') plan.value.uplink_mbps = defaults.uplink_mbps
    if (scene.value.model === 'LOW_DISK') plan.value.free_gb = defaults.free_gb
  }
  if (!old || old.revision !== data.revision || old.shift_revision !== data.shift_revision || !data.can_alert) {
    confirm.value = false
  }
  if (old?.revision !== data.revision || old?.shift_revision !== data.shift_revision) notice.value = ''
  state.value = data
  updated.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
}
async function load(id: number) {
  const data: Endurance = await request('/endurance/state?station=' + site.value, await auth())
  if (version === id) update(data)
}
async function poll() {
  if (busy.value || polling || document.hidden || !state.value) return
  polling = true
  const id = ++version
  try { await load(id) }
  catch {
    if (version === id) {
      state.value = undefined
      error.value = '未能更新本机状态，请检查连接后刷新。'
    }
  } finally { polling = false }
}
async function run(label: string, task: (id: number) => Promise<void>) {
  if (busy.value) return
  const id = ++version
  operation.value = label
  confirm.value = false
  error.value = notice.value = ''
  try { await task(id) }
  catch (e) {
    if (id !== version) return
    const message = (e as Error).message
    error.value = errors[message.split(' ')[0]] || '操作未完成，请核对工位和运行参数。' + message
    try { await load(id) }
    catch { if (id === version) state.value = undefined }
  } finally { operation.value = '' }
}
function select(next: Site, user: Actor) {
  if (busy.value) return
  state.value = undefined
  pin.value = ''
  site.value = next
  actor.value = user
  void run('正在读取工位…', load)
}
function act(action: Action) {
  const prior = state.value
  if (!prior || busy.value || (action === 'ALERT' && (!mayAlert.value || !confirm.value)) ||
      (action === 'MODEL' && !valid.value)) return
  const extra = action === 'ALERT' ? { shift_revision: prior.shift_revision }
    : action === 'MODEL' ? { scenario: scene.value.model, options: options.value }
    : action === 'SAMPLES' ? { scenario: scene.value.samples } : {}
  const body = { action, station: prior.station, revision: prior.revision, ...extra }
  void run('正在执行' + actions[action] + '…', async id => {
    const data: Endurance = await request('/endurance/actions', await auth(), body)
    if (version !== id) return
    update(data)
    if (action === 'ALERT') notice.value = '已登记告警，请前往「首班值守」认领处置。'
  })
}
function exportReport() {
  void run('正在生成签名记录…', async id => {
    const data = await request('/endurance/report?station=' + site.value, await auth())
    if (id !== version) return
    const report = data.report
    if (report?.simulated !== true || report.production_open !== false || report.field_signed !== false ||
        !inScope(report.state, site.value) || !data.signature || !/^[a-f0-9]{64}$/.test(data.fingerprint)) {
      throw Error('签名记录范围与当前模拟工位不符。')
    }
    pin.value = data.fingerprint
    const link = document.createElement('a')
    link.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
    link.download = 'endurance-' + site.value + '-v' + report.state.revision + '.json'
    link.click()
    setTimeout(() => URL.revokeObjectURL(link.href), 1500)
  })
}
onMounted(() => {
  void run('正在读取工位…', load)
  timer = window.setInterval(poll, 5000)
  document.addEventListener('visibilitychange', poll)
})
onUnmounted(() => {
  version++
  clearInterval(timer)
  document.removeEventListener('visibilitychange', poll)
})
</script>

<template>
  <section class="endurance">
    <div class="spread">
      <div class="controls" role="group" aria-label="切换工位">
        <button v-for="(label, key) in sites" :key="key" :disabled="busy"
          :data-testid="'endurance-site-' + key" :aria-pressed="site === key" @click="select(key, actor)">
          {{ label }} {{ key }}
        </button>
      </div>
      <div class="controls">
        <label>模拟身份
          <select data-testid="endurance-actor" :value="actor" :disabled="busy"
            @change="select(site, ($event.target as HTMLSelectElement).value as Actor)">
            <option v-for="(label, key) in supervisors" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <button data-testid="endurance-refresh" :disabled="busy" @click="run('正在刷新…', load)">刷新</button>
        <button data-testid="endurance-export" :disabled="busy || !state" @click="exportReport">导出签名记录</button>
      </div>
    </div>
    <p v-if="pin">请单独保存 {{ site }} 本次导出的公钥指纹 <code data-testid="endurance-pin">{{ pin }}</code></p>
    <p v-if="error" class="warning" role="alert">{{ error }}</p>
    <p v-if="operation || notice" class="notice" role="status">{{ operation || notice }}</p>
    <div v-if="state && snapshot" class="overview">
      <div class="spread">
        <h2 data-testid="endurance-station">{{ sites[site] }} {{ site }} · 本机队列</h2>
        <span class="sub">{{ updated }} 更新</span>
      </div>
      <dl>
        <div><dt>已封存</dt><dd>{{ snapshot.sealed }} 单</dd></div>
        <div><dt>已核验</dt><dd>{{ snapshot.verified }} 单</dd></div>
        <div><dt>待传</dt><dd>{{ snapshot.pending }} 单</dd></div>
        <div><dt>最长等待</dt><dd>{{ snapshot.pending ? duration(snapshot.oldest_s) : '—' }}</dd></div>
      </dl>
      <p v-if="snapshot.problems.length" class="bad">{{ snapshot.problems.map(key => alerts[key] || key).join('、') }}</p>
      <p v-if="snapshot.shop_paused" class="warning">店铺已暂停新增，请前往「值班台」核查。</p>
      <p v-if="state.incident" class="warning" data-testid="endurance-incident">
        {{ incidentLabels[state.incident.kind] }} · {{ moment(state.incident.at) }} 登记。工位已暂停新单，请在「首班值守」处理。
      </p>
      <p v-if="state.handover" class="warning">正在交接，请先在「首班值守」完成交接。</p>
      <div v-if="mayAlert" class="warning" data-testid="endurance-escalation">
        <div v-if="!confirm" class="spread">
          <span>核查发现异常。仅运行模拟不会暂停接单。</span>
          <button data-testid="endurance-alert" :disabled="busy" @click="confirm = true">转首班值守</button>
        </div>
        <div v-else @keydown.esc="confirm = false">
          <strong>确认登记「待传持续增长」告警？这会立即暂停本机 {{ sites[site] }} {{ site }} 的模拟新单，影响其他窗口。</strong>
          <p v-if="state.ledger?.metrics.checked && !state.ledger.passed && !state.ledger_stale">
            本机仍有待核对或差异项。登记后需处理并重新对账通过，再到「首班值守」复测和复工。
          </p>
          <div class="controls">
            <button data-testid="endurance-cancel" @click="confirm = false">取消</button>
            <button class="alarm" data-testid="endurance-confirm" @click="act('ALERT')">登记并暂停 {{ site }}</button>
          </div>
        </div>
      </div>
    </div>
    <p>模拟时钟加速运行，未验证真实网络、设备和跨班作业。H03 现场签认与生产放行仍关闭。</p>
  </section>
  <template v-if="state">
    <section class="endurance">
      <div class="choices" role="group" aria-label="切换核查项目">
        <button v-for="(label, key) in groups" :key="key" :aria-pressed="tab === key"
          :data-testid="'endurance-tab-' + key" :disabled="busy" @click="tab = key; confirm = false">
          {{ label }} <span>{{ status(key) }}</span>
        </button>
      </div>
      <p v-if="tab === 'model'">模拟断网 24 小时，复网后继续接单，检查跨班积压、补传速度和磁盘余量。</p>
      <p v-else-if="tab === 'samples'">单独生成一组设备与链路采样，检查采样间断、时钟跳变及字节收支。此处不使用负载模拟参数。</p>
      <p v-else>读取当前联调工位的封存文件、待传记录和回执。模拟负载不会写入本机队列。</p>
      <div class="inputs" :class="{ model: tab === 'model' }">
        <label v-if="tab !== 'ledger'">模拟场景
          <select v-model="scene[tab]" :data-testid="'endurance-' + tab + '-scenario'" :disabled="busy">
            <option v-for="(label, key) in state.scenarios[tab]" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <template v-if="tab === 'model'">
          <label>每小时单量
            <input type="number" min="1" max="100" v-model.number="plan.orders_per_hour" :disabled="busy" data-testid="endurance-orders">
          </label>
          <label>上行速度 (Mbps)
            <input v-if="scene.model === 'SLOW_UPLINK'" type="number" value="1" disabled>
            <input v-else type="number" min="1" max="100" v-model.number="plan.uplink_mbps" :disabled="busy" data-testid="endurance-speed">
          </label>
          <label>可用空间 (GB)
            <input v-if="scene.model === 'LOW_DISK'" type="number" value="2" disabled>
            <input v-else type="number" min="2" max="1000" v-model.number="plan.free_gb" :disabled="busy" data-testid="endurance-disk">
          </label>
        </template>
        <button class="solid" :data-testid="'endurance-' + tab + '-run'" :disabled="busy || (tab === 'model' && !valid)"
          @click="act(tab === 'model' ? 'MODEL' : tab === 'samples' ? 'SAMPLES' : 'LEDGER')">
          {{ tab === 'model' ? '运行模拟' : tab === 'samples' ? '核查采样' : '逐单对账' }}
        </button>
      </div>
      <p v-if="tab === 'model' && !valid" class="bad" data-testid="endurance-invalid">
        请输入整数。每小时 1 至 100 单，上行 1 至 100 Mbps，可用空间 2 至 1000 GB。
      </p>
      <template v-if="result">
        <p v-if="changed" class="warning" data-testid="endurance-changed">参数已变化，以下为上次结果，请重新执行。</p>
        <p v-if="stale" class="warning" data-testid="endurance-stale">本机队列已变化，下面的结果仅供追溯，请重新对账。</p>
        <div class="result" :data-testid="'endurance-' + tab + '-result'" aria-live="polite">
          <strong :class="{ bad: stale || !result.passed }">
            {{ tab === 'ledger' ? '本机对账' : state.scenarios[tab][result.scenario] }} · {{ status(tab) }}
          </strong>
          <p>{{ result.summary }}</p>
          <p v-if="result.issues.length && !(tab === 'ledger' && !state.ledger?.metrics.checked)" class="bad">{{ result.issues.map(key => causes[key] || key).join('、') }}</p>
        </div>
        <EnduranceProof :key="tab" :state="state" :group="tab" />
      </template>
    </section>
    <section class="endurance">
      <div class="spread"><h2>最近操作 · {{ site }}</h2><small>版本 {{ state.revision }}</small></div>
      <div data-testid="endurance-history">
        <p v-if="!state.recent.length">此工位尚无运行记录。</p>
        <div v-for="row in state.recent" :key="row.revision" class="entry">
          <span>{{ moment(row.at) }}</span>
          <b>{{ actions[row.action] || row.action }}
            <template v-if="row.info?.scenario && (row.action === 'MODEL' || row.action === 'SAMPLES')">
              · {{ state.scenarios[row.action === 'MODEL' ? 'model' : 'samples'][row.info.scenario] }}
            </template>
            <template v-if="row.action === 'LEDGER' && row.info?.summary?.startsWith('暂无封存记录')"> · 暂无记录</template>
            <template v-else-if="row.info?.passed != null"> · {{ row.info.passed ? '通过' : '未通过' }}</template>
            <span v-if="row.info?.summary" class="history-summary">{{ row.info.summary }}</span>
          </b>
          <span>{{ supervisors[row.actor] || row.actor }}</span><small>#{{ row.revision }}</small>
        </div>
      </div>
      <p>退出前请分别导出两个工位的签名记录。</p>
    </section>
  </template>
</template>

<style scoped>
.endurance{min-width:0;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.spread,.controls,.entry{display:flex;align-items:center;flex-wrap:wrap;gap:10px;min-width:0}
.spread{justify-content:space-between}
button,select,input{max-width:100%;min-width:0;min-height:42px;padding:8px 13px}
label{min-width:0;max-width:100%;flex-wrap:wrap}
select{font:inherit;color:#223e4e;background:#fff;border:1px solid #b4c4cd;border-radius:7px}
select:focus-visible{outline:3px solid #dd963b;outline-offset:2px}
button[aria-pressed=true]{background:var(--teal);border-color:var(--teal);color:#fff}
.sub,dt,.entry span{font-size:14px;color:var(--sub)}
.overview{margin-top:16px;padding:16px 20px;border-radius:9px;background:#f0f6f6}
.overview .controls{margin-top:9px}
.alarm{background:#923e13;color:white;border-color:#923e13}
dl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:12px 0 0}
dd{margin:0;font-size:17px;font-weight:600}
.choices{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.choices button{font-weight:600}
.choices span{font-weight:400;font-size:13px;margin-left:12px}
.inputs{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:end;gap:12px;margin-top:15px}
.inputs.model{grid-template-columns:minmax(180px,2fr) repeat(3,minmax(0,1fr)) auto}
.inputs label{display:grid;grid-template-columns:minmax(0,1fr);font-size:14px;color:var(--sub)}
.result{margin-top:18px;border-top:1px solid var(--edge);padding-top:14px}
.result strong:not(.bad){color:var(--teal)}
.result p{margin-top:3px}
.entry{border-bottom:1px solid var(--edge);padding:10px 0;font-size:14px}
.entry b{flex:1}
.history-summary{display:block;font-weight:400}
@media(max-width:860px){
  .inputs.model{grid-template-columns:repeat(3,minmax(0,1fr))}
  .inputs.model label:first-child,.inputs.model button{grid-column:1/-1}
}
@media(max-width:760px){
  dl{grid-template-columns:repeat(2,minmax(0,1fr))}
  .overview{padding:12px}
  button,select{font-size:14px;padding:7px}
  .choices,.spread,.entry,.controls{gap:6px}
  .choices span{display:block;margin-left:0}
  .entry span:first-child{width:100%}
  .sub,dt,.entry span{font-size:13px}
  dd{font-size:15px}
}
@media(max-width:550px){
  .inputs,.inputs.model{grid-template-columns:minmax(0,1fr);gap:8px}
  .inputs.model label:not(:first-child){grid-template-columns:1fr minmax(80px,38%)}
  .choices button{padding:6px 1px;font-size:13px}
}
</style>
