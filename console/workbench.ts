import {can} from './identity'
import {ref} from 'vue'
export const desks = {
  shipping:{name:'发货工作台',short:'发货',user:'打包员',actor:'ST-03',panels:{capture:'扫码装箱',archive:'封存签收'},
    icon:'M2 6h13v11H8m-4 0H2v-4m13-4h4l3 4v4h-2m-5 0h1M1 9h7M1 12h4 M8 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0M20 18a2 2 0 1 1-4 0 2 2 0 0 1 4 0'},
  returns:{name:'退货工作台',short:'退货',user:'收件员',actor:'RC-02',panels:{capture:'收件拆箱',archive:'封存签收',inspect:'交接与验货'},
    icon:'M3 7l9-4 9 4-9 4-9-4v9l5 2.5M21 7v5m-9-1v3m-4-9 9 4M14 15l-3 3 3 3m-3-3h7a4 4 0 0 0 4-4'},
  service:{name:'售后工作台',short:'售后',user:'售后专员',actor:'reviewer',panels:{intake:'售后受理',docket:'案件与补证',appeal:'申诉交付'},
    icon:'M3 13v-2a9 9 0 0 1 18 0v6a4 4 0 0 1-4 4h-5M3 11h4v6H5a2 2 0 0 1-2-2zM21 11h-4v6h4M10 21h2'},
  risk:{name:'风控工作台',short:'风控',user:'风控复核员',actor:'inspector',panels:{triage:'风险复核',assist:'图像与关联',binding:'认领与审批'},
    icon:'M12 2l8 3v6q0 7-8 11-8-4-8-11V5zM8 11l3 3 5-6'},
  manage:{name:'管理后台',short:'管理',user:'仓库主管',actor:'lead',panels:{overview:'运营总览',stations:'工位与设备',access:'岗位权限',control:'停复工与交接',audit:'审计记录'},
    icon:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z'}
} as const
// Pending writes live only for this authenticated lab snapshot.
export type Unconfirmed={key:string,body:Record<string,unknown>,ref:string}
const waiting=new WeakMap<object,Partial<Record<Desk,Unconfirmed>>>()
export function unsettled(lab:object){
 if(!waiting.has(lab))waiting.set(lab,{})
 return waiting.get(lab)!
}
export type Desk = keyof typeof desks
type Route = {desk:Desk,panel:string,focusId?:string}
export const roles = Object.keys(desks) as Desk[]
export const route = ref<Route>()
export const trialEnabled=ref(false)
export const hosted=ref(false)
export const chainEnabled=ref(false)
export const chainStation=ref('')
export const stampEnabled=ref(false)
export function available(d:Desk){
 const panels:Record<string,string>=Object.fromEntries(Object.entries(desks[d].panels).filter(([p])=>{
   if(d==='service'&&p==='appeal')return can('appeal')||can('approve')
   if(d==='risk'&&(p==='triage'||p==='assist'))return can('risk')||can('approve')
   if(d==='risk'&&p==='binding')return can('approve')
   if(d==='manage'&&p==='stations')return can('manage')||can('ops')
   if(d==='manage'&&p==='audit')return can('audit')
   return can(d)
 }))
 if(chainEnabled.value&&can(d)&&(!chainStation.value||chainStation.value===desks[d].actor)){
   if(d==='shipping'||d==='returns')panels.chain='原片采集'
   if(d==='manage')panels.chain='中央原件'
 }
 if(chainEnabled.value&&!chainStation.value&&can(d))panels.orders='订单中心'
 if(trialEnabled.value){
   if(d==='manage'&&(can('manage')||can('approve')))panels.trial='试点与班次'
   if((d==='shipping'||d==='returns')&&can(d))panels.trial='我的班次'
 }
 if(stampEnabled.value&&d==='manage'&&can('approve'))panels.stamp='签收与签时'
 if(hosted.value&&d==='manage'&&(can('manage')||can('ops')))panels.hosting='服务与费用'
 if(chainEnabled.value&&!chainStation.value&&((d==='manage'&&can('manage')&&can('approve'))||(d==='risk'&&can('risk'))))panels.samples='业务样本库'
 return panels
}
export function allowed(){return roles.filter(d=>Object.keys(available(d)).length)}
function target(d:Desk,p?:string,focusId?:string):Route{
  const panels=Object.keys(available(d))
  if(!panels.length)throw Error('该账号无权进入此岗位。')
  return {desk:d,panel:p&&panels.includes(p)?p:panels[0],focusId}
}
export function restore(){
  const q=new URLSearchParams(location.search),d=q.get('desk') as Desk
  const focus=!location.hash && typeof history.state?.focusId==='string'?history.state.focusId:undefined
  route.value=allowed().includes(d)?target(d,q.get('panel')||undefined,focus):undefined
}
restore()
export function go(d?:Desk,p?:string,focusId?:string){
  if(d&&!allowed().includes(d))return
  const next=d?target(d,p,focusId):undefined
  const uri=location.pathname+(next?'?'+new URLSearchParams({desk:next.desk,panel:next.panel}):'')
  const state=focusId?{focusId}:null
  if(uri!==location.pathname+location.search)history.pushState(state,'',uri)
  else history.replaceState(state,'',uri)
  route.value=next
  window.scrollTo(0,0)
}
