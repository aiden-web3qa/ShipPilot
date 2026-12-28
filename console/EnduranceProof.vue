<script setup lang="ts">
import { computed } from 'vue'
import { duration, moment } from './shift'
import { bytes, causes, statuses, type Endurance, type Group } from './endurance'
import EnduranceWindows from './EnduranceWindows.vue'

const props = defineProps<{ state: Endurance, group: Group }>()
const model = computed(() => props.state.model?.metrics)
const samples = computed(() => props.state.samples?.metrics)
const ledger = computed(() => props.state.ledger?.metrics)
function first(seconds: number | null) {
  return seconds == null ? '未清空' : duration(seconds)
}
</script>

<template>
  <div v-if="group === 'model' && model">
    <dl>
      <div><dt>复网后净消化</dt><dd data-testid="endurance-model-drain">{{ bytes(model.outage_bytes - model.pending_bytes) }}</dd></div>
      <div><dt>期末待传</dt><dd>{{ bytes(model.pending_bytes) }}</dd></div>
      <div><dt>复网后首次清空</dt><dd>{{ first(model.first_empty_s) }}</dd></div>
      <div><dt>最小可用空间</dt><dd>{{ bytes(model.min_free_bytes) }}</dd></div>
    </dl>
    <p>实际参数为每小时 {{ model.plan.orders_per_hour }} 单，上行 {{ model.plan.uplink_mbps }} Mbps，可用空间 {{ model.plan.free_gb }} GB。</p>
    <p v-if="model.rejected" class="bad">
      <span v-for="(count, reason) in model.blocked" :key="reason">{{ causes[reason] || reason }} {{ count }} 次　</span>
    </p>
    <p v-if="model.quarantined.length" class="bad">已隔离 {{ model.quarantined.join('、') }}</p>
    <details data-testid="endurance-model-details">
      <summary>查看离线班次与复网积压变化</summary>
      <div v-for="row in model.shifts" :key="row.number" class="entry">
        <b>第 {{ row.number }} 班</b>　开单 {{ row.opened }}　拒单 {{ row.rejected }}　班末待核验 {{ row.waiting }} 单
      </div>
      <p>复网段持续 {{ duration(model.recovery_seconds) }}，中途断连 {{ model.disconnects }} 次，断点续传 {{ model.resumes }} 次。</p>
      <EnduranceWindows :rows="model.windows" :initial="model.outage_bytes" />
    </details>
  </div>

  <div v-else-if="group === 'samples' && samples">
    <dl>
      <div><dt>连续 24 小时</dt><dd>{{ samples.continuous_24h ? '已覆盖' : '未覆盖' }}</dd></div>
      <div><dt>独立链路记录</dt><dd>{{ samples.link_covered ? '已覆盖' : '不完整' }}</dd></div>
      <div><dt>复网后净消化</dt><dd data-testid="endurance-samples-drain">{{ bytes(samples.net_drain_bytes) }}</dd></div>
      <div><dt>复网后首次清空</dt><dd>{{ first(samples.first_empty_s) }}</dd></div>
    </dl>
    <p>复网后新增 {{ bytes(samples.recovery_added_bytes) }}，核验 {{ bytes(samples.recovery_verified_bytes) }}，
      期末待传 {{ samples.final_backlog }} 单，共 {{ bytes(samples.final_pending_bytes) }}。</p>
    <details data-testid="endurance-samples-details">
      <summary>查看采样完整性与每半小时积压变化</summary>
      <p>离线段 {{ duration(samples.offline_s) }}，复网段 {{ duration(samples.recovery_s) }}。
        队列采样 {{ samples.samples }} 条，最大间隔 {{ samples.max_gap_ms }} 毫秒。
        链路采样 {{ samples.link_samples }} 条<template v-if="samples.link_samples">，最大间隔 {{ samples.link_gap_ms }} 毫秒</template>。</p>
      <p>时钟跳变 {{ samples.clock_jumps }} 次，计数{{ samples.counters_reset ? '发生回退' : '未回退' }}，
        字节收支{{ samples.conserved ? '一致' : '异常' }}。最高积压 {{ samples.peak_backlog }} 单，最小可用空间 {{ bytes(samples.min_free_bytes) }}。</p>
      <p>共 {{ samples.window_count }} 段，其中 {{ samples.positive_windows }} 段有净消化，以下展示最近 {{ samples.windows.length }} 段。</p>
      <EnduranceWindows :rows="samples.windows" :initial="samples.offline_pending_bytes" />
    </details>
  </div>

  <div v-else-if="group === 'ledger' && ledger && ledger.checked">
    <p>本次对账时工位{{ ledger.offline ? '离线' : '在线' }}，涉及 {{ ledger.assets }} 项文件，共 {{ bytes(ledger.bytes) }}。如文件发生变化，请再次对账。</p>
    <details data-testid="endurance-ledger-details" open>
      <summary>共 {{ ledger.checked }} 单 · 查看文件与回执核查结果</summary>
      <div class="records">
        <div v-for="row in ledger.rows" :key="row.id" class="entry">
          <strong :class="{ bad: row.status !== 'VERIFIED' }">{{ statuses[row.status] }}</strong>
          <span>　{{ moment(row.at) }}　{{ row.assets }} 项文件 · {{ bytes(row.bytes) }}</span>
          <div><code>{{ row.id }}</code></div>
          <p v-if="row.issues.length" class="bad">{{ row.issues.join('、') }}</p>
        </div>
      </div>
    </details>
  </div>
</template>

<style scoped>
dl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;background:#f3f7fa;border-radius:8px;margin:12px 0 0;padding:14px 16px}
dt{font-size:14px;color:var(--sub)}
dd{margin:0;font-weight:600;font-size:16px}
summary{font-weight:600;color:var(--teal)}
.records{max-height:400px;overflow:auto}
.entry{border-top:1px solid var(--edge);margin-top:9px;padding-top:9px}
@media(max-width:760px){
  dl{grid-template-columns:repeat(2,minmax(0,1fr));padding:10px}
  dt,.entry{font-size:13px}
  dd{font-size:14px}
}
</style>
