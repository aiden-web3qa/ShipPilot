<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { request, type Site, type Lab } from './session'
import { duration, moment, supervisors, type Actor } from './shift'
import { groups, actions, modes, errors, type Rig, type Group, type Operation, type Channels } from './rig'
import RigProof from './RigProof.vue'

const sites: Record<Site, string> = { 'ST-03': '发货', 'RC-02': '退件' }
const site = ref<Site>('ST-03')
const actor = ref<Actor>('lead')
const channels = ref<Channels>(2)
const scene = ref<Record<Group, string>>({ io: 'NORMAL', video: 'NORMAL' })
const state = ref<Rig>()
const operation = ref('')
const busy = computed(() => operation.value !== '')
const error = ref('')
const notice = ref('')
const pin = ref('')
const left = ref(0)
const updated = ref('')
const expired = computed(() => state.value?.mode === 'EXPIRED' ||
  (['CHECKING','PENDING','APPROVED'].includes(state.value?.mode || '') && !left.value))
const starting = computed(() => state.value && (['IDLE','STOPPED','CHANGED'].includes(state.value.mode) || expired.value))
const checks = computed(() => state.value?.mode === 'CHECKING' && !expired.value)
const ready = computed(() => !busy.value && !!state.value && !state.value.shop_paused && !state.value.shift_blocked && !state.value.active)
const dirty = computed(() => checks.value && (['io','video'] as const).some(group => {
  const last = state.value?.[group]
  return !!last && last.scenario !== scene.value[group]
}))
const allowed = computed(() => state.value && !state.value.blocked && !expired.value)
const independent = computed(() => state.value?.requester && state.value.requester !== actor.value)
const count = computed(() => [state.value?.io, state.value?.video].filter(x => x?.passed && x.scenario === 'NORMAL').length)
let generation = 0
let deadline = 0
let timer = 0
let polling = false

function who(name: string | null) {
  if (!name) return '—'
  return name === 'lab-operator' ? '值班台' : supervisors[name as Actor] || name
}
async function auth() {
  const user = actor.value
  const lab: Lab = await request('/lab/state')
  if (!lab.auth[user]) throw Error('请从本机启动窗口重新进入。')
  return lab.auth[user]
}
function update(data: Rig) {
  if (data.station !== site.value || !data.simulated || data.production_open || data.field_signed) {
    state.value = undefined
    throw Error('未能确认模拟工位，请刷新。')
  }
  const old = state.value
  if (!old || data.batch !== old.batch) {
    channels.value = data.channels || 2
    scene.value = { io: data.io?.scenario || 'NORMAL', video: data.video?.scenario || 'NORMAL' }
  } else if (old.revision !== data.revision) {
    // Keep a staged selection for the other device when just one test finishes.
    for (const group of ['io', 'video'] as const) {
      if (data[group] && old[group]?.scenario !== data[group]?.scenario) scene.value[group] = data[group].scenario
    }
  }
  if (old?.revision !== data.revision) notice.value = ''
  state.value = data
  updated.value = new Date().toLocaleTimeString('zh-CN', { hour12: false })
  left.value = Math.max(0, data.remaining_s)
  deadline = performance.now() + left.value * 1000
}
async function load(id: number) {
  const url = '/rig/state?station=' + site.value
  const result: Rig = await request(url, await auth())
  if (id === generation) update(result)
}
async function poll() {
  if (busy.value || polling || document.hidden || !state.value) return
  const id = ++generation
  polling = true
  try { await load(id) }
  catch {
    if (id === generation) {
      state.value = undefined
      error.value = '未能刷新设备状态，请检查连接再点刷新。'
    }
  } finally { polling = false }
}
async function run(label: string, task: (id: number) => Promise<void>) {
  if (busy.value) return
  const id = ++generation
  operation.value = label
  error.value = notice.value = ''
  try { await task(id) }
  catch (e) {
    if (id !== generation) return
    const message = (e as Error).message
    error.value = errors[message.split(' ')[0]] || '请核对设备联调状态后重试。' + message
    try { await load(id) }
    catch { state.value = undefined }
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
function act(action: Operation, group?: Group) {
  const prior = state.value
  if (!prior || busy.value) return
  const extra = action === 'ARM' ? { channels: channels.value }
    : action === 'STOP' ? { batch: prior.batch }
    : group ? { group, scenario: scene.value[group] } : {}
  const body = { action, station: prior.station, revision: prior.revision, ...extra }
  const label = group === 'video' ? '正在并行编码、回读画面和核对补传…'
    : group === 'io' ? '正在读取扫码和称重报文…' : '正在更新批次…'
  void run(label, async id => {
    const result: Rig = await request('/rig/actions', await auth(), body)
    if (id !== generation) return
    update(result)
    if (action === 'STOP') notice.value = '设备批次已停用。重新接单须新建批次并复核。'
    if (action === 'APPROVE') notice.value = '设备校验已批准。请前往「工位作业」核对许可及试点状态。'
  })
}
function exportReport() {
  void run('正在准备记录…', async id => {
    const data = await request('/rig/report?station=' + site.value, await auth())
    if (id !== generation) return
    const report = data.report
    if (!report?.simulated || report.production_open !== false || report.field_signed !== false ||
        report.state?.station !== site.value || !/^[a-f0-9]{64}$/.test(data.fingerprint)) {
      throw Error('导出范围与模拟工位不一致。')
    }
    pin.value = data.fingerprint
    const link = document.createElement('a')
    link.href = URL.createObjectURL(new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' }))
    link.download = 'rig-' + site.value + '-v' + report.state.revision + '.json'
    link.click()
    setTimeout(() => URL.revokeObjectURL(link.href), 1500)
  })
}
onMounted(() => {
  void run('正在读取工位…', load)
  let ticks = 0
  timer = window.setInterval(() => {
    left.value = Math.max(0, Math.ceil((deadline - performance.now()) / 1000))
    if (++ticks % 5 === 0) void poll()
  }, 1000)
  document.addEventListener('visibilitychange', poll)
})
onUnmounted(() => {
  generation++
  clearInterval(timer)
  document.removeEventListener('visibilitychange', poll)
})
</script>

<template>
  <section class="rig">
    <div class="between">
      <div class="controls" role="group" aria-label="切换联调工位">
        <button v-for="(label, key) in sites" :key="key" :disabled="busy"
          :data-testid="'rig-site-' + key" :aria-pressed="site === key" @click="select(key, actor)">
          {{ label }} {{ key }}
        </button>
      </div>
      <div class="controls">
        <label>模拟身份
          <select data-testid="rig-actor" :value="actor" :disabled="busy"
            @change="select(site, ($event.target as HTMLSelectElement).value as Actor)">
            <option v-for="(label, key) in supervisors" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <button data-testid="rig-refresh" :disabled="busy" @click="run('正在刷新…', load)">刷新</button>
        <button data-testid="rig-export" :disabled="busy || !state" @click="exportReport">导出签名记录</button>
      </div>
    </div>
    <p v-if="pin">请另存 {{ site }} 本次导出的公钥指纹 <code data-testid="rig-pin">{{ pin }}</code></p>
    <p v-if="error" class="warning" role="alert">{{ error }}</p>
    <p v-if="operation || notice" class="notice" role="status">{{ operation || notice }}</p>
    <template v-if="state">
      <div class="overview" :class="{ held: !allowed }">
        <div class="between">
          <h2>WH1 仓 · {{ sites[site] }} {{ site }}</h2>
          <strong data-testid="rig-mode">{{ expired ? modes.EXPIRED : modes[state.mode] }}</strong>
        </div>
        <dl>
          <div><dt>设备门禁</dt><dd data-testid="rig-gate">{{ !allowed ? '暂停新单' : state.mode === 'IDLE' ? '未启用' : '校验通过' }}</dd></div>
          <div><dt>试录档位</dt><dd>{{ state.batch ? state.channels + ' 路' : '未选择' }}</dd></div>
          <div><dt>正常校验通过</dt><dd data-testid="rig-count">{{ count }} / 2 项</dd></div>
          <div><dt>批次剩余</dt><dd>{{ left ? duration(left) : '—' }}</dd></div>
        </dl>
      </div>
      <p>更新于 {{ updated }}。联调使用模拟报文与合成画面。试录档位只用于短时测试，工位作业仍录制主路和侧路。</p>
      <p v-if="state.shop_paused" class="warning">店铺已停用，请先到「值班台」确认原因。</p>
      <p v-if="state.shift_blocked" class="warning">请先到「首班值守」处理告警或完成交接。</p>
      <p v-if="state.active" class="warning">工位有在途包裹。请先完成该单的封存。</p>
      <template v-if="starting">
        <div class="controls space">
          <label>试录路数
            <select v-model.number="channels" data-testid="rig-channels" :disabled="busy">
              <option v-for="n in [2,3,4]" :key="n" :value="n">{{ n }} 路 · 1080p</option>
            </select>
          </label>
          <button class="solid" data-testid="rig-arm" :disabled="!ready" @click="act('ARM')">启动联调并停单</button>
        </div>
        <p>启动后，本工位暂停新单，原限量试点批次会停止。请在 15 分钟内完成两项正常校验和双人复核。过期需重测。</p>
      </template>
      <div v-else class="between space">
        <span class="sub">联调批次 <code>{{ state.batch }}</code></span>
        <button class="stop" data-testid="rig-stop" :disabled="busy" @click="act('STOP')">停用批次并停单</button>
      </div>
    </template>
  </section>

  <template v-if="state">
    <div class="pair">
      <section class="rig" v-for="(title, group) in groups" :key="group">
        <div class="between">
          <h2>{{ title }}</h2>
          <small v-if="state[group]" :class="{ bad: !state[group]?.passed }">
            {{ !state[group]?.passed ? '需复查' : state[group]?.scenario === 'NORMAL' ? '正常场景通过' : '请复测正常场景' }}
          </small>
        </div>
        <p>{{ group === 'io' ? '核对扫码枪和电子秤的绑定、报文分段及参考件误差。' : '逐路回读 1080p 试录文件，检查首帧、漏录、串单和时间偏差。' }}</p>
        <div v-if="checks" class="controls trial">
          <label>场景
            <select v-model="scene[group]" :disabled="!ready" :aria-label="title + '场景'" :data-testid="'rig-' + group + '-scenario'">
              <option v-for="(label, key) in state.scenarios[group]" :key="key" :value="key">{{ label }}</option>
            </select>
          </label>
          <button class="solid" :data-testid="'rig-' + group + '-check'" :disabled="!ready || !state.scenarios[group][scene[group]]"
            @click="act('CHECK', group)">{{ state[group] ? '重新校验' : '执行校验' }}</button>
        </div>
        <p class="warning" v-if="checks && state[group] && state[group]?.scenario !== scene[group]">已更改场景，请重新校验。下方仍为原结果。</p>
        <RigProof v-if="state[group]" :group="group" :result="state[group]!"
          :scene="state.scenarios[group][state[group]!.scenario] || state[group]!.scenario" />
        <p v-else>{{ state.batch ? '本批次尚无校验结果。' : '启动联调后可选择测试场景。' }}</p>
      </section>
    </div>

    <section class="rig" v-if="state.batch">
      <div class="between">
        <h2>批次复核</h2>
        <span class="sub" data-testid="rig-people">申请人 {{ who(state.requester) }}　复核人 {{ who(state.approver) }}</span>
      </div>
      <template v-if="checks">
        <p v-if="dirty || !state.eligible">两项都要在正常场景下通过。非正常场景只用于验证故障处理，不能用于申请。</p>
        <p v-else>两项正常校验均通过。请提交申请，再由另一位主管核对以上结果。</p>
        <button data-testid="rig-request" class="solid space" :disabled="!ready || dirty || !state.eligible" @click="act('REQUEST')">提交复核</button>
      </template>
      <template v-else-if="state.mode === 'PENDING' && !expired">
        <p>{{ independent ? '请核对工位、试录路数和两项结果，再确认模拟批次。' : '不能批准自己提交的申请，请切换至另一位主管。' }}</p>
        <button data-testid="rig-approve" class="solid space" :disabled="!ready || !independent" @click="act('APPROVE')">批准模拟批次</button>
      </template>
      <p v-else-if="state.mode === 'APPROVED' && !expired">本工位已通过模拟设备校验。开录仍需有效班次许可和试点准入，原限量批次需重新申请。</p>
      <p v-else>旧结果仅供查看。请新建批次，重新校验并提交复核。</p>
    </section>
    <section class="rig">
      <div class="between"><h2>最近操作</h2><small>版本 {{ state.revision }}</small></div>
      <div data-testid="rig-history">
        <p v-if="!state.recent.length">此工位尚无联调记录。</p>
        <div v-for="row in state.recent" :key="row.revision" class="entry">
          <span>{{ moment(row.at) }}</span>
          <b>{{ actions[row.action] || row.action }}<template v-if="row.info?.group"> · {{ groups[row.info.group] }}</template>
            <template v-if="row.info?.passed != null"> · {{ row.info.passed ? '通过' : '未通过' }}</template>
            <template v-if="row.info?.reason === 'SHIFT_BUSY'"> · 值守暂停</template>
            <template v-if="row.info?.reason === 'SHOP_PAUSED'"> · 店铺停用</template>
          </b>
          <span>{{ who(row.actor) }}</span><small>#{{ row.revision }}</small>
        </div>
      </div>
      <p>本机联调不会开放生产。退出前请分别导出两台工位的记录，并单独保存指纹。</p>
    </section>
  </template>
</template>

<style scoped>
.rig{min-width:0;overflow-wrap:anywhere;font-variant-numeric:tabular-nums}
.between,.controls,.entry{display:flex;align-items:center;gap:10px;flex-wrap:wrap;min-width:0}
.between{justify-content:space-between}
.rig button,.rig select{padding:8px 13px;max-width:100%;min-width:0;min-height:42px}
.rig label{min-width:0;max-width:100%;flex-wrap:wrap}
.rig select{border:1px solid #b4c4cd;background:#fff;color:#223e4e;font:inherit;border-radius:7px}
.rig select:focus-visible{outline:3px solid #dd963b;outline-offset:2px}
.rig button[aria-pressed=true]{background:var(--teal);border-color:var(--teal);color:#fff}
.sub,dt,.entry span{font-size:14px;color:var(--sub)}
.overview{margin-top:17px;padding:16px 20px;border-radius:9px;background:#f0f6f6}
.rig strong{color:var(--teal)}
.overview.held{background:#fff3e6}
.held strong{color:#913c12}
.stop{border-color:#ca8058;color:#953912}
.stop:hover{background:#fff4e9}
dl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:12px 0 0}
dd{margin:2px 0 0;font-size:17px;font-weight:600}
.entry{border-top:1px solid var(--edge);padding:10px 0;font-size:14px}
.entry b{flex:1}
.pair{display:grid;gap:18px;grid-template-columns:repeat(2,minmax(0,1fr))}
.trial{margin-top:16px}
@media(max-width:920px){.pair{grid-template-columns:1fr}}
@media(max-width:760px){
  dl{grid-template-columns:repeat(2,minmax(0,1fr))}
  .overview{padding:13px}
  .rig button,.rig select{font-size:14px;padding:8px}
  .between,.controls,.entry{gap:7px}
  .sub,dt,.entry span{font-size:13px}
  dd{font-size:15px}
  .entry span:first-child{width:100%}
}
</style>
