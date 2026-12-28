<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { message, post, preview, topics, type Appeal } from './appeal'
import type { Actor } from './shift'

const props = defineProps<{ record: Appeal, actor: Actor, busy: boolean }>()
const emit = defineEmits<{ active: [value: boolean], done: [record: Appeal], refresh: [] }>()
const number = ref(1)
const trial = ref<'idle' | 'loading' | 'view' | 'answer' | 'sending'>('idle')
const picture = ref('')
const error = ref('')
const feedback = ref('')
const answer = ref({ topic: '', delta: '' as string | number, basis: '' })
const modal = ref<HTMLDialogElement>()
const available = computed(() => Array.from({ length: 10 }, (_, n) => n + 1)
  .filter(n => !props.record.reading.used.includes(n)))
watch(available, next => {
  if (!next.includes(number.value)) number.value = next[0] || 1
})
const ready = computed(() => props.record.preview && props.record.spec.comparable && props.record.frames.every(Boolean) && available.value.length > 0)
const deltaValid = computed(() => {
  const n = answer.value.delta
  return typeof n === 'number' && Number.isFinite(n) && n >= 0 && n <= 30000 && Math.round(n * 1000) / 1000 === n
})
const remaining = ref(0)
let stopped = false
let timer = 0
let clock = 0
let started = 0
let token = ''
let interrupted = false
let subject = 0
function reset() {
  clearTimeout(timer)
  clearInterval(clock)
  if (picture.value) URL.revokeObjectURL(picture.value)
  picture.value = ''
  token = ''
  modal.value?.close()
  emit('active', false)
  trial.value = 'idle'
  number.value = available.value[0] || 1
}
function reading(action: string, extra: object = {}) {
  return post('reading', props.actor, {
    case_id: props.record.id, revision: props.record.revision, action, participant: subject, ...extra,
  })
}
async function cancel(reason: string) {
  if (trial.value === 'idle' || trial.value === 'sending') return
  interrupted = true
  modal.value?.close()
  clearTimeout(timer)
  clearInterval(clock)
  feedback.value = reason
  if (!token) return
  trial.value = 'sending'
  try {
    const data = await reading('CANCEL', { token })
    if (!stopped) emit('done', data)
  } catch (e) {
    error.value = message(e)
    if (!stopped) emit('refresh')
  } finally { reset() }
}
function background() {
  if (document.hidden) void cancel('读图已中断，本次不计分。')
}
function showAnswer() {
  if (trial.value !== 'view') return
  if (document.hidden || performance.now() - started > 6500) {
    void cancel('读图中断或超时，请重新开始。')
    return
  }
  trial.value = 'answer'
  remaining.value = Math.max(0, Math.ceil((120000 - performance.now() + started) / 1000))
  clock = window.setInterval(() => {
    remaining.value = Math.max(0, Math.ceil((120000 - performance.now() + started) / 1000))
    if (!remaining.value) void cancel('答题已超时，请重新开始。')
  }, 250)
}
function onVisible() {
  if (interrupted || stopped || trial.value !== 'view') return
  if (document.hidden) return background()
  started = performance.now()
  timer = window.setTimeout(showAnswer, 5000)
}
async function start() {
  if (!ready.value || props.busy || trial.value !== 'idle' || !available.value.includes(number.value)) return
  emit('active', true)
  trial.value = 'loading'
  feedback.value = error.value = ''
  interrupted = false
  subject = number.value
  answer.value = { delta: '', basis: '', topic: '' }
  try {
    const data = await preview(props.record, props.actor, 'summary.png')
    if (stopped || interrupted) return reset()
    picture.value = URL.createObjectURL(data)
    const img = new Image()
    img.src = picture.value
    await img.decode()
    if (stopped || interrupted) return reset()
    const session = await reading('START')
    token = session.token
    if (stopped || interrupted || document.hidden) return await cancel('读图中断，请重新开始。')
    trial.value = 'view'
    modal.value!.showModal()
  } catch (e) {
    error.value = message(e)
    if (token) await cancel('打开图片失败，请重新开始。')
    else reset()
    emit('refresh')
  }
}
async function submit() {
  if (trial.value !== 'answer' || !token || !deltaValid.value || !answer.value.topic || !answer.value.basis) return
  trial.value = 'sending'
  clearInterval(clock)
  try {
    const data: Appeal = await reading('ANSWER', { token, ...answer.value })
    if (stopped) return
    feedback.value = '已提交第 ' + subject + ' 号答卷。'
    emit('done', data)
  } catch (e) {
    error.value = message(e)
    if (!stopped) emit('refresh')
  } finally { reset() }
}
onMounted(() => {
  number.value = available.value[0] || 1
  document.addEventListener('visibilitychange', background)
})
onUnmounted(() => {
  stopped = true
  document.removeEventListener('visibilitychange', background)
  void cancel('')
})
</script>

<template>
  <article class="read">
    <h2>五秒读图</h2>
    <p>让未看过此页的读者观察五秒。图片隐藏后，再请读者独立复述。切换到其他标签或取消练习时不计分。</p>
    <div class="stats" data-testid="appeal-scores">
      <div>已答卷<strong>{{ record.reading.answered }} / 10</strong></div>
      <div>答对<strong>{{ record.reading.correct }}</strong></div>
      <div>误读毛重<strong>{{ record.reading.gross }}</strong></div>
    </div>
    <p v-if="!record.preview || !record.spec.comparable || !record.frames.every(Boolean)" class="warning">请先生成可比较发货与退件净重的证据首页。</p>
    <p v-else-if="!available.length" class="notice">本版十个编号均已使用。{{ record.reading.correct >= 9 ? '练习达到九人答对的建议值。' : '练习未达到九人答对的建议值，请复查误读内容。' }}编号仅用于练习，现场盲测需另行确认参与者。</p>
    <div v-else class="controls">
      <label>读者编号
        <select v-model.number="number" data-testid="appeal-reader" :disabled="busy || trial !== 'idle'">
          <option v-for="n in 10" :key="n" :value="n" :disabled="!available.includes(n)">{{ n }} 号</option>
        </select>
      </label>
      <button data-testid="appeal-start" class="solid" :disabled="busy || trial !== 'idle' || !available.includes(number)" @click="start">开始读图</button>
    </div>
    <p class="notice" role="status" v-if="feedback || trial === 'loading'" data-testid="appeal-feedback">
      {{ trial === 'loading' ? '正在载入图片…' : feedback }}
    </p>
    <p role="alert" v-if="error" class="warning">{{ error }}</p>
    <p>建议至少 9 人答对。编号只用于本版练习去重，练习结果不能作为现场验收签认。</p>
    <Teleport to="body">
      <dialog ref="modal" aria-label="独立读图" class="appeal-veil" @cancel.prevent="cancel('已取消，本次不计分。')">
        <div v-if="trial === 'view'" class="slide">
          <img data-testid="appeal-slide" :src="picture" alt="本次练习的申诉首页" @load="onVisible" @error="cancel('图片读取失败。')">
        </div>
        <form v-else-if="trial === 'answer'" @submit.prevent="submit">
          <h2>刚才的材料说明了什么？</h2>
          <span>剩余 {{ remaining }} 秒</span>
          <label>争议内容
            <select data-testid="appeal-topic" v-model="answer.topic" required>
              <option value="">请选择</option>
              <option v-for="(label, k) in topics" :value="k" :key="k">{{ label }}</option>
            </select>
          </label>
          <label>相差多少克
            <input type="number" required min="0" max="30000" step="0.001" v-model.number="answer.delta" data-testid="appeal-delta">
          </label>
          <label>计算依据
            <select v-model="answer.basis" required data-testid="appeal-basis">
              <option value="">请选择</option>
              <option value="GROSS">发货与退件毛重</option>
              <option value="NET">发货与退件净重</option>
              <option value="OTHER">其他或不确定</option>
            </select>
          </label>
          <button type="submit" data-testid="appeal-answer" class="solid" :disabled="!deltaValid || !answer.topic || !answer.basis">提交答卷</button>
        </form>
        <p v-else>正在处理…</p>
        <button data-testid="appeal-cancel-read" :disabled="trial === 'sending'" @click="cancel('已取消，本次不计分。')">取消练习</button>
      </dialog>
    </Teleport>
  </article>
</template>

<style scoped>
.read{max-width:680px;margin:auto}
.controls{display:flex;flex-wrap:wrap;align-items:center;gap:12px;margin:20px 0}
.stats{display:grid;grid-template-columns:1.25fr 1fr 1fr;padding:14px;gap:5px;margin-top:20px;background:#eff5f4;border-radius:10px;color:var(--sub);font-size:14px}
.stats strong{display:block;font-size:20px;color:#143849}
.appeal-veil{padding:18px;max-width:min(99vw,1180px);max-height:100dvh;border:0;border-radius:8px;color:#233b48}
.appeal-veil::backdrop{background:#0c2430}
.slide img{display:block;max-width:100%;max-height:calc(100dvh - 110px);margin:auto;object-fit:contain}
form{display:grid;gap:14px;margin:0 0 12px;grid-template-columns:minmax(0,1fr);width:min(380px,77vw)}
form label{display:grid;gap:4px;align-items:center;grid-template-columns:auto minmax(0,1fr);font-size:14px}
form select{min-width:0;max-width:100%;font:inherit;background:white;color:#233b48;border:1px solid #bccbd4;border-radius:6px;padding:8px}
@media(max-width:550px){.stats{font-size:13px;padding:9px}.stats strong{font-size:17px}form label{grid-template-columns:minmax(0,1fr)}.appeal-veil{padding:10px}}
</style>
