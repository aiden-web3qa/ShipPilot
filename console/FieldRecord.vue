<script setup lang="ts">
import { computed, onUnmounted, ref } from 'vue'
import { localTime } from './manage'

type Group = {
  passed: boolean, simulated: boolean, production_open: false, field_signed: false, issues: string[]
}
type Weight = {
  reference_g: number, locked_g: number | null, error_g: number | null, lock_ms: number | null,
  position: string, passed: boolean, zero_before: boolean, zero_after: boolean, scan_to_lock_ms?: number
}
type Stream = {
  role: 'top' | 'side', file: string, sha256: string | null, verified: boolean, passed: boolean,
  frames: number, first_ms: number | null, received_ms: number | null, last_received_ms: number | null,
  max_gap_ms: number, actual_fps_x100: number, fps: number, seconds: number, flush_ms: number | null
}
type Proof = {
  receipt_id: string, receipts: number, used: number, remaining: number, next_blocked: string,
  locked_g: number, net_g: number, tare_g: number, pending: number, assets: number
}
type Report = Group & {
  format: string, station: string, attempt: string, started: string, scanned: boolean,
  profile_sha256: string, files: Record<string,string>, package: string, light: string,
  serial_simulated: boolean, camera_simulated: boolean,
  serial: (Group & {tracking: string | null, calibration: Weight[], parcel: Weight | null, locked_g: number | null}) | null,
  camera: (Group & {station: string, streams: Stream[], timing_passed: boolean, timing_origin: string, timing_issues: string[]}) | null,
  lane: (Group & {station: string, steps: string[], evidence: Partial<Proof>}) | null
}

const chooser = ref<HTMLInputElement>()
const file = ref<File>()
const pin = ref('')
const busy = ref(false)
const problem = ref('')
const result = ref<Report>()
const hex = /^[a-f0-9]{64}$/
const numeric = (n: unknown): n is number => typeof n === 'number' && Number.isSafeInteger(n)
const codes = (v: unknown) => Array.isArray(v) && v.length <= 64 &&
  v.every(s => typeof s === 'string' && s.length > 0 && s.length <= 160)
const explanations: Record<string,string> = {
  SERIAL_CHECK:'扫码或称重未通过', NOT_RECORDED:'未采集录像', CAMERA_CHECK:'录像或首帧时限未通过',
  WEIGHT_OUTSIDE_VIDEO:'锁重时刻超出双路录像范围', LANE_CHECK:'单件业务演练未通过',
  WRONG_DEVICE:'设备身份不符', WRONG_BARCODE:'测试条码不符', SCALE_DRIFT:'称重偏差超限',
  SCAN_DISCONNECT:'扫码枪已断开', SCALE_DISCONNECT:'秤已断开', OVERLOAD:'秤超载',
  NO_ZERO:'未确认回零', SCAN_TIMEOUT:'扫码超时', SCALE_TIMEOUT:'称重超时',
  LANE_RUNTIME:'模拟业务环境异常', SERIAL_IO:'串口读写异常', SERIAL_DRIVER:'串口驱动不可用',
  OPERATOR_CANCELLED:'操作员取消了本次试验',
  CLIP_MISMATCH:'录像原件与采集记录不符', STATION_IO:'试验中断，请检查设备和记录目录',
  CLOCK_REVERSED:'系统时间发生回拨', SERIAL_TIMEOUT:'串口读取超时',
}
const reasons = computed(() => {
  const r = result.value
  if (!r) return []
  const messages = [...r.issues, ...r.serial?.issues ?? [], ...r.camera?.issues ?? [],
    ...r.camera?.timing_issues ?? [], ...r.lane?.issues ?? []]
  return [...new Set(messages)].map(k => Object.hasOwn(explanations,k) ? explanations[k] + '（' + k + '）' : k)
})
let revision = 0
function reset() {
  revision++
  result.value = undefined
  busy.value = false
  problem.value = ''
}
onUnmounted(reset)
function clear() {
  reset()
  if (chooser.value) chooser.value.value = ''
  file.value = undefined
  pin.value = ''
}
function choose() {
  reset()
  file.value = chooser.value?.files?.[0]
}
function ensure(ok: unknown) {
  if (!ok) throw Error('INVALID_REPORT')
}

async function sha(data: ArrayBuffer) {
  const sum = await crypto.subtle.digest('SHA-256', data)
  return [...new Uint8Array(sum)].map(b => b.toString(16).padStart(2,'0')).join('')
}
function bytes(value: string, length: number) {
  ensure(typeof value === 'string' && value.length === length * 2 && /^[a-f0-9]+$/.test(value))
  return Uint8Array.from(value.match(/../g)!, part => parseInt(part,16))
}

function group(value: Group, simulated: boolean) {
  ensure(value && typeof value.passed === 'boolean' && codes(value.issues) &&
    value.simulated === simulated && value.production_open === false && value.field_signed === false)
}
function inspect(r: Report) {
  group(r, true)
  ensure(r.format === 'field-station/1' && r.station === 'ST-03' && /^[a-f0-9]{32}$/.test(r.attempt) &&
    hex.test(r.profile_sha256) && Number.isFinite(Date.parse(r.started)) &&
    ['普通箱','冰袋箱','改包装'].includes(r.package) && ['早间','晚间'].includes(r.light) &&
    typeof r.serial_simulated === 'boolean' && typeof r.camera_simulated === 'boolean' &&
    typeof r.scanned === 'boolean' && r.passed === !r.issues.length)
  const {serial, camera, lane} = r
  if (serial !== null) {
    group(serial, r.serial_simulated)
    ensure(Array.isArray(serial.calibration) && serial.calibration.length <= 6 &&
      (serial.tracking === null || serial.tracking === 'OUT-0081'))
    serial.calibration.forEach((row, i) => {
      ensure(row.reference_g === [500,2280,4800][Math.floor(i/2)] &&
        row.position === ['中心','偏载'][i%2] && typeof row.passed === 'boolean')
    })
  }
  if (camera !== null) {
    group(camera, r.camera_simulated)
    ensure(camera.station === r.station && codes(camera.timing_issues) && typeof camera.timing_passed === 'boolean' &&
      Array.isArray(camera.streams) && camera.streams.length <= 2 &&
      camera.streams.every((s,i) => s.role === ['top','side'][i] && numeric(s.frames) &&
        numeric(s.max_gap_ms) && numeric(s.actual_fps_x100) && (s.first_ms === null || numeric(s.first_ms))))
  }
  if (lane === null) {
    ensure(!r.passed)
    return
  }
  group(lane, true)
  ensure(lane.station === r.station && Array.isArray(lane.steps) && lane.evidence && r.scanned &&
    serial?.passed && !serial.issues.length && serial.tracking === 'OUT-0081' &&
    camera?.passed && !camera.issues.length && camera.timing_passed && camera.timing_origin === 'scan')
  if (!serial?.parcel || !camera) throw Error('INCOMPLETE')
  const rows = [...serial.calibration, serial.parcel]
  ensure(rows.length === 7 && serial.parcel.reference_g === 2280 && serial.locked_g === serial.parcel.locked_g &&
    rows.every(w => w.passed === true && w.zero_before === true && w.zero_after === true &&
      numeric(w.locked_g) && numeric(w.error_g) && Math.abs(w.error_g) <= 2 &&
      w.error_g === w.locked_g - w.reference_g && numeric(w.lock_ms) && w.lock_ms > 0 && w.lock_ms <= 5000))
  const streams = camera.streams
  ensure(streams.length === 2 && streams[0].sha256 !== streams[1].sha256 &&
    streams.every(s => s.passed === true && s.verified === true && s.file === s.role + '.ts' &&
      s.sha256 && hex.test(s.sha256) && r.files[s.file] === s.sha256 &&
      s.frames > 0 && s.frames === s.fps * s.seconds && s.max_gap_ms * s.fps <= 1700 &&
      numeric(s.received_ms) && s.received_ms >= 0 && numeric(s.first_ms) &&
      s.first_ms >= s.received_ms && s.first_ms <= 1000 && numeric(s.flush_ms) && s.first_ms <= s.flush_ms) &&
    Math.abs(streams[0].received_ms! - streams[1].received_ms!) <= 200)
  if (!r.serial_simulated && !r.camera_simulated) {
    const lock = serial.parcel.scan_to_lock_ms
    ensure(numeric(lock) && streams.every(s => numeric(s.last_received_ms) && s.received_ms! <= lock && lock <= s.last_received_ms))
  }
  if (r.passed) {
    const e = lane.evidence
    ensure(lane.passed && !lane.issues.length && lane.steps.at(-1) === 'CLEANUP' && e.receipt_id &&
      e.locked_g === serial.locked_g && e.tare_g === 480 && e.net_g === e.locked_g - e.tare_g &&
      e.receipts === 1 && e.used === 1 && e.remaining === 0 && e.pending === 0 && e.next_blocked === 'TRIAL_LIMIT')
  }
}

async function verify() {
  reset()
  const id = revision
  const source = file.value
  const expected = pin.value.trim().toLowerCase()
  if (!source || !source.size || source.size > 512 * 1024) {
    problem.value = '请选取非空的 report.json，文件上限为 512 KiB。'
    return
  }
  if (!hex.test(expected)) {
    problem.value = '请填写另存的 64 位十六进制文件摘要。'
    return
  }
  busy.value = true
  try {
    const raw = await source.arrayBuffer()
    if (id !== revision) return
    if (await sha(raw) !== expected) {
      if (id === revision) problem.value = '文件摘要不一致，请核对批次和另存的 SHA-256。'
      return
    }
    const text = new TextDecoder('utf-8', {fatal:true, ignoreBOM:true}).decode(raw)
    const packet = JSON.parse(text)
    // The writer emits compact, sorted JSON. Round-trip equality also excludes duplicate keys.
    ensure(JSON.stringify(packet, (_key, value) =>
      value && typeof value === 'object' && !Array.isArray(value)
        ? Object.fromEntries(Object.keys(value).sort().map(k => [k,value[k]])) : value) === text)
    const body = new TextEncoder().encode(JSON.stringify(packet.report))
    const pub = bytes(packet.public_key, 32)
    ensure(await sha(body.buffer) === packet.sha256 && await sha(pub.buffer) === packet.fingerprint)
    const key = await crypto.subtle.importKey('raw', pub, 'Ed25519', false, ['verify'])
    ensure(await crypto.subtle.verify('Ed25519', key, bytes(packet.signature,64), bytes(packet.sha256,32)))
    inspect(packet.report)
    if (id === revision) result.value = packet.report
  } catch (e) {
    if (id === revision) problem.value = e instanceof DOMException && e.name === 'NotSupportedError'
      ? '此浏览器不支持本地验签，请使用新版 Chrome 或本机复验命令。'
      : '报告格式、签名或记录内容异常。请核对原始报告并在本机复验。'
  } finally {
    if (id === revision) busy.value = false
  }
}
const grams = (v?:number|null) => numeric(v) ? v + ' g' : '未锁定'
const ms = (v?:number|null) => numeric(v) ? v + ' ms' : '未记录'
const status = (value:Group|null) => value === null ? '未执行' : value.passed ? '通过' : '未通过'
</script>

<template>
  <section class="field-reader" data-testid="field-reader" aria-labelledby="field-title">
    <div class="heading">
      <h2 id="field-title">单工位试运行记录</h2>
      <span>ST-03 · 只读核对</span>
    </div>
    <p data-testid="field-banner" class="boundary">
      业务演练始终使用模拟数据和合成录像。未现场签认，不开放生产接单。
    </p>
    <div class="controls">
      <label>选择本机报告
        <input type="file" ref="chooser" data-testid="field-file" accept=".json,application/json" @change="choose">
      </label>
      <label>另存的文件 SHA-256
        <input type="text" data-testid="field-hash" v-model="pin" @input="reset"
          placeholder="粘贴 64 位文件摘要" autocomplete="off" spellcheck="false">
      </label>
      <div class="buttons">
        <button type="button" class="solid" data-testid="field-check" :disabled="busy || !file || !pin.trim()" @click="verify">
          {{busy ? '核对中…' : '核对报告'}}
        </button>
        <button type="button" data-testid="field-clear" @click="clear">清除</button>
      </div>
    </div>
    <p class="hint">只在本页读取 report.json 并核对文件摘要和签名，不上传或保存文件。录像原件请用本机复验命令另行核对。</p>
    <p v-if="problem" data-testid="field-error" role="alert" class="warning">{{ problem }}</p>
    <div v-if="result" data-testid="field-result" aria-live="polite" class="result">
      <div class="heading">
        <strong data-testid="field-verdict" :class="result.passed ? 'success' : 'failure'">
          {{ result.passed ? '本次演练通过' : '本次演练未通过' }}
        </strong>
        <span>{{ result.package }} · {{ result.light }} · {{ localTime(result.started) }} 北京时间</span>
      </div>
      <ul v-if="reasons.length" data-testid="field-issues" class="warning">
        <li v-for="item in reasons" :key="item">{{ item }}</li>
      </ul>
      <div class="groups">
        <article data-testid="field-serial">
          <h3>扫码与称重 · {{ result.serial_simulated ? '模拟输入' : '真实设备' }}</h3>
          <p>{{ status(result.serial) }}　{{ result.serial?.tracking || '未取得测试条码' }}</p>
          <template v-if="result.serial">
            <p>包裹毛重 {{ grams(result.serial.locked_g) }} · 锁重用时 {{ ms(result.serial.parcel?.lock_ms) }}</p>
            <dl>
              <div v-for="row in result.serial.calibration" :key="row.reference_g + row.position">
                <dt>{{ row.reference_g }} g · {{ row.position }}</dt>
                <dd>{{ grams(row.locked_g) }} · {{ row.passed ? '通过' : '未通过' }}</dd>
              </div>
            </dl>
          </template>
        </article>
        <article data-testid="field-camera">
          <h3>双路试录 · {{ result.camera_simulated ? '模拟输入' : '真实设备' }}</h3>
          <p>{{ status(result.camera) }}<template v-if="result.camera"> · 时限{{ result.camera.timing_passed ? '达标' : '未达标' }}</template></p>
          <div v-for="s in result.camera?.streams" :key="s.role" class="stream">
            <b>{{ s.role === 'top' ? '俯拍' : '侧拍' }} · 首帧 {{ ms(s.first_ms) }}</b>
            <p>共 {{ s.frames }} 帧 · 最大帧间隔 {{ ms(s.max_gap_ms) }}</p>
            <p>实际 {{ s.actual_fps_x100 / 100 }} 帧/秒 · {{ s.verified ? '回放已核对' : '回放未核实' }}</p>
          </div>
        </article>
        <article data-testid="field-lane">
          <h3>单件业务演练 · 模拟</h3>
          <p>{{ status(result.lane) }}</p>
          <dl v-if="result.lane">
            <div><dt>毛重</dt><dd>{{ grams(result.lane.evidence.locked_g) }}</dd></div>
            <div><dt>扣除包装与冰袋</dt><dd>{{ grams(result.lane.evidence.tare_g) }}</dd></div>
            <div><dt>净重</dt><dd>{{ grams(result.lane.evidence.net_g) }}</dd></div>
            <div><dt>签收凭证</dt><dd>{{ result.lane.evidence.receipts ?? '未核实' }}</dd></div>
            <div><dt>已用名额 / 剩余</dt><dd>{{ result.lane.evidence.used ?? '—' }} / {{ result.lane.evidence.remaining ?? '—' }}</dd></div>
            <div><dt>第二单</dt><dd>{{ result.lane.evidence.next_blocked === 'TRIAL_LIMIT' ? '已按限额拦截' : '未核实' }}</dd></div>
          </dl>
          <p v-if="result.lane?.evidence.receipt_id" class="hint">签收凭证编号　{{ result.lane.evidence.receipt_id }}</p>
        </article>
      </div>
      <p class="hint">试验编号　{{ result.attempt }}</p>
    </div>
  </section>
</template>

<style scoped>
.field-reader { min-width:0; overflow-wrap:anywhere; font-size:14px; color:#193849 }
.heading,.buttons { display:flex; align-items:center; gap:8px; flex-wrap:wrap }
.heading { justify-content:space-between }
.heading span,.hint,dt { color:#536979; font-size:13px }
.boundary { margin-top:10px; border-left:3px solid #c77424; background:#fff6e9; color:#784212; padding:8px 12px }
.controls,.groups { display:grid; gap:14px; margin:14px 0 10px }
.controls { grid-template-columns:minmax(0,1fr) minmax(0,1.35fr) auto; align-items:end }
.controls label { display:grid; gap:5px; min-width:0; grid-template-columns:minmax(0,1fr) }
.controls input { min-width:0; width:100%; min-height:42px; margin:0; padding:8px; border:1px solid #b6c8d0; border-radius:6px; font:inherit }
.controls input[type=text] { font:14px Consolas,monospace }
.controls input::file-selector-button { border:0; color:#075f57; background:#e8f5f2; padding:3px 6px; border-radius:4px }
.buttons button { min-height:42px; font-size:14px }
.result { margin-top:18px; border-top:1px solid #dce7eb; padding-top:14px }
.success { color:#076b62 }
.failure { color:#954309 }
.result ul { padding-left:30px; margin-bottom:0 }
.groups { grid-template-columns:repeat(auto-fit,minmax(min(100%,240px),1fr)); font-variant-numeric:tabular-nums }
article { min-width:0; background:#f3f7f7; border-radius:6px; padding:14px }
h3 { font-size:15px; margin-bottom:8px }
article p { margin-top:5px }
dl,dd { margin:0 }
dl div,.stream { border-top:1px solid #dbe5e7; padding-top:6px; margin-top:6px }
dl div { display:flex; flex-wrap:wrap; gap:4px 12px; justify-content:space-between }
@media(max-width:850px) { .controls { grid-template-columns:minmax(0,1fr) } }
</style>
