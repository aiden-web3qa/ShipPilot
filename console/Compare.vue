<script setup lang="ts">
import {can} from './identity'
import {computed,ref,watch} from 'vue'
import {request} from './session'
const props=defineProps<{task?:{result:any,input_version:number,elapsed_ms:number|null,attempts:number,status:string}|null,label:string,base:string,auth:Record<string,string>}>()
const emit=defineEmits<{original:[],history:[],zoom:[src:string],changed:[]}>()
const result=computed(()=>props.task?.result)
const reason=ref(''),sample=ref(''),err=ref(''),busy=ref(false)
const captions:Record<string,string>={return:'本次退件',shipment:'发货原单',batch:'同批留样'}
const metric=(n:number|null)=>n==null?'未知':n.toFixed(3)
watch(()=>result.value?.comparison_id,()=>{sample.value='';reason.value='';err.value=''})
async function withdraw(){
 if(busy.value)return
 busy.value=true;err.value=''
 try{
  await request(props.base+'/withdraw',props.auth,{sample_id:sample.value,reason:reason.value})
  emit('changed')
 }catch(e){err.value=(e as Error).message}finally{busy.value=false}
}
</script>
<template>
<section data-testid="comparison">
 <div class="line"><h2>03　商品外观对照</h2><small v-if="task">第 {{task.input_version}} 版 · {{label}}</small></div>
 <p>原单与留样均为模拟参考图，拍摄时间按北京时间显示。分值按余弦换算到 0 至 1，只反映外观接近程度，无法证明是同一件商品。</p>
 <div v-if="task" class="actions"><button v-if="can('originals')&&can('risk')" @click="emit('original')">查看商品原图</button>
 <button v-if="task.attempts&&task.status!=='READY'" @click="emit('history')">查看分析记录</button>
 <span>{{task.elapsed_ms??'—'}} ms</span></div>
 <template v-if="result">
 <div class="metrics">
 <article v-for="k in ['shipment','batch']" :key="k">
 <small>{{captions[k]}} · {{result[k].count}} {{k==='shipment'?'帧':'份'}}</small>
 <div><b>{{metric(result[k].score)}}</b>　原始余弦 {{metric(result[k].cosine)}}</div>
 <p>{{result[k].reason||(k==='shipment'?'同一件取有效视角中位数':'按独立留样取中位数，至少三份')}}</p>
 <p v-for="s in result[k].samples" :key="s.sample_id">{{s.sample_id}}　{{s.views}} 帧　余弦 {{metric(s.cosine)}}</p>
 </article>
 </div>
 <div class="frames">
 <button v-for="(im,i) in result.images" :key="i" @click="emit('zoom',im.image)">
 <div class="frame"><img :src="im.image" :alt="captions[im.kind]+' '+im.sample_id">
 <i v-if="im.box" :style="{left:im.box[0]*100+'%',top:im.box[1]*100+'%',width:(im.box[2]-im.box[0])*100+'%',height:(im.box[3]-im.box[1])*100+'%'}"/></div>
 <strong>{{captions[im.kind]}} · {{im.sample_id}}</strong>
 <p>{{new Date(im.captured_at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})}}</p></button>
 </div>
 <details><summary>裁剪边界、参考范围与版本</summary>
 <p>{{result.sku}} · {{result.batch_id}} · {{result.packaging}} · {{result.backend}} · {{result.encoder.model}}</p>
 <p>本次退件裁剪区域　{{result.input_box||'未确认'}}（按左、上、右、下记录，坐标范围 0 至 1）</p>
 <p>空间 {{result.space_id}}　输入摘要 {{result.input_digest}}</p>
 <p v-for="(im,i) in result.images" :key="i">{{im.sample_id}}　左上至右下 {{im.box}}　{{im.quality}}</p>
 <p v-for="(r,i) in result.excluded" :key="i">已排除 {{r.sample_id}}　{{r.reason}}</p>
 </details>
 <details v-if="can('approve')&&!result.withdrawn&&result.batch.samples.length">
 <summary>撤回模拟留样</summary>
 <p>撤回会隐藏本店同批次所有引用该样本的比图结果。再次比较时仅使用仍有效的样本。</p>
 <form @submit.prevent="withdraw"><select required aria-label="留样编号" v-model="sample"><option value="">选择留样</option><option v-for="s in result.batch.samples" :key="s.sample_id">{{s.sample_id}}</option></select>
 <input maxlength="160" required aria-label="撤回原因" v-model.trim="reason" placeholder="撤回原因"><button :disabled="busy">确认撤回</button></form>
 <p v-if="err" class="warning">{{err}}</p>
 </details>
 </template>
</section>
</template>
<style scoped>
section{overflow-wrap:anywhere}.line,.actions{flex-wrap:wrap}.actions,form,details,.frames,.metrics{margin-top:16px}.actions{align-items:center}
summary{color:var(--teal)}
.metrics,.frames{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(min(100%,265px),1fr))}
article{padding:16px;background:#f4f7f8;border-radius:8px}
b{font-size:26px;font-variant-numeric:tabular-nums}
.frames{grid-template-columns:repeat(auto-fit,minmax(min(100%,165px),1fr))}
.frames button{padding:6px;min-width:0}.frames p{font-size:12px;margin-top:2px}
.frame{position:relative;margin-bottom:6px}.frame img{display:block;width:100%;border-radius:4px}.frame i{position:absolute;border:2px solid #1deec0;box-shadow:0 0 0 1px #1d5b4d}
</style>
