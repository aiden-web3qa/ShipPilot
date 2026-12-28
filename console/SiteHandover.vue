<script setup lang="ts">
import {ref,onMounted} from 'vue'
import {type Site,request} from './session'
const props=defineProps<{station:Site}>()
const emit=defineEmits<{done:[]}>()
type View={station:Site,revision:number,pending:number,active:null|{session_id:string,operator:string,state:string,tail:string}}
const view=ref<View>(),reason=ref(''),error=ref(''),busy=ref(false),confirm=ref(false)
async function read(){
 confirm.value=false;busy.value=true;view.value=undefined;error.value=''
 try{view.value=await request('/floor/handover?station='+props.station,{})}
 catch{error.value='未能核对工位。请刷新后重试。'}
 finally{busy.value=false}
}
async function stop(){
 const v=view.value
 if(!v||busy.value||!confirm.value)return
 busy.value=true
 try{
   await request('/floor/handover',{},{
     station:props.station,revision:v.revision,session_id:v.active?.session_id||null,reason:reason.value.trim()
   })
   reason.value='';emit('done');await read()
 }catch{await read();error.value='工位状态已变化或无法中止，请重新核实。'}
 finally{busy.value=false}
}
onMounted(read)
</script>
<template>
<section data-testid="iam-handover">
 <div class="spread"><h2>异常交接 · {{station}}</h2><button :disabled="busy" @click="read">核对工位</button></div>
 <p v-if="error" role="alert" class="warning">{{error}}</p>
 <template v-if="view">
  <p v-if="view.active">原操作员 {{view.active.operator}}　单号尾号 {{view.active.tail||'未识别'}}　等待 {{view.pending}} 件</p>
  <p v-else>当前没有录像，等待 {{view.pending}} 件。</p>
  <p v-if="view.active?.state==='CLOSING'">封存中，请等待签收结果。</p>
  <template v-else-if="view.active||view.pending">
    <p class="warning">仅用于原操作员无法继续时。中止会保留原记录并撤销等待队列。请先隔离实物，核对后由新操作员重新扫码。</p>
    <label>异常交接原因<textarea maxlength="300" v-model="reason"/></label>
    <label><input type="checkbox" v-model="confirm"> 已核对实物及待处理记录</label>
    <button class="amber" :disabled="busy||!confirm||reason.trim().length<4" @click="stop">{{view.active?'中止录像并清空等待队列':'清空等待队列'}}</button>
  </template>
 </template>
</section>
</template>
