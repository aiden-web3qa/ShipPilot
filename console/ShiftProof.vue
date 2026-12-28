<script setup lang="ts">
import { duration, type Kind, type Result } from './shift'
import { computed } from 'vue'

const props = defineProps<{ result: Result, kind: Kind, scene: string }>()
const metrics = computed(() => props.result.metrics)
const yes = (v?: boolean) => v == null ? '未核对' : v ? '通过' : '异常'
</script>

<template>
  <div class="proof" data-testid="shift-result">
    <h3 :class="{ fail: !result.passed }">{{ result.passed ? '模拟复测通过' : '复测未通过' }} · {{ scene }}</h3>
    <p>{{ result.summary }}</p>
    <p v-if="result.issues.length" class="fail">{{ result.issues.join('、') }}</p>
    <template v-if="kind === 'BACKLOG'">
      <dl>
        <div><dt>模拟积压</dt><dd>{{ metrics.outage_count ?? '—' }} 单</dd></div>
        <div><dt>已核验</dt><dd>{{ metrics.verified ?? '—' }} 单</dd></div>
        <div><dt>首次清空</dt><dd>{{ duration(metrics.first_empty_s) }}</dd></div>
        <div><dt>结束时待传</dt><dd>{{ metrics.pending_bytes?.toLocaleString() ?? '—' }} 字节</dd></div>
      </dl>
      <p>该组为独立补传模拟，本机实际待核验量见页首。</p>
    </template>
    <template v-else>
      <dl>
        <div><dt>前后单边界</dt><dd>{{ yes(metrics.boundary_ok) }}</dd></div>
        <div><dt>绑定核对</dt><dd>{{ yes(metrics.binding_ok) }}</dd></div>
        <div>
          <dt>核验文件</dt>
          <dd :class="{ fail: metrics.files_ok === false }">{{ metrics.verified_files ?? '—' }} / {{ metrics.expected_files ?? '—' }}</dd>
        </div>
        <div><dt>最慢首帧</dt><dd>{{ metrics.worst_first_ms ?? '—' }} ms</dd></div>
      </dl>
      <p v-if="metrics.quarantined?.length" class="fail">隔离范围为{{ metrics.quarantined.join('、') }}。</p>
      <div v-for="order in metrics.orders" :key="order.label" class="order">
        <strong :class="{ fail: !order.passed }">{{ order.label }} · {{ yes(order.passed) }}</strong>
        <span>首帧 {{ order.first_ms ?? '—' }} ms</span>
        <span>锁重 {{ order.locked_g ?? '—' }} g</span>
        <span>绑定版本 {{ order.binding_version ?? '—' }}</span>
        <span>主路 / 侧路 {{ order.streams?.top?.frames ?? '—' }} / {{ order.streams?.side?.frames ?? '—' }} 帧</span>
        <span v-if="order.issues?.length" class="fail">{{ order.issues.join('、') }}</span>
      </div>
    </template>
    <details><summary>查看本次复测数据</summary><pre>{{ JSON.stringify(metrics, null, 2) }}</pre></details>
  </div>
</template>

<style scoped>
.proof{margin:16px 0;padding-top:14px;border-top:1px solid var(--edge);font-size:14px;overflow-wrap:anywhere}
h3,strong{color:var(--teal)}
.fail{color:#9f3917}
dl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
dt{color:var(--sub);font-size:13px}
dd{font-weight:600;margin:2px 0 0}
.order{display:flex;align-items:center;flex-wrap:wrap;gap:4px 14px;padding:9px 0;border-top:1px solid var(--edge)}
@media(max-width:760px){dl{grid-template-columns:1fr 1fr}.order{font-size:13px}.order strong{width:100%}}
</style>
