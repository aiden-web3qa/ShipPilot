import {explain} from './storage'
import {save} from './appeal'

export type Issue = {kind:string,id:string,issue:string,evidence_id:string,station:string}
export type Sample = {kind:'order'|'return'|'shipment'|'receiving',checked:number,total:number}
export type RecoveryResult = {
 id:string, run_id:string, snapshot_age_s:number, incident_id:string|null, at:string, actor:string, seconds:number, current:boolean, stale:boolean,
 consistent:boolean, anchored:boolean, audit:number, counts:Record<string,number>,
 differences:Issue[], lost_receipts:string[], blocked_stations:string[],
 replay:{holds:number, revocations:number, restricted:number, unresolved:number},
 scenarios:{kind:string,status:string,candidates:number,export_id:string}[], samples:Sample[], review:{actor:string,reason:string,at:string}|null, production_open:false
}
export type Point = {id:string,at:string,kind:string,eligible:boolean,available:boolean,result:RecoveryResult|null}
export type AuditEvent = {id:string,at:string,actor:string,action:string,reason:string}
export type ContinuityState = {
 active:string,simulated:true,protection:{stations:string[],id:string,count:number,at:string}|null,external:boolean,external_witness:boolean,fingerprint:string,points:Point[],events:AuditEvent[]
}
export type Signed = {report:RecoveryResult,signature_b64:string,public_key_b64:string,sha256:string,fingerprint:string}
export const groups:Record<string,string>={
 orders:'订单',cases:'售后单',evidence:'证据',receipts:'签收凭证',assets:'原件',holds:'冻结记录',exports:'导出记录',edge:'工位会话'
}
export const scenarios:Record<string,string>={normal:'正常单',refund:'仅退款',corrected:'错绑纠正',history:'跨版本案件'}
export const outcomes:Record<string,string>={EMPTY:'无样本',NO_EXPORT:'无可用导出',RESTRICTED:'限制重放',PREVIEW_ONLY:'仅预览一致',READY:'导出核验一致',MISMATCH:'重建不一致'}
export const sampleLabels:Record<string,string>={order:'订单',return:'退件',shipment:'发货录像',receiving:'收件录像'}
const faults:Record<string,string>={
 MISSING:'缺失',EXTRA:'多出记录',CHANGED:'内容有变',CORRUPT:'完整性异常',MISMATCH:'不一致',DAMAGED:'文件损坏',
 CROSS_LINK:'关联错位',WRONG_OBJECT:'对象错绑',VERSION:'版本不符',MISSING_FILE:'缺少文件'
}
export const issueLabel=(value:string)=>faults[value]||value
const labels:Record<string,string>={
 protect:'暂停异常工位',resolve:'解除异常拦截',inspect:'核查恢复点',review:'复核结果',report:'导出报告',check_failed:'核查失败',failed:'核查失败'
}
export const eventName=(action:string)=>labels[action.toLowerCase().replace(/^continuity_/,'')]||action
const errors:Record<string,string>={
 UNTRUSTED_KEY:'当前签名公钥与安装时登记的指纹不同，请保留现场并核对密钥。',
 BASELINE_MISSING:'缺少独立清单。请返回「备份与恢复」创建新的恢复点。',
 BASELINE_INVALID:'独立清单验证失败。请保留原件和副本，确认安装归属与签名。',
 NEWER_STATE:'业务记录或核查结果已更新。请刷新后重新核查。',
 SAME_OPERATOR:'核查人不能复核自己的结果。请另一名管理员登录复核。',
 REVIEWED:'已有管理员复核，请刷新查看。',
 REVIEW_REQUIRED:'当前结果尚未复核。请另一名管理员确认后再试。',
 REPORT_CHANGED:'报告与所选核查或公钥指纹不符，已停止下载。请刷新核对。',
 STALE_RESULT:'核查记录已变更。请刷新后核对最新结果。'
}
export function describe(message:string){
 return errors[message.split(' ')[0]]||explain(message)
}
export function concern(r:RecoveryResult){
 return !r.consistent||!r.anchored||!!(r.differences.length||r.blocked_stations.length||r.lost_receipts.length||r.replay.unresolved)
}
export function summary(r:RecoveryResult){
 if(r.stale)return '核查后有新业务'
 if(concern(r))return '存在待核差异'
 if(!r.current)return '历史恢复点'
 return '逐件核对一致'
}
export function download(packet:Signed,point:RecoveryResult,pin:string){
 if(!pin||!packet.report||packet.fingerprint!==pin||packet.report.id!==point.id||
    packet.report.run_id!==point.run_id||packet.report.production_open!==false||
    !packet.signature_b64||!packet.public_key_b64||!packet.sha256)throw Error('REPORT_CHANGED')
 save(new Blob([JSON.stringify(packet,null,2)],{type:'application/json'}),'recovery-'+point.run_id+'.json')
}
