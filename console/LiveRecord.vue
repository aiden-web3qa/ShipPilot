<script setup lang="ts">
import { onUnmounted, ref } from 'vue'
import { localTime } from './manage'

const serviceStates = {
  STARTING: '正在启动', READY: '已就绪', VERIFYING: '核验中', OFFLINE: '设备离线', STOPPED: '已停止'
}
const outcomes = { VERIFIED: '已核验', BLOCKED: '已拦截', INTERRUPTED: '已中断' }
const problems: Record<string, string> = {
  CAMERA_CHECK: '检查双路画面、首帧和录像缺口，确认取景后重新试录。',
  SERIAL_CHECK: '核对扫码枪和秤的设备标识、回零及锁重记录。',
  WEIGHT_OUTSIDE_VIDEO: '锁重时间不在双路录像的共同覆盖范围内。请核对录制时长并重新称量。',
  BIND_FAILED: '采集原件未能关联到本次记录，请核对清单和原件摘要。',
  DEVICE_CHANGED: '设备标识发生变化。核对工位绑定后再开始试验。',
  STOP_REQUESTED: '试验期间收到了停用请求，请确认上一次采集已结束。',
  INTERRUPTED: '请核对上一次未完成的采集，确认现场包裹后再试。',
  CLOCK_REVERSED: '检查主机时间和事件顺序，校正时钟后重新采集。',
  LOCAL_IO: '检查本机磁盘空间、目录权限和未完成的文件。'
}
type Attempt = {
  attempt: string, state: keyof typeof outcomes, at: string, epoch: number, reason: string,
  top: string, side: string, receipt: string, manifest: string, net_g: number | null
}
type Summary = {
  format: string, station: string, state: keyof typeof serviceStates, generated_at: string,
  simulated: boolean, serial_simulated: boolean, camera_simulated: boolean,
  production_open: boolean, field_signed: boolean, boot: number, attempts: number,
  verified: number, blocked: number, interrupted: number, recoveries: number, polls: number,
  events: number, elapsed_ms: number, head: string, hold: string, rows: Attempt[]
}
const chooser = ref<HTMLInputElement>()
const selected = ref(false)
const expected = ref('')
const busy = ref(false)
const error = ref('')
const summary = ref<Summary>()
let revision = 0

function invalidate() {
  revision++
  summary.value = undefined
  busy.value = false
  error.value = ''
}
function clear() {
  invalidate()
  if (chooser.value) chooser.value.value = ''
  selected.value = false
  expected.value = ''
}
onUnmounted(invalidate)

function requireValid(value: unknown) {
  if (!value) throw Error('INVALID_SUMMARY')
}
const count = (n: unknown) => typeof n === 'number' && Number.isSafeInteger(n) && n >= 0
const hex = (s: unknown) => typeof s === 'string' && /^[0-9a-f]{64}$/.test(s)
const utc = (s: unknown) => typeof s === 'string' && /(?:Z|\+00:00)$/.test(s) && Number.isFinite(Date.parse(s))
const identifier = /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i

function inspect(r: Summary) {
  requireValid(r.format === 'station-service/1' && r.station === 'ST-03' && utc(r.generated_at)
    && r.simulated === true && r.field_signed === false && r.production_open === false
    && typeof r.serial_simulated === 'boolean' && typeof r.camera_simulated === 'boolean'
    && typeof r.state === 'string' && Object.hasOwn(serviceStates, r.state)
    && [r.boot, r.attempts, r.verified, r.blocked, r.interrupted, r.polls, r.events, r.elapsed_ms, r.recoveries].every(count)
    && r.boot > 0 && hex(r.head) && r.attempts === r.verified + r.blocked + r.interrupted
    && Array.isArray(r.rows) && r.rows.length === Math.min(r.attempts, 12))
  const remaining = { VERIFIED: r.verified, BLOCKED: r.blocked, INTERRUPTED: r.interrupted }
  const attempts = new Set<string>()
  const receipts = new Set<string>()
  for (const row of r.rows) {
    requireValid(typeof row.state === 'string' && Object.hasOwn(outcomes, row.state) && remaining[row.state] > 0
      && typeof row.attempt === 'string' && /^[0-9a-f]{32}$/.test(row.attempt) && !attempts.has(row.attempt)
      && count(row.epoch) && utc(row.at) && typeof row.reason === 'string'
      && typeof row.receipt === 'string' && (row.receipt === '' || identifier.test(row.receipt))
      && (row.net_g === null || count(row.net_g))
      && [row.top, row.side, row.manifest].every(s => s === '' || hex(s)))
    remaining[row.state]--
    attempts.add(row.attempt)
    if (row.state === 'VERIFIED') {
      requireValid(row.reason === '' && row.top && row.side && row.top !== row.side && row.manifest
        && row.receipt && !receipts.has(row.receipt) && row.net_g !== null && row.net_g > 0)
      receipts.add(row.receipt)
    } else {
      requireValid(/^[A-Z][A-Z_0-9]{0,63}$/.test(row.reason)
        && row.manifest === '' && row.receipt === '' && row.net_g === null)
    }
  }
  requireValid(r.hold === '' || (r.rows[0]?.state === 'INTERRUPTED' && r.hold === r.rows[0].attempt))
}

async function sha(data: ArrayBuffer) {
  const hash = await crypto.subtle.digest('SHA-256', data)
  return [...new Uint8Array(hash)].map(x => x.toString(16).padStart(2, '0')).join('')
}
function bytes(raw: string, size: number) {
  requireValid(typeof raw === 'string' && raw.length === size * 2 && /^[a-f0-9]+$/.test(raw))
  return Uint8Array.from(raw.match(/../g)!, pair => parseInt(pair, 16))
}
async function verify(raw: ArrayBuffer) {
  const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(raw)
  const packet = JSON.parse(text)
  // The Python writer emits compact canonical JSON. Reject duplicate fields and non-canonical encodings.
  requireValid(text === JSON.stringify(packet, (_key, value) =>
    value && typeof value === 'object' && !Array.isArray(value)
      ? Object.fromEntries(Object.keys(value).sort().map(k => [k, value[k]])) : value))
  requireValid(Object.keys(packet).join(',') === 'fingerprint,public_key,report,sha256,signature')
  const body = new TextEncoder().encode(JSON.stringify(packet.report))
  const pub = bytes(packet.public_key, 32)
  requireValid(await sha(body.buffer) === packet.sha256 && await sha(pub.buffer) === packet.fingerprint)
  const key = await crypto.subtle.importKey('raw', pub, 'Ed25519', false, ['verify'])
  requireValid(await crypto.subtle.verify('Ed25519', key, bytes(packet.signature, 64), bytes(packet.sha256, 32)))
  inspect(packet.report)
  return packet.report as Summary
}
function change() {
  invalidate()
  selected.value = !!chooser.value?.files?.length
}
async function review() {
  invalidate()
  const current = revision
  const file = chooser.value?.files?.[0]
  const pin = expected.value.trim().toLowerCase()
  if (!file || !file.size || file.size > 128 * 1024) {
    error.value = '请选择非空的 summary.json，文件上限为 128 KiB。'
    return
  }
  if (!hex(pin)) {
    error.value = '请填写另存的 64 位十六进制文件摘要。'
    return
  }
  busy.value = true
  try {
    const raw = await file.arrayBuffer()
    const digest = await sha(raw)
    if (current !== revision) return
    if (digest !== pin) {
      error.value = '文件摘要不一致，请核对服务批次和另存的 SHA-256。'
      return
    }
    const report = await verify(raw)
    if (current === revision) summary.value = report
  } catch (e) {
    if (current !== revision) return
    error.value = e instanceof DOMException && e.name === 'NotSupportedError'
      ? '此浏览器不支持本地验签，请使用新版 Chrome 或本机复验命令。'
      : '工位服务记录的格式、内容、摘要或签名异常。请核对原始汇总文件。'
  } finally {
    if (current === revision) busy.value = false
  }
}
const source = (simulated: boolean) => simulated ? '模拟输入' : '设备输入'
const seconds = (ms: number) => (ms / 1000).toLocaleString('zh-CN', { maximumFractionDigits: 3 })
</script>

<template>
  <section class="live-reader" data-testid="live-reader" aria-labelledby="live-title">
    <div class="bar">
      <h2 id="live-title">工位服务运行记录</h2>
      <span>ST-03 · 只读核对</span>
    </div>
    <p data-testid="live-banner" class="boundary">模拟店铺的试验记录，未现场签认，不开放生产接单。文件只在本页核对。</p>
    <div class="controls">
      <label>本机服务汇总
        <input ref="chooser" data-testid="live-file" type="file" accept=".json,application/json" @change="change">
      </label>
      <label>另存的文件摘要（SHA-256）
        <input v-model="expected" data-testid="live-hash" type="text" autocomplete="off" spellcheck="false"
          placeholder="输入 64 位摘要" @input="invalidate">
      </label>
      <div class="buttons">
        <button data-testid="live-check" class="solid" :disabled="!selected || !expected.trim() || busy" @click="review">
          {{ busy ? '核验中…' : '核对汇总' }}
        </button>
        <button data-testid="live-clear" @click="clear">清空</button>
      </div>
    </div>
    <p class="hint">请选择服务目录中的 summary.json。请从独立保存的记录取得摘要，核对前确认来源可信。</p>
    <p v-if="error" data-testid="live-error" role="alert" class="warning">{{ error }}</p>
    <div v-if="summary" data-testid="live-result" class="result">
      <div class="bar" role="status">
        <strong data-testid="live-state">导出时{{ serviceStates[summary.state] }}</strong>
        <span>第 {{ summary.boot }} 次启动 · {{ localTime(summary.generated_at) }} 北京时间</span>
      </div>
      <p data-testid="live-sources">扫码与称重使用{{ source(summary.serial_simulated) }}，双路录像使用{{ source(summary.camera_simulated) }}。</p>
      <p v-if="summary.hold" data-testid="live-hold" class="warning">
        试验 {{ summary.hold }} 已中断。请先在工位核实原件和在途包裹，确认中断后再开始下一次试验。
      </p>
      <p v-if="!summary.serial_simulated && summary.camera_simulated" class="hint">接入实体秤时，模拟录像也需覆盖锁重时刻。</p>
      <dl data-testid="live-stats" class="counts">
        <div><dt>试验总数</dt><dd>{{ summary.attempts }}</dd></div>
        <div><dt>已核验</dt><dd class="good">{{ summary.verified }}</dd></div>
        <div><dt>已拦截</dt><dd :class="{flag: summary.blocked}">{{ summary.blocked }}</dd></div>
        <div><dt>已中断</dt><dd :class="{flag: summary.interrupted}">{{ summary.interrupted }}</dd></div>
      </dl>
      <p data-testid="live-recovery" class="recovery">
        本次启动后监测 {{ summary.polls }} 轮 · 重连成功 {{ summary.recoveries }} 次 · 运行 {{ seconds(summary.elapsed_ms) }} 秒 · 累计 {{ summary.events }} 条事件
      </p>
      <h3>最近试验</h3>
      <p class="hint">按登记顺序从新到旧，最多显示 12 项。展开可核对采集原件和本地签收凭证的关联。页面仅验证汇总文件，原件需在工位复验。</p>
      <p v-if="!summary.rows.length">尚无试验记录。</p>
      <details v-for="row in summary.rows" :key="row.attempt" data-testid="live-entry" :data-state="row.state">
        <summary>
          <span class="status" :class="row.state === 'VERIFIED' ? 'good' : 'flag'">{{ outcomes[row.state] }}</span>
          <span>{{ localTime(row.at) }}</span>
          <span class="brief">{{ row.state === 'VERIFIED' ? '净重 ' + row.net_g + ' g' : row.reason }}</span>
        </summary>
        <div class="detail">
          <p v-if="row.state !== 'VERIFIED'" class="flag">未完成核验。{{ problems[row.reason] || '请按异常编号检查本机事件记录。' }}</p>
          <dl>
            <div><dt>试验编号</dt><dd>{{ row.attempt }}</dd></div>
            <div><dt>设备连接代次</dt><dd>{{ row.epoch }}</dd></div>
            <div><dt>俯拍原件 SHA-256</dt><dd>{{ row.top || '未登记' }}</dd></div>
            <div><dt>侧拍原件 SHA-256</dt><dd>{{ row.side || '未登记' }}</dd></div>
            <div><dt>清单 SHA-256</dt><dd>{{ row.manifest || '未登记' }}</dd></div>
            <div><dt>本地签收凭证编号</dt><dd>{{ row.receipt || '未取得' }}</dd></div>
          </dl>
        </div>
      </details>
      <p class="hint">末条事件摘要　<code>{{ summary.head }}</code></p>
    </div>
  </section>
</template>

<style scoped>
.live-reader { min-width:0; overflow-wrap:anywhere; color:#193849; font-size:14px; font-variant-numeric:tabular-nums }
.bar,.buttons { display:flex; align-items:center; gap:8px; flex-wrap:wrap }
.bar { justify-content:space-between }
.bar span,.hint,dt { color:#50697a; font-size:13px }
.boundary { margin-top:10px; border-left:3px solid #137669; background:#edf7f5; color:#155e55; padding:8px 12px }
.controls { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1.35fr) auto; align-items:end; gap:14px; margin:14px 0 8px }
.controls label { display:grid; gap:5px; min-width:0; grid-template-columns:minmax(0,1fr) }
.controls input { min-width:0; width:100%; min-height:42px; margin:0; padding:8px; border:1px solid #b6c8d0; border-radius:6px; font:inherit }
.controls input[type=text],.detail dd,.hint code { font:13px/1.6 Consolas,monospace }
.controls input::file-selector-button { border:0; color:#075f57; background:#e8f5f2; padding:3px 6px; border-radius:4px }
.buttons button { min-height:42px; font-size:14px }
.result { margin-top:18px; border-top:1px solid #dce7eb; padding-top:14px }
dl,dd { margin:0 }
.counts { display:grid; grid-template-columns:repeat(4,minmax(0,1fr)); gap:10px; margin-top:14px }
.counts div { background:#f3f7f7; padding:10px 14px; border-radius:7px }
.counts dd { margin-top:3px; font-weight:650; font-size:21px }
.good { color:#076b62 }
.flag { color:#94420e }
h3 { font-size:16px; margin:18px 0 0 }
summary { cursor:pointer; line-height:1.9 }
summary span { margin-right:14px }
.status { font-weight:650 }
.brief { color:#486275 }
.detail { background:#f3f7f7; padding:10px 14px; margin-top:8px; border-radius:7px }
.detail p { margin:0 0 6px }
.detail dl div { display:grid; grid-template-columns:136px minmax(0,1fr); gap:8px; padding:4px 0 }
@media(max-width:850px) { .controls { grid-template-columns:minmax(0,1fr) } }
@media(max-width:610px) {
  .counts { grid-template-columns:repeat(2,minmax(0,1fr)) }
  .detail dl div { grid-template-columns:minmax(0,1fr); gap:2px }
  .brief { display:block }
}
</style>
