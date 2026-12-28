<script setup lang="ts">
import {can} from './identity'
import { computed, ref } from 'vue'
import { bytes, keyframes, marks, materialLabels, topics, type Appeal, type Draft, type Index } from './appeal'
import { moment, type Actor } from './shift'
import AppealMedia from './AppealMedia.vue'

const props = defineProps<{
  record: Appeal, actor: Actor, profiles: Index['profiles'], draft: Draft, dirty: boolean, busy: boolean,
}>()
defineEmits<{ build: [], send: [], print: [] }>()
const file = ref('summary.png')
const media = computed(() => props.record.files.filter(f => /\.(png|mp4)$/.test(f.name)))
const editable = computed(() => can('appeal') && ['DRAFT', 'PREVIEW', 'REVOKED'].includes(props.record.status))
const current = computed(() => props.profiles[props.draft.platform])
const valid = computed(() => {
  const d = props.draft
  return [d.x, d.y, ...d.positions].every(n => Number.isInteger(n) && n >= 0 && n <= 100) &&
    d.positions[0] < d.positions[1]
})
const markFile = computed(() => keyframes.find(k => k.mark === props.draft.mark)?.file)
const spec = computed(() => props.record.spec)
const has = (name: string) => props.record.files.some(f => f.name === name)
function weight(grams: number | null) {
  return grams == null ? '待核对' : grams.toLocaleString('zh-CN') + ' g'
}
function place(x: number, y: number) {
  if (!editable.value || props.busy) return
  props.draft.x = x
  props.draft.y = y
}
</script>

<template>
  <div class="editor">
    <div class="preview">
      <template v-if="record.preview">
        <div class="weights" data-testid="appeal-weights">
          <div>发货净重<strong>{{ weight(spec.ship_g) }}</strong></div>
          <div>退件净重<strong>{{ spec.refund_only ? '不适用' : weight(spec.return_g) }}</strong></div>
          <div>净差绝对值<strong>{{ spec.comparable && spec.ship_g != null && spec.return_g != null
            ? weight(Math.abs(Math.round(spec.ship_g * 1000) - Math.round(spec.return_g * 1000)) / 1000) : spec.refund_only ? '不适用' : '不可比' }}</strong></div>
        </div>
        <div class="views" role="group" aria-label="查看脱敏材料">
          <button v-for="f in media" :key="f.name" :data-testid="'appeal-file-' + f.name"
            :disabled="busy" :aria-pressed="f.name === file" @click="file = f.name">
            {{ materialLabels[f.name] || f.name }}
          </button>
        </div>
        <p v-if="dirty" class="bad">下方仍为上次生成的版本。</p>
        <AppealMedia :record="record" :actor="actor" :file="file" :label="materialLabels[file] || file" />
        <p v-if="file.endsWith('.png')">点击图片查看大图。标注只叠加到摘要，单独的关键帧保留未标注的脱敏画面。</p>
        <p v-else>这是静音脱敏片段。时长与帧号请以右侧或下方的原片定位为准。</p>
      </template>
      <div v-else class="intro">
        <small>{{ record.kind === 'REFUND_ONLY' ? '仅退款' : '退货退款' }} · {{ record.demo ? '模拟案件' : '本机案件' }}</small>
        <h2>准备本案的申诉材料</h2>
        <p>选择申诉平台和争议内容，按录像进度定位关键帧。生成后可逐项检查页面、图片与脱敏片段。</p>
        <ol>
          <li>核对发货称重和封箱画面</li>
          <li>{{ record.kind === 'REFUND_ONLY' ? '仅退款，退件材料不适用' : '核对拆箱画面与净重差异' }}</li>
          <li>检查面单遮挡与摘要文字</li>
        </ol>
        <p v-if="record.previous">补正草稿所对应的撤回确认号 <code>{{ record.previous }}</code></p>
        <p v-if="record.status === 'CORRECTION'" class="warning">此前材料已提交，需先在「审批与交付」处理更正。</p>
      </div>
    </div>
    <div class="edit">
      <div class="buttons">
        <button v-if="editable" data-testid="appeal-build" class="solid" :disabled="!valid || busy" @click="$emit('build')">
          {{ record.preview ? '重新生成' : '生成材料' }}
        </button>
        <button v-if="record.preview" data-testid="appeal-pdf" :disabled="busy || dirty" @click="$emit('print')">内部打印稿 PDF</button>
        <button v-if="record.preview || record.status === 'CORRECTION'" data-testid="appeal-next"
          :class="{ solid: !editable }" :disabled="busy || dirty" @click="$emit('send')">审批与交付</button>
      </div>
      <fieldset :disabled="busy || !editable">
        <legend>生成设置</legend>
        <label>申诉平台
          <select data-testid="appeal-platform" v-model="draft.platform">
            <option v-for="(p, key) in profiles" :key="key" :value="key">{{ p.label }}{{ p.allowed ? '' : ' · 仅预览' }}</option>
          </select>
        </label>
        <p v-if="!current.allowed" class="bad" data-testid="appeal-platform-block">{{ current.reason }}</p>
        <p v-else>{{ current.version }} · 最多 {{ current.max_files }} 件，单件上限 {{ bytes(current.max_bytes) }}，
          合计上限 {{ bytes(current.max_total) }}。规则到期时间为 {{ moment(current.expires_at || undefined) }}。</p>
        <label>争议内容
          <select data-testid="appeal-note" v-model="draft.note">
            <option v-for="(label, key) in topics" :key="key" :value="key">{{ label }}</option>
          </select>
        </label>
        <label>遮罩范围
          <select data-testid="appeal-mask" v-model="draft.mask">
            <option value="STANDARD">标准遮罩</option><option value="STRICT">扩大遮罩</option>
          </select>
        </label>
        <label class="compact"><input type="checkbox" data-testid="appeal-compact" v-model="draft.compact">使用紧凑版摘要</label>
        <p>请检查每一处面单和反光区域。仍能辨认个人信息时，先停止提交。</p>
      </fieldset>
      <fieldset :disabled="busy || !editable">
        <legend>关键帧与标注</legend>
        <p>输入原片进度，0% 为片头，100% 为最后一帧。</p>
        <div v-for="(item, i) in keyframes" :key="item.file">
          <label v-if="i !== 2 || !spec.refund_only" class="position">{{ item.label }}
            <input type="number" min="0" max="100" step="1" :data-testid="'appeal-frame-' + i"
              v-model.number="draft.positions[i]"> %
          </label>
          <p v-if="record.preview && record.frames[i] && record.clips[item.clip]">
            {{ dirty ? '上版' : '原片' }} {{ record.frames[i]!.ms }} ms · 第 {{ record.frames[i]!.frame }} / {{ record.clips[item.clip]!.frames }} 帧
          </p>
          <p v-else-if="i === 2 && spec.refund_only">仅退款，无需选择退件画面。</p>
        </div>
        <label>箭头标注
          <select data-testid="appeal-mark" v-model="draft.mark">
            <option v-for="(label, k) in marks" :key="k" :value="k"
              :disabled="k === 'RETURN' && (spec.refund_only || (record.preview && !record.clips.return))">{{ label }}</option>
          </select>
        </label>
        <template v-if="draft.mark !== 'NONE'">
          <p>以左上角为起点，按百分比指定位置。{{ editable && markFile && has(markFile) ? '可直接点击此帧标记位置。' : '' }}</p>
          <div class="coords">
            <label>横向<input type="number" min="0" max="100" step="1" v-model.number="draft.x" data-testid="appeal-x">%</label>
            <label>纵向<input type="number" min="0" max="100" step="1" v-model.number="draft.y" data-testid="appeal-y">%</label>
          </div>
          <AppealMedia v-if="record.preview && editable && markFile && has(markFile)" :file="markFile"
            :record="record" :actor="actor" label="标注位置参考图" :marker="{x: draft.x, y: draft.y}" @mark="place" />
        </template>
        <p v-if="!valid" class="bad" data-testid="appeal-invalid">请填写 0 到 100 之间的整数。发货称重应早于封箱。</p>
      </fieldset>
      <p v-if="record.preview && editable">重新生成会更新材料编号并重置本版练习统计。</p>
    </div>
  </div>
</template>

<style scoped>
.editor{display:grid;grid-template-columns:minmax(0,1.6fr) minmax(340px,1fr);gap:25px;align-items:start}
.editor>div{min-width:0}
.intro{background:#eff5f4;padding:24px;border-radius:10px}
.intro h2{margin-top:6px}
ol{padding-left:21px;margin:18px 0 0}
li{padding:8px 0;border-top:1px solid #d6e4e2}
.weights{background:#eff5f4;display:grid;grid-template-columns:repeat(3,minmax(0,1fr));padding:14px 18px;gap:6px;border-radius:9px;font-size:14px;color:var(--sub)}
.weights strong{display:block;font-size:20px;color:#17354a}
.weights>div:last-child strong{color:var(--teal)}
.views,.coords{display:flex;gap:6px;flex-wrap:wrap;margin:12px 0}
.appeal .views button{padding:6px 9px;min-height:38px;font-size:14px}
.views [aria-pressed=true]{border-color:var(--teal);color:var(--teal);background:#eaf5f2}
fieldset{min-width:0;margin:14px 0 0;padding:0;border:none}
legend{padding:0;font-weight:600}
fieldset label{display:grid;grid-template-columns:82px minmax(0,1fr);margin-top:8px}
fieldset p{font-size:13px;line-height:1.6;margin-top:5px}
fieldset .position{grid-template-columns:82px minmax(0,1fr) auto}
fieldset .compact{display:flex;margin-left:0}
.coords label{flex:1 0 135px;grid-template-columns:auto minmax(0,1fr) auto;margin:0}
@media(max-width:880px){.editor{grid-template-columns:minmax(0,1fr);gap:14px}.edit{display:flex;flex-direction:column}.buttons{order:1;margin-top:15px}}
@media(max-width:510px){
  .intro{padding:14px}
  .intro li{font-size:14px}
  .weights{font-size:12px;padding:9px}
  .weights strong{font-size:15px}
  .appeal .views button{padding:5px 7px;font-size:13px}
  fieldset label{grid-template-columns:60px minmax(0,1fr)}
}
</style>
