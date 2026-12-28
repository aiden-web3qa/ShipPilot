<script setup lang="ts">
import {computed} from 'vue'
const props=defineProps<{result:any}>()
const m=computed(()=>props.result?.metrics)
const reasons:Record<string,string>={NO_SPACE:'空间不足',NO_TICKET:'许可缺失或过期',WINDOW_TOO_SHORT:'剩余许可时长不足',STATION_BUSY:'前单未结束'}
const gb=(bytes:number)=>(bytes/1e9).toLocaleString('zh-CN',{maximumFractionDigits:3})+' GB'
const duration=(seconds:number|null)=>seconds==null?'未清空':Math.floor(seconds/3600)+' 时 '+Math.floor(seconds%3600/60)+' 分 '+seconds%60+' 秒'
</script>

<template>
<div class="outage" data-testid="pilot-outage" v-if="m?.manual">
 <h3>H03 · 虚拟断网 24 小时</h3>
 <p>{{m.station}} 每小时计划 {{m.plan.orders_per_hour}} 单，每单双路录制 {{m.duration_s}} 秒。按两路合计 8 Mbit/s 估算媒体量，复网有效上行 {{m.plan.uplink_mbps}} Mbit/s。未实测网络、磁盘和设备。</p>
 <div class="numbers">
  <div>离线封存<b>{{m.outage_count}} 单</b>{{gb(m.outage_bytes)}}</div>
  <div>补传期间新增<b>{{m.recovery_new}} 单</b>最多观察 12 小时</div>
  <div>模拟核验<b>{{m.verified}} / {{m.opened}}</b>待传 {{m.awaiting}} · 隔离 {{m.quarantined.length}}</div>
  <div>首次清空<b>{{duration(m.first_empty_s)}}</b>净速率 {{(m.net_bytes_s/1e6).toFixed(3)}} MB/s</div>
 </div>
 <p>最低剩余 {{gb(m.min_free_bytes)}}。按计划预留 {{gb(m.planned_with_margin_bytes)}}，含 30% 波动量，另按磁盘容量的 5% 与最长一单加安全余量两者中较高值预留。演练不回收原件。</p>
 <p v-if="m.quarantined.length" class="warn">人工核对隔离单 {{m.quarantined.join('、')}}</p>
 <p v-for="(n,reason) in m.blocked" :key="reason" class="warn">{{reasons[String(reason)]}}，拦截 {{n}} 单</p>
 <details>
  <summary>跨班许可和逐时补传</summary>
  <p>模拟排班共 {{m.simulated_permits}} 个独立许可窗口，每个 {{m.current_ticket_seconds/3600}} 小时。演练不改变现有工位许可，也不能证明现场连续作业。</p>
  <p v-for="s in m.shifts" :key="s.number">第 {{s.number}} 班　接单 {{s.opened}}，拦截 {{s.rejected}}，交班待传 {{s.waiting}}</p>
  <p v-for="r in m.recovery" :key="r.hour">复网第 {{r.hour}} 小时　新增 {{gb(r.added_bytes)}}，净消化 {{gb(r.net_drain)}}，待核验 {{gb(r.pending_bytes)}}</p>
 </details>
 <h3>H08 · 全量转人工</h3>
 <p>按每小时人工处理 {{m.manual.per_hour}} 单、模拟时限 {{m.manual.deadline_minutes}} 分钟计算。每班 8 小时，按计划到达量独立估算，未处理的任务转入下一班。</p>
 <div class="numbers">
  <div v-for="s in m.manual.shifts" :key="s.shift">第 {{s.shift}} 班 · 上班移交 {{s.carried}}
   <b>剩余 {{s.pending}} 单</b>新增 {{s.arrivals}} · 完成 {{s.completed}}<br>
   最老待办 {{Math.ceil(s.oldest_s/60)}} 分钟<br>
   <span :class="{warn:s.overdue>0}">15 分钟内到期 {{s.due_15m}} · 逾期 {{s.overdue}}</span>
  </div>
 </div>
 <p>{{m.recommended_per_hour?'建议在正常场景下按每小时 '+m.recommended_per_hour+' 单试算。':'当前条件下请暂停新单，先排查阻断原因。'}}已考虑工位节拍、人工能力、末单封存与上传时间和 36 小时留存空间。调整后请重新演练。</p>
</div>
</template>
<style scoped>
.outage{min-width:0;overflow-wrap:anywhere}
.numbers{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,185px),1fr));gap:10px;margin:14px 0}
.numbers div{background:#f2f7f6;padding:12px;border-radius:8px;color:#455d68;font-size:14px}
b{display:block;color:#173e44;font-size:19px;font-variant-numeric:tabular-nums;margin:3px 0}
h3{margin:18px 0 6px}p{margin:7px 0}
summary{cursor:pointer;color:var(--teal)}
.warn{color:#9e3f16}
</style>
