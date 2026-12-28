<script setup lang="ts">
import {computed} from 'vue'

const props=defineProps<{result:any}>()
const m=computed(()=>props.result?.metrics)
const roles:Record<string,string>={top:'主路俯拍',side:'侧拍',scanner:'扫码枪',scale:'电子秤'}
function number(value:number|null|undefined,unit:string){
 return value==null?'—':value+' '+unit
}
</script>

<template>
<div v-if="m" class="devices" data-testid="pilot-devices">
  <div class="checks">
    <div><span>H01 · 双路试录</span><b :class="{bad:!m.h01_passed}">{{m.h01_passed?'逐帧核对通过':'需要复查'}}</b></div>
    <div><span>主路首帧最长用时</span><b>{{number(m.worst_first_ms,'ms')}}</b></div>
    <div><span>H02 · 读码与校准</span><b :class="{bad:!m.h02_passed}">{{m.h02_passed?'检查通过':'需要复查'}}</b></div>
  </div>
  <template v-if="m.devices">
    <h3>按设备序列号确认机位</h3>
    <div class="bindings">
      <div v-for="(title,role) in roles" :key="role">
        <span>{{title}}</span>
        <strong>{{m.devices[role].serial}}</strong>
        <span :class="{bad:!m.devices[role].port}">{{m.devices[role].port||'未匹配'}}</span>
      </div>
    </div>
    <h3>包装与光照回放</h3>
    <p>合成画面 {{m.camera}}。首帧计时从最后一个扫码字节进入解析器开始，到主路首帧写入为止。试录结束后同步写盘并解码核对，封签采用模拟标记。</p>
    <p v-if="!m.trials.length" class="bad">没有完整试录。请先排除设备或读码异常。</p>
    <details v-for="t in m.trials" :key="t.package+t.light" data-testid="device-trial">
      <summary><span>{{t.package}} · {{t.light}}</span>
      <span class="result" :class="{bad:t.retake_required}">{{t.retake_required?'需复拍':number(t.first_ms,'ms')}}</span></summary>
      <p>主路首帧 {{number(t.first_ms,'ms')}}，本地同步完成 {{number(t.flush_ms,'ms')}}。</p>
      <p v-for="v in ['top','side']" :key="v">{{roles[v]}} · {{number(t.streams[v]?.frames,'帧')}} · 最长帧间隔 {{number(t.streams[v]?.max_gap_ms,'ms')}}
        <span v-if="t.streams[v]?.issues?.length" class="bad"> · {{t.streams[v].issues.join('、')}}</span>
        <span v-for="(g,i) in t.streams[v]?.gaps" :key="i"> · 缺口 {{g[0]}}–{{g[1]}} ms</span>
      </p>
    </details>
    <h3>参考件复称</h3>
    <p>{{m.protocol.protocol}} · {{m.protocol.baud}} 波特。比对居中、偏载两次放置的锁重，模拟容差 ±{{m.limits.weight_g}} g。稳定时间按输入报文的模拟时间计算。</p>
    <div v-for="r in m.calibration" :key="r.reference_g+r.position" class="weigh">
      <span>{{r.reference_g}} g · {{r.position}}</span>
      <span>锁重 {{number(r.locked_g,'g')}}</span>
      <span :class="{bad:r.issues.length}">偏差 {{number(r.bias_g,'g')}}</span>
      <span>{{number(r.lock_ms,'ms')}} · {{r.zero_before&&r.zero_after?'已回零':'回零异常'}}</span>
      <span class="bad reason" v-if="r.issues.length">{{r.issues.join('、')}}</span>
    </div>
    <p>软件演练不替代实物校准、连续满载测试或开班授权。</p>
  </template>
</div>
</template>

<style scoped>
.devices{font-size:14px;font-variant-numeric:tabular-nums;overflow-wrap:anywhere}
.checks,.bindings,.weigh{display:grid;gap:10px;grid-template-columns:repeat(4,minmax(0,1fr))}
.checks{grid-template-columns:repeat(3,minmax(0,1fr));margin:18px 0}
.checks div{padding:14px;background:#f0f6f5;border-radius:8px}
.checks span,.bindings span{color:var(--sub)}
.checks b{display:block;color:var(--teal);font-size:19px}
.bindings div,.weigh{padding:10px 0;border-bottom:1px solid var(--edge)}
.bindings strong{display:block;font-size:16px}
summary{cursor:pointer}
.result{float:right;color:var(--teal);font-weight:600}
.reason{grid-column:1/-1}
.devices .bad{color:#95320e}
@media(max-width:720px){.checks{grid-template-columns:1fr;gap:6px}.checks div{display:flex;align-items:center;justify-content:space-between;padding:10px}.checks b{font-size:15px}.bindings,.weigh{grid-template-columns:repeat(2,minmax(0,1fr))}.weigh{gap:4px}}
</style>
