<script setup lang="ts">
import { computed } from 'vue'
import { number, outcome, type Group, type Trial } from './rig'

const props = defineProps<{ result: Trial, group: Group, scene: string }>()
const m = computed(() => props.result.metrics)
const devices = { scanner: '扫码枪', scale: '电子秤' }
</script>

<template>
  <div class="proof" :data-testid="'rig-' + group + '-result'">
    <div class="heading-row">
      <strong :class="{ bad: !result.passed }">{{ outcome(result.passed) }} · {{ scene }}</strong>
      <small v-if="result.scenario !== 'NORMAL'">专项演练</small>
    </div>
    <p>{{ result.summary }}</p>
    <p v-if="result.issues?.length" class="bad">{{ result.issues.join('、') }}</p>
    <template v-if="group === 'io'">
      <dl>
        <div><dt>绑定核对</dt><dd>{{ outcome(m.binding_ok) }}</dd></div>
        <div><dt>扫码核对</dt><dd>{{ outcome(m.scanner_ok) }}</dd></div>
        <div><dt>称重核对</dt><dd>{{ outcome(m.scale_ok) }}</dd></div>
        <div><dt>最大误差</dt><dd>{{ number(m.max_error_g, ' g') }}</dd></div>
        <div><dt>最慢锁重</dt><dd>{{ number(m.worst_lock_ms, ' ms') }}</dd></div>
        <div><dt>断开 / 重试</dt><dd>{{ number(m.disconnects) }} / {{ number(m.retries) }}</dd></div>
      </dl>
      <template v-for="(label, role) in devices" :key="role">
        <div v-if="m.devices?.[role]" class="item">
          <b>{{ label }}</b>
          <span>{{ m.devices[role]?.serial }}</span>
          <span>{{ m.devices[role]?.port }}</span>
        </div>
      </template>
      <template v-if="m.calibration?.length">
        <p>参考件误差限值 ±{{ number(m.error_limit_g, ' g') }}。未锁重 {{ number(m.unlocked) }} 次，误锁 {{ number(m.mislocks) }} 次。</p>
        <div v-for="(row, index) in m.calibration" :key="index" class="item">
          <b :class="{ bad: !row.passed }">{{ row.position }} · {{ number(row.reference_g, ' g') }}</b>
          <span>锁重 {{ number(row.locked_g, ' g') }}</span>
          <span>误差 {{ number(row.error_g, ' g') }}</span>
          <strong :class="{ bad: !row.passed }">{{ outcome(row.passed) }}</strong>
        </div>
      </template>
    </template>
    <template v-else>
      <dl>
        <div><dt>最慢首帧</dt><dd>{{ number(m.worst_first_ms, ' ms') }}</dd></div>
        <div><dt>最大时间偏差</dt><dd>{{ number(m.worst_offset_ms, ' ms') }}</dd></div>
        <div><dt>本次用时</dt><dd>{{ number(m.duration_ms, ' ms') }}</dd></div>
        <div><dt>漏录区间</dt><dd>{{ number(m.gap_count, ' 处') }}</dd></div>
        <div><dt>串入邻单</dt><dd>{{ number(m.foreign_frames, ' 帧') }}</dd></div>
        <div><dt>模拟补传</dt><dd>{{ outcome(m.upload_verified) }}</dd></div>
      </dl>
      <template v-if="m.streams?.length">
        <p v-if="m.upload_kbps != null">本机补传 {{ number(m.upload_kbps / 1000, ' Mbit/s') }}，目标 {{ number(m.upload_target_mbps, ' Mbit/s') }}。</p>
        <p>{{ m.width }} × {{ m.height }} · {{ m.encoder }} · 目标每秒 {{ m.fps }} 帧</p>
        <div v-for="stream in m.streams" :key="stream.channel" class="item">
          <b :class="{ bad: !stream.passed }">{{ stream.channel }} · {{ stream.role }}</b>
          <span>{{ number(stream.frames) }} / {{ number(m.frames_per_channel) }} 帧</span>
          <span>首帧 {{ number(stream.first_ms, ' ms') }}</span>
          <strong :class="{ bad: !stream.passed }">{{ outcome(stream.passed) }}</strong>
          <div v-if="stream.gaps?.length" class="bad full">
            漏录区间 {{ stream.gaps.map(([a,b]) => a + ' 至 ' + b + ' ms').join('、') }}
          </div>
        </div>
      </template>
    </template>
    <details :data-testid="'rig-' + group + '-details'">
      <summary>查看{{ group === 'io' ? '字节流与参考件' : '逐路试录与补传' }}数据</summary>
      <pre>{{ JSON.stringify(m, null, 2) }}</pre>
    </details>
  </div>
</template>

<style scoped>
.proof{margin-top:16px;border-top:1px solid var(--edge);padding-top:14px;font-size:14px}
.heading-row,.item{display:flex;gap:5px 12px;align-items:center;flex-wrap:wrap}
.heading-row{justify-content:space-between}
.item{padding:8px 0;border-top:1px solid var(--edge);font-size:13px}
.item strong{margin-left:auto}
.full{width:100%}
strong{color:var(--teal)}
.bad{color:#993b15}
dl{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:12px;margin:14px 0}
dt{color:var(--sub);font-size:13px}
dd{margin:0;font-weight:650;font-size:15px}
p+.item{margin-top:8px}
details{padding-bottom:0;border:none}
@media(max-width:480px){
  dl{grid-template-columns:1fr 1fr}
  .item b{width:100%}
}
</style>
