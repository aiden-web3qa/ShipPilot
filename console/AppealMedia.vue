<script setup lang="ts">
import { onUnmounted, ref, watch } from 'vue'
import { message, preview, type Appeal } from './appeal'
import type { Actor } from './shift'

const props = defineProps<{ record: Appeal, actor: Actor, file: string, label: string, marker?: { x: number, y: number } }>()
const emit = defineEmits<{ mark: [x: number, y: number] }>()
const src = ref('')
const error = ref('')
const dialog = ref<HTMLDialogElement>()
let epoch = 0
function clear() {
  epoch++
  dialog.value?.close()
  if (src.value) URL.revokeObjectURL(src.value)
  src.value = error.value = ''
}
async function load() {
  clear()
  const id = epoch
  try {
    const blob = await preview(props.record, props.actor, props.file)
    if (id === epoch) src.value = URL.createObjectURL(blob)
  } catch (e) {
    if (id === epoch) error.value = message(e)
  }
}
function mark(event: MouseEvent) {
  if (!props.marker || !src.value) return
  const rect = (event.currentTarget as HTMLElement).getBoundingClientRect()
  const percent = (v: number) => Math.max(0, Math.min(100, Math.round(v * 100)))
  emit('mark', percent((event.clientX - rect.left) / rect.width), percent((event.clientY - rect.top) / rect.height))
}
watch(() => [props.record.id, props.record.revision, props.actor, props.file].join(':'), load, { immediate: true })
onUnmounted(clear)
</script>

<template>
  <div class="media">
    <p role="alert" class="warning" v-if="error">{{ error }} <button @click="load">重试</button></p>
    <p v-else-if="!src">正在核对文件摘要…</p>
    <video v-else-if="file.endsWith('.mp4')" :src="src" :aria-label="label" controls muted playsinline
      data-testid="appeal-clip" @error="error = '当前浏览器无法播放此派生片段。'"></video>
    <div v-else-if="marker" class="mark" @click="mark">
      <img :src="src" :alt="label" data-testid="appeal-placement">
      <i :style="{ left: marker.x + '%', top: marker.y + '%' }"></i>
    </div>
    <template v-else>
      <button class="open" @click="dialog?.showModal()" :aria-label="'放大' + label" data-testid="appeal-zoom">
        <img :src="src" :alt="label" data-testid="appeal-image">
      </button>
      <Teleport to="body">
        <dialog ref="dialog" :aria-label="label" class="appeal-zoom">
          <div><strong>{{ label }}</strong>
            <button @click="dialog?.close()" data-testid="appeal-close">关闭</button>
          </div>
          <div class="scroll"><img :src="src" :alt="label"></div>
        </dialog>
      </Teleport>
    </template>
  </div>
</template>

<style scoped>
.media{background:#e8eff2;padding:6px;border-radius:9px;min-width:0}
p{padding:15px;margin:0}
.open{padding:0;display:block;width:100%;border:0;cursor:zoom-in;background:none}
.media img,video{width:100%;display:block;border-radius:5px}
.mark{cursor:crosshair;position:relative;overflow:hidden}
.mark i{position:absolute;transform:translate(-50%,-50%);border:3px solid #f9bc47;border-radius:50%;width:18px;height:18px;box-shadow:0 0 0 2px #172a38, inset 0 0 0 2px #172a38;pointer-events:none}
.appeal-zoom{border:none;padding:12px;border-radius:10px;color:#203746;max-width:98vw;max-height:98dvh}
.appeal-zoom::backdrop{background:#102532df}
.appeal-zoom>div:first-child{display:flex;align-items:center;justify-content:space-between;gap:10px;padding-bottom:10px}
.scroll{overflow:auto;max-height:calc(98dvh - 94px);max-width:calc(98vw - 24px)}
.scroll img{display:block}
</style>
