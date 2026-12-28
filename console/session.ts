import {trialNotice} from './trial'
import {client,invalidate,pollingAllowed,principal,secure,snapshotSignal} from './identity'
export const openPilot = new URLSearchParams(location.search).has('pilot')
const key = location.hash.slice(1) || sessionStorage.getItem('demo') || ''
const route = new URLSearchParams(location.search)
const view = new URLSearchParams()
for (const k of ['desk','panel']) if (/^[a-z]{1,20}$/.test(route.get(k)||'')) view.set(k,route.get(k)!)
history.replaceState(location.hash ? null : history.state, '', location.pathname+(view.size?'?'+view:''))
if (key) sessionStorage.setItem('demo',key)
type Headers = Record<string,string>
export function switchNotice(code:string){
  if(code.startsWith('TRIAL_'))return trialNotice(code)
  if(code==='SWITCH_PAUSED')return '该入口已暂停。已开始的录像可继续封存，历史记录仍可按权限查询。请联系值班管理员。'
  if(code==='SWITCH_ISOLATED')return '版本核验未通过，业务已隔离。请保留在途作业并联系值班管理员。'
  return ''
}
export async function request(path:string, auth?:Headers, body?:unknown,idempotencyKey?:string) {
  const owner=principal.value
  // Ignore stale identity snapshots before they can trigger a follow-up request.
  // Leave submitted writes alone: their result must still be reconciled.
  const signal=secure.value&&body===undefined&&path==='/lab/state'?snapshotSignal():path.startsWith('/workbench/handoffs')?AbortSignal.timeout(20000):undefined
  if(secure.value&&body===undefined&&!pollingAllowed())throw Error('LOGIN_REQUIRED')
  const headers:Headers = secure.value?{...auth,...client()}:auth ? {...auth} : {'X-Lab-Key':key}
  if (body !== undefined){
    headers['Content-Type']='application/json'
    if (auth) headers['Idempotency-Key']=idempotencyKey || (body as {command_id?:string})?.command_id || crypto.randomUUID()
  }
  const response=await fetch(path, {method:body===undefined?'GET':'POST', headers,body:JSON.stringify(body),cache:'no-store',signal})
  if (!response.ok) {
    const info=await response.json().catch(()=>({}))
    if(response.status===401&&principal.value===owner&&!signal?.aborted&&pollingAllowed())invalidate()
    if (response.status===403 && !auth&&!secure.value) throw Error('请使用本次启动窗口给出的完整地址打开联调台。')
    throw Error((info.code || '请求失败')+' · HTTP '+response.status+(info.request_id?' · '+info.request_id:''))
  }
  const data=await response.json()
  if(secure.value&&body===undefined&&(signal?.aborted||principal.value!==owner||!pollingAllowed()))throw Error('LOGIN_REQUIRED')
  return data
}
export type Site = 'ST-03'|'RC-02'
type Snapshot = {source_version:number,event_id:string, packages:{package_id:string,tracking_no:string,lines:{package_line_id:string}[]}[]}
export type Lab = {
  hosted?:boolean
  chain?:boolean,chain_station?:string,
  storage?:boolean,faults?:boolean,trial?:boolean,continuity?:boolean,switching?:boolean,reviewers?:string[],managers?:string[],pilot:boolean,phase3:boolean,phase2:boolean,pg:string,edge:number,orders:number,audit:number,sample:Snapshot,
  tape:{step:number,operationId:string,method:string,path:string,response:object}[],
  sites:Record<Site,{fallback:string,role:string}>,shift:Record<Site,object>,auth:Record<string,Headers>,
  recent:{seq:number,action:string,actor:string}[]
}
export type Candidate = {package_id:string,order_id:string,scan_tail:string,source_version:number}
export type Status = {problems:string[],station_version:number,controller_epoch:number,state:string,online:boolean,expires_at:string|null,available_bytes:number,backlog:number}
export type Walk = {longest:number,shortest:number,missing:string[],rows:{station:string,kind:string,lighting:string,readable:boolean,foreign_label:boolean,elapsed_ms:number,timeline:Record<string,number>}[]}
