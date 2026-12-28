<script setup lang="ts">
import { computed } from 'vue'
import { duration } from './shift'
import { bytes, type DrainWindow } from './endurance'

const props = defineProps<{ rows: DrainWindow[], initial: number }>()
const peak = computed(() => Math.max(props.initial, ...props.rows.map(row => row.pending_bytes), 1))
const points = computed(() => {
  let elapsed = 0
  return props.rows.map(row => {
    elapsed = row.end_s ?? (elapsed + (row.elapsed_s || 0))
    return { ...row, elapsed }
  })
})
</script>

<template>
  <div class="windows" data-testid="endurance-windows">
    <p>复网时待传 {{ bytes(initial) }}。每段净消化量等于已核验量减去同期新增量，负数表示积压增加。</p>
    <p v-if="!rows.length">没有可计算的复网区间。</p>
    <div v-else class="intervals" tabindex="0" role="region" aria-label="复网后待传量变化">
      <div v-for="(row, index) in points" :key="index" class="interval">
        <div>复网后 {{ duration(row.elapsed) }}
          <div v-if="row.link_down_s">断连 {{ duration(row.link_down_s) }}</div>
        </div>
        <div>
          <b>待传 {{ bytes(row.pending_bytes) }}</b>
          <div class="track" aria-hidden="true">
            <div :style="{ width: row.pending_bytes / peak * 100 + '%' }" />
          </div>
        </div>
        <div>新增 {{ bytes(row.added_bytes) }}<br>核验 {{ bytes(row.verified_bytes) }}</div>
        <div>
          <strong :class="{ bad: row.net_bytes < 0 }">净消化 {{ bytes(row.net_bytes) }}</strong>
          <div v-if="row.oldest_s != null">最长等待 {{ duration(row.oldest_s) }}</div>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.intervals{max-height:340px;overflow:auto;margin-top:10px}
.interval{display:grid;grid-template-columns:1fr 1.4fr 1fr 1.2fr;align-items:center;gap:10px 20px;border-top:1px solid var(--edge);padding:10px 4px}
.track{height:7px;border-radius:4px;background:#e5eaee;margin-top:5px}
.track div{height:100%;border-radius:inherit;background:#197a72}
@media(max-width:760px){
  .interval{grid-template-columns:repeat(2,minmax(0,1fr));gap:5px 10px;font-size:13px}
}
</style>
