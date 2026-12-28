<script setup lang="ts">
import {ref,onMounted} from 'vue'
import {request} from './session'
import {localTime} from './manage'
type Site={at:string,firmware:string,issues:string[],serials:Record<string,string>}
const sites=ref<Record<string,Site>>({}),error=ref('')
async function refresh(){
 error.value=''
 try{sites.value=(await request('/workbench/management/health',{})).sites}
 catch{error.value='暂时无法读取工位自检，请重试。'}
}
onMounted(refresh)
</script>
<template>
<section data-testid="iam-health">
 <div class="spread"><h2>设备健康</h2><button @click="refresh">刷新</button></div>
 <p role="alert" v-if="error">{{error}}</p>
 <article v-for="(s,id) in sites" :key="id"><h3>{{id}} · {{s.issues.length?'待排查':'自检通过'}}</h3>
 <p>{{localTime(s.at)}}　{{s.firmware}}</p>
 <p class="warning" v-if="s.issues.length">{{s.issues.join('、')}}</p>
 <p v-for="(v,k) in s.serials" :key="k">{{k}}　<code>{{v}}</code></p></article>
</section>
</template>
<style scoped>article{border-top:1px solid #dae4e5;margin-top:20px;overflow-wrap:anywhere}p{color:#435e64}</style>
