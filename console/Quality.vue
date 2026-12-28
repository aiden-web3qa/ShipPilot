<script setup lang="ts">
import {onMounted,ref} from 'vue'
import {request,type Lab} from './session'
const props=defineProps<{lab:Lab}>()
const report=ref<any>(),error=ref('')
const names:Record<string,string>={baseline:'原始模型',tuned:'微调模型',simulated_review:'模拟人工抽查'}
function percent(v:number|null){return v==null?'无分母':(v*100).toFixed(1)+'%'}
async function load(){
  error.value=''
  try{report.value=await request('/v3/quality',props.lab.auth.lead)}
  catch(e){error.value=String(e)}
}
onMounted(load)
</script>
<template>
<section v-if="error" role="alert">{{error}} <button @click="load">重试</button></section>
<section v-else-if="report" data-testid="quality-report">
  <div class="line"><h2>同批原图对照</h2><strong class="tag">仅供演练 · 未发布</strong></div>
  <p>固定测试集含 {{report.test_cases}} 张合成图片。模型输出需达到 {{report.threshold}} 的置信度，类别正确且与参考框的交并比达到 {{report.iou}} 才算命中。</p>
  <div class="comparisons">
    <article v-for="(name,key) in names" :key="key">
      <h3>{{name}}</h3>
      <b>{{report.variants[key].true_positive}} / {{report.variants[key].positive}}</b> 命中
      <div>漏检 {{report.variants[key].miss}}　误报 {{report.variants[key].false_positive}}</div>
      <div>查准率 {{percent(report.variants[key].precision)}}　召回率 {{percent(report.variants[key].recall)}}</div>
      <div>每百张复核 {{report.variants[key].reviews_per_100.toFixed(1)}} 张</div>
    </article>
  </div>
  <p>模拟人工抽查只检查预设子集，并假设抽中后判断正确。该数值不能用来评估真实质检员的表现。</p>
  <h3>微调后各类召回</h3>
  <div class="result" v-for="(c,key) in report.variants.tuned.classes" :key="key">
    <span>{{key}}</span><meter min="0" max="1" :value="c.recall" :aria-label="String(key)"></meter>
    <span>{{percent(c.recall)}} · {{c.positives}} 例</span>
  </div>
  <p>各类样本量有限。自然纹理也参与定位，检出并不表示商品存在质量问题。无法判断的图片交由人工复核。</p>
  <details><summary>查看复现条件和误差</summary>
    <p>分类器在 CPU 上导出为 ONNX 后，结果差异 {{report.parity.cpu.mismatch}} 张，最大数值误差 {{report.parity.cpu.max_error.toExponential(2)}}。未验证 GPU。</p>
    <p>需回看样本 {{report.errors.join('、') || '无'}}</p>
    <p>切分摘要 {{report.split_sha}}</p><p>权重摘要 {{report.weights}}</p>
  </details>
</section>
<section v-else>正在读取离线记录…</section>
</template>
<style scoped>
.comparisons{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(225px,100%),1fr));gap:14px;margin:18px 0}
article{background:#f4f8f7;border:1px solid #d5e7df;border-radius:9px;padding:16px}
article b{font-size:25px;color:var(--teal);font-variant-numeric:tabular-nums}
.result{display:grid;grid-template-columns:5em minmax(0,1fr) 8em;align-items:center;gap:10px;margin:8px 0}
meter{width:100%}details{overflow-wrap:anywhere;margin-top:15px}summary{cursor:pointer;color:var(--teal)}
</style>
