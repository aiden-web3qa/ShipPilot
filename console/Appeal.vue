<script setup lang="ts">
import {principal,secure,can} from './identity'
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { request } from './session'
import { moment, supervisors, type Actor } from './shift'
import {
  activities, blob, commands, draftFor, identity, message, post, preview, sameCase, save, stage,
  type Action, type Appeal, type Draft, type Index, type Material, type Scenario,
} from './appeal'
import AppealEditor from './AppealEditor.vue'
import AppealReading from './AppealReading.vue'
import AppealDelivery from './AppealDelivery.vue'

const tabs = { edit: '证据首页', read: '五秒读图', send: '审批与交付' }
const tab = ref<keyof typeof tabs>('edit')
const index = ref<Index>()
const props = defineProps<{focusId?:string}>()
const selected = ref(props.focusId ? 'CASE/' + props.focusId : 'DEMO-FULL')
const actor = ref<Actor>((principal.value?.username||'lead') as Actor)
const record = ref<Appeal>()
const draft = ref<Draft>()
const reading = ref(false)
const operation = ref('')
const busy = computed(() => !!operation.value || reading.value)
const error = ref('')
const notice = ref('')
const pin = ref('')
const dirty = computed(() => !!record.value && !!draft.value &&
  JSON.stringify(draft.value) !== JSON.stringify(draftFor(record.value)))
const history = computed(() => record.value?.history.slice().sort((a, b) => b.revision - a.revision) || [])
let version = 0
let polling = false
let timer = 0
let stopped = false

function clear() {
  pin.value = ''
  record.value = draft.value = undefined
}
function update(data: Appeal) {
  if (stopped) return
  if (!sameCase(data, selected.value)) {
    clear()
    throw Error('申诉材料与所选模拟案件不符，已停止显示。')
  }
  if (!record.value || record.value.revision !== data.revision || record.value.reference !== data.reference ||
      record.value.status !== data.status || record.value.preview !== data.preview) {
    pin.value = ''
    draft.value = draftFor(data)
  }
  record.value = data
}
async function load(id: number, list = true) {
  const auth = await identity(actor.value)
  if (list) {
    const data: Index = await request('/appeal/cases', auth)
    if (id !== version) return
    index.value = data
    if (!data.cases.some(row => row.id === selected.value)) {
      clear()
      if (props.focusId) throw Error('此案不可见，请返回案件列表重新选择。')
      selected.value = data.cases[0]?.id || ''
      tab.value = 'edit'
    }
  }
  if (!selected.value || id !== version) return
  const state = await request('/appeal/state?case_id=' + encodeURIComponent(selected.value), auth)
  if (id !== version) return
  const prior = record.value
  update(state)
  if (prior && (prior.revision !== state.revision || prior.status !== state.status))
    notice.value = '此案在其他窗口发生变化，已显示最新版本，请重新核对。'
}
async function poll() {
  if (busy.value || polling || document.hidden || stopped || !record.value) return
  polling = true
  const id = ++version
  try { await load(id, false) }
  catch (e) { if (id === version) { clear(); error.value = message(e) } }
  finally { polling = false }
}
async function run(label: string, task: (id: number) => Promise<void>) {
  if (busy.value || stopped) return
  const id = ++version
  operation.value = label
  error.value = notice.value = ''
  try { await task(id) }
  catch (e) {
    if (version !== id) return
    error.value = message(e)
    try { await load(id) }
    catch { if (version === id) clear() }
  } finally { operation.value = '' }
}
function select(next: string, user: Actor) {
  if (busy.value) return
  if (next !== selected.value) tab.value = 'edit'
  clear()
  actor.value = user
  selected.value = next
  void run('正在读取案件…', load)
}
function act(action: Action, scenario?: Scenario) {
  const state = record.value
  if (!state || !draft.value || busy.value || (dirty.value && action !== 'BUILD')) return
  const params = action === 'BUILD' ? { ...draft.value } : action === 'SUBMIT' ? { scenario } : action === 'APPROVE' ? { reviewed_sha256: state.zip_sha256 } : {}
  const body = { case_id: state.id, revision: state.revision, action, ...params }
  void run('正在' + commands[action] + '…', async id => {
    const data: Appeal = await post('actions', actor.value, body)
    if (id !== version) return
    update(data)
    if (action === 'CORRECT' || action === 'REJECT') tab.value = 'edit'
    notice.value = data.message || '当前进度为「' + stage[data.status] + '」。'
  })
}
function printable() {
  const state = record.value
  if (!state || busy.value || dirty.value || !state.preview) return
  void run('正在核对打印稿…', async id => {
    const file = await preview(state, actor.value, 'summary.pdf')
    if (id !== version) return
    save(file, 'preview-' + state.reference + '.pdf')
    notice.value = '已保存脱敏打印稿，仅供内部核对。交付请使用审批后的材料。'
  })
}
function download(file: Material) {
  const state = record.value
  if (!state || busy.value || dirty.value) return
  const body = { case_id: state.id, revision: state.revision, name: file.name }
  void run('正在申请短期授权并核对文件…', async id => {
    const grant = await post('grant', actor.value, body)
    if (id !== version) return
    const payload = await blob('/appeal/download/' + encodeURIComponent(grant.token), actor.value, file.sha256)
    if (id !== version) return
    save(payload, file.name)
    notice.value = '已核对 ' + file.name + ' 的文件摘要。下载后仍需单独模拟提交并核查回执。'
  })
}
function report() {
  const state = record.value
  if (!state || dirty.value) return
  void run('正在核查记录…', async id => {
    const doc = await request('/appeal/report?case_id=' + encodeURIComponent(state.id), await identity(actor.value))
    if (id !== version) return
    if (!doc.report || !doc.signature || doc.fingerprint !== state.fingerprint || !/^[a-f0-9]{64}$/.test(doc.fingerprint))
      throw Error('记录签名或公钥指纹不符，已停止导出。')
    pin.value = doc.fingerprint
    save(new Blob([JSON.stringify(doc, null, 2)], { type: 'application/json' }), 'appeal-v' + state.revision + '.json')
  })
}
function readingActive(active: boolean) {
  if (active) { version++; error.value = notice.value = '' }
  reading.value = active
}
function choose(k: keyof typeof tabs) {
  if (busy.value) return
  tab.value = k
  notice.value = error.value = ''
}
onMounted(() => {
  void run('正在读取案件…', load)
  timer = window.setInterval(poll, 10000)
  document.addEventListener('visibilitychange', poll)
})
onUnmounted(() => {
  stopped = true
  version++
  clearInterval(timer)
  document.removeEventListener('visibilitychange', poll)
})
</script>

<template>
  <section class="appeal">
    <div class="bar-row">
      <label class="case-field">售后案件
        <select :value="selected" :disabled="busy || !index || !!props.focusId" data-testid="appeal-case"
          @change="select(($event.target as HTMLSelectElement).value, actor)">
          <option v-for="row in index?.cases" :key="row.id" :value="row.id">{{ row.demo ? '样例' : '本机' }} · {{ row.label }}</option>
        </select>
      </label>
      <label v-if="!secure">模拟身份
        <select :value="actor" :disabled="busy" data-testid="appeal-actor"
          @change="select(selected, ($event.target as HTMLSelectElement).value as Actor)">
          <option v-for="(label, key) in supervisors" :key="key" :value="key">{{ label }}</option>
        </select>
      </label>
      <button data-testid="appeal-refresh" :disabled="busy" @click="run('正在刷新…', load)">刷新</button>
      <button data-testid="appeal-export" :disabled="busy || !record || dirty" @click="report">导出签名记录</button>
    </div>
    <p v-if="pin">请另存本次记录的公钥指纹 <code data-testid="appeal-pin">{{ pin }}</code></p>
    <p v-if="error" class="warning" role="alert">{{ error }}</p>
    <p v-if="operation || notice" :class="record?.status === 'UNCERTAIN' ? 'warning' : 'notice'" role="status" data-testid="appeal-notice">
      {{ operation || notice }}
    </p>
    <template v-if="record && index && draft">
      <p v-if="!record.demo">本机录像仅按片内时间定位，未验证现场授时。仅限内部预览与模拟交付。</p>
      <div class="case-line">
        <div>版本 {{ record.revision }} <span v-if="record.reference"> · 材料编号 {{ record.reference }}</span></div>
        <strong data-testid="appeal-status">{{ stage[record.status] }}</strong>
      </div>
      <div class="tabs" role="group" aria-label="申诉工作区">
        <button v-for="(label, key) in tabs" v-show="key!=='read'||can('appeal')" :key="key" :aria-pressed="tab === key" :data-testid="'appeal-' + key"
          :disabled="busy || (dirty && key !== 'edit')" @click="choose(key)">{{ label }}</button>
      </div>
      <p v-if="dirty" class="warning" data-testid="appeal-dirty">
        参数已修改。请重新生成后再复核，或
        <button data-testid="appeal-reset" :disabled="busy" @click="draft = draftFor(record)">放弃修改</button>
      </p>
      <div v-if="record.issues.length && tab !== 'read'" class="warning" data-testid="appeal-issues">
        <div v-for="issue in record.issues" :key="issue">{{ issue }}</div>
      </div>
      <AppealEditor v-if="tab === 'edit'" :key="record.id + ':' + record.revision" :record="record" :actor="actor"
        :busy="busy" :profiles="index.profiles" :draft="draft" :dirty="dirty" @print="printable" @build="act('BUILD')" @send="choose('send')" />
      <AppealReading v-else-if="tab === 'read'" :key="record.id + ':' + record.revision"
        :record="record" :actor="actor" :busy="busy" @active="readingActive" @done="update" @refresh="poll" />
      <AppealDelivery v-else :key="record.id + ':' + record.revision" :record="record" :actor="actor"
        :busy="busy" :profile="index.profiles[record.platform]" @act="act" @download="download" @edit="choose('edit')" />
      <details v-if="tab !== 'read'" class="history" data-testid="appeal-history">
        <summary>本案操作记录</summary>
        <p v-if="!history.length">本案暂无操作。</p>
        <div v-for="(row, i) in history" :key="i" class="history-item">
          <b>{{ activities[row.action] || row.action }}</b>
          <span>{{ supervisors[row.actor] || row.actor }} · 版本 {{ row.revision }}</span>
          <time>{{ moment(row.at) }}</time>
        </div>
      </details>
      <p class="scope">当前仅在本机演练，未连接电商平台。现场签认和生产提交均关闭。</p>
    </template>
  </section>
</template>

<style>
.appeal{font-variant-numeric:tabular-nums;min-width:0;overflow-wrap:anywhere}
.appeal .bar-row,.appeal .case-line,.appeal .history-item,.appeal .buttons{display:flex;align-items:center;flex-wrap:wrap;gap:10px}
.appeal .case-line,.appeal .history-item{justify-content:space-between;font-size:14px;color:var(--sub)}
.appeal .case-line{padding:16px 0 10px}
.appeal .case-line strong{color:var(--teal)}
.appeal button,.appeal select,.appeal input:not([type=checkbox]){min-width:0;max-width:100%;min-height:42px;padding:8px 12px}
.appeal label{min-width:0;max-width:100%;font-size:14px}
.appeal select{font:inherit;border:1px solid #b9c9d1;border-radius:7px;color:#203746;background:#fff}
.appeal select:focus-visible{outline:3px solid #dd963b;outline-offset:2px}
.appeal .case-field{flex:1 0 290px;display:grid;grid-template-columns:auto minmax(0,1fr)}
.appeal .tabs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;padding-bottom:20px}
.appeal .tabs button{font-weight:600}
.appeal .tabs [aria-pressed=true]{background:var(--teal);border-color:var(--teal);color:white}
.appeal .tabs+.warning{margin-top:0}
.appeal .warning{margin-bottom:14px}
.appeal .history{margin-top:18px;border-top:1px solid var(--edge)}
.appeal .history-item{padding:10px 0;border-top:1px solid var(--edge)}
.appeal .history-item b{color:#213d4a;flex:1}
.appeal .history summary{font-weight:600}
.appeal .history[open] summary{padding-bottom:12px}
.appeal .scope{font-size:13px}
@media(max-width:760px){
  .appeal button,.appeal select,.appeal input:not([type=checkbox]){padding:7px;font-size:14px}
  .appeal .bar-row,.appeal .buttons{gap:6px}
  .appeal .tabs{gap:5px}
  .appeal .tabs button{padding:6px 1px;font-size:13px}
  .appeal .case-field{flex-basis:100%}
}
@media(max-width:425px){.appeal .tabs button{font-size:12px}.appeal .history-item time{width:100%}}
</style>
