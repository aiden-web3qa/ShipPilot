import {save} from './appeal'

export const components=['queue','model','graph','stamp'] as const
export type Component=typeof components[number]
export type Operation='isolate'|'probe'|'cancel'|'recover'
export const names:Record<Component,string>={
 queue:'分析队列',model:'图像模型',graph:'新版关系查询',stamp:'第三方签时'
}
export const impact:Record<Component,string>={
 queue:'暂停派发分析任务，未完成的分析转人工。',
 model:'暂停自动分析和模型评估，改由人工核对原图。',
 graph:'使用原有关系查询，按原始材料核对关联线索。',
 stamp:'保留待签任务，先核对原签收凭证。未签时的材料不能标记为已签时。'
}
export const action:Record<Operation,string>={
 isolate:'隔离组件',probe:'探测并申请恢复',cancel:'撤销申请',recover:'复核并恢复'
}
export const eventNames:Record<string,string>={
 ...action,detect:'自动隔离',probe:'探测通过，申请恢复',failed:'探测失败',expired:'申请失效',restart:'服务重启'
}
export type Notice={isolated:Component[],now:string,simulated:true,assist_paused:boolean,stamp_paused:boolean}
type FaultAlert={component:Component,at:string,reason:string,actor:string,automatic:boolean}
type Scope={components:Component[],at:string}
type Request=Scope & {actor:string,reason:string,id:string,expires:string}
type Metrics={available:boolean,pending:number,manual:number,stamps:number,waiting:number,oldest_minutes:number,overdue:number,due_soon:number}
export type Board={
 simulated:true,field_signed:false,production_open:false,revision:number,now:string,fingerprint:string,
 isolated:Component[],alerts:FaultAlert[],metrics:Metrics,blockers:string[],pending:Request|null,
 last:null|Scope & {checks:Partial<Record<Component,boolean>>,ok:boolean},
 events:(Scope & {revision:number,action:string,actor:string,reason:string})[]
}
export const group=(list:Component[])=>list.map(k=>names[k]).join('、')
export function known(list:unknown):list is Component[]{
 return Array.isArray(list)&&new Set(list).size===list.length&&list.every(k=>components.includes(k))
}
const errors:Record<string,string>={
 FAULT_PROTECTED:'备份恢复或版本切换限制尚未解除，请先核对「备份与恢复」及「升级与回滚」。',
 FAULT_ASSIST:'「升级与回滚」仍暂停辅助分析。分析队列、图像模型和新版关系查询暂不能恢复。可单独核对签时。',
 FAULT_UNAVAILABLE:'隔离记录或积压暂未核实，请核查存储、业务库及后台任务后再申请恢复。',
 FAULT_STALE:'故障状态已变化，本次操作未执行。',
 FAULT_PENDING:'已有恢复申请，请先复核或撤销。',
 FAULT_SCOPE:'组件状态与所选范围不符，请重新核对。',
 FAULT_ACTOR:'请由申请人以外的另一位账号安全管理员复核。',
 FAULT_EXPIRED:'申请已过期，请重新探测。',
 FAULT_PROBE:'探测未通过，请保留隔离，检查异常后重试。',
 FAULT_CHANGED:'组件或申请人信息已变更，请重新核对。',
 FAULT_STATE:'不能确认当前故障状态，请保留操作记录并联系值班人员。',
 FAULT_REPORT:'下载内容与当前记录或签名指纹不符，下载已停止。',
 FIELDS:'请检查所选操作和组件范围。',REASON:'请用一行填写 4 至 200 个可打印字符。',
 ACCOUNT_DENIED:'此页面仅供账号安全管理员使用。',UNTRUSTED_KEY:'签名公钥指纹不符，请停止分发并联系值班人员。'
}
export function describe(code:string){
 return errors[code]||'操作结果尚未确认，请核对操作记录。'
}
export function blocks(codes:string[],parts:Component[]){
 return codes.some(c=>c!=='FAULT_ASSIST'||parts.some(k=>k!=='stamp'))
}
export function download(packet:any,state:Board){
 const d=packet?.report
 if(!d||d.format!=='fault/1'||d.simulated!==true||d.field_signed!==false||d.production_open!==false||
    d.revision!==state.revision||!known(d.isolated)||d.isolated.length!==state.isolated.length||
    !state.isolated.every(k=>d.isolated.includes(k))||!Array.isArray(d.events)||!d.events.length||
    !state.fingerprint||packet.fingerprint!==state.fingerprint||!packet.public_key||!packet.sha256||!packet.signature)
   throw Error('FAULT_REPORT')
 save(new Blob([JSON.stringify(packet,null,2)],{type:'application/json'}),'fault-'+state.revision+'-'+packet.sha256.slice(0,12)+'.json')
}
