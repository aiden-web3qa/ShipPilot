import type { Site } from './session'
import {save} from './appeal'
import {explain} from './storage'

export const components = ['service','ST-03','RC-02'] as const
export type Component = typeof components[number]
export type Scope = Component|'assist'|'exports'
export type Version = 'v1'|'v2'
export type Versions = Record<Component,Version>
export type Fault = Component|'none'
export type Change = 'plan'|'apply'|'cancel'|'rollback'|'pause'|'resume'|'recover'
export const scopes:Scope[] = [...components,'assist','exports']
export const labels:Record<Scope,string> = {
 service:'业务服务','ST-03':'发货工位','RC-02':'退货工位',assist:'辅助分析',exports:'材料交付',
}
export const limits:Record<Scope,string> = {
 service:'暂停订单导入、新售后、两工位新班次和扫码。在录作业可继续封存、上传。',
 'ST-03':'暂停发货台 ST-03 的新班次和扫码。已开始的录像可继续封存、上传。',
 'RC-02':'暂停退货台 RC-02 的新班次和扫码。已开始的录像可继续封存、上传。',
 assist:'暂停新识别请求、关系分析和影子评估。保留人工确认、历史查询和样本撤回。',
 exports:'暂停生成新材料、授权和对外提交。可以撤销授权、核对回执和按权限查阅旧材料。'
}
export type Flight={
 station:Site,recording:number,pending:number,unverified:number,verified:number,quarantined:number
}
export type Health={component:Component,version:Version,ok:boolean,sha256:string}
type Pending={
 id:string,kind:'upgrade'|'rollback',actor:string,at:string,expires_at:string,reason:string,
 target:Versions,fault:Fault,digest:string,backup_id:string
}
type SwitchResult={
 id:string,kind:Pending['kind'],actor:string,reviewer:string,at:string,reason:string,trigger?:'approval'|'watchdog',
 status:'APPLIED'|'ROLLED_BACK'|'ISOLATED',error:string,seconds:number,before:Versions,target:Versions,
 after:Versions,differences:number,backup_id:string,approval:string,fault:Fault,before_digest:string,after_digest:string
}
export type SwitchState={
 revision:number,simulated:true,production_open:false,fingerprint:string,
 active:Versions,previous:Versions|null,paused:Scope[],stations:Flight[],counts:Record<string,number>,
 blockers:string[],pending:Pending|null,last:SwitchResult|null,isolated:boolean,health:Health[],
 free_mb:number,events:{action:string,actor:string,at:string,reason:string,id:string}[]
}
export const titles:Record<Change,string>={
 plan:'申请切换',rollback:'申请回滚',pause:'暂停入口',resume:'恢复入口',cancel:'取消申请',
 apply:'复核并执行',recover:'复验并解除隔离'
}
const records:Record<string,string>={
 ...titles,upgrade:'版本切换',expired:'申请已过期',invalidated:'申请已失效',isolated:'业务隔离',
 applied:'切换通过',rolled_back:'自动回退',failed:'操作未完成',report:'下载签名报告',
 watchdog:'运行中验签异常',switching:'开始执行',activated:'启用目标版本',isolate:'隔离业务',auto_rollback:'自动回退',recovered:'隔离已解除',interrupted:'切换中断'
}
export const eventLabel=(k:string)=>records[k.toLowerCase().replace(/^switch_/,'')]||k
export function outcome(last:SwitchResult){
 if(last.trigger==='watchdog')return last.status==='ROLLED_BACK'?'运行中校验失败，已自动回退':'运行中校验失败，已隔离'
 if(last.status==='ROLLED_BACK')return '验证失败，已自动回退'
 if(last.status==='ISOLATED')return '验证失败，已隔离'
 return last.kind==='rollback'?'回滚验证通过':'切换验证通过'
}
const failures:Record<string,string>={
 SWITCH_VERSION:'版本无效，请核对已安装的兼容版本。',
 SWITCH_PACKAGE:'组件签名或文件摘要不符。请核实安装材料。',
 SWITCH_INCOMPATIBLE:'所选服务与工位版本不兼容。请重新选择。',
 SWITCH_STATION:'工位配置异常，请先检查工位连接和版本。',
 SWITCH_QUEUE:'当前队列格式不兼容。请保留待传记录并选择兼容版本。',
 SWITCH_SCHEMA:'当前数据库结构不兼容，请核实迁移记录。',
 SWITCH_NO_SPACE:'磁盘空间不足。请核对备份和临时目录容量。',
 SWITCH_MANIFEST:'工位清单未通过验证。请保留原件，核实格式和签名。',
 SWITCH_PROBE:'运行检查未通过。请检查服务组件和工位连接。',
 SWITCH_INTERRUPTED:'上次切换中断，已尝试退回原版本。请检查执行结果。',
 SCAN_WAITING:'仍有等待处理的扫码记录。请先核实包裹归属。',
 TRANSFER_ACTIVE:'仍有材料正在上传。请等待传输结束后刷新。',
 READER_ACTIVE:'仍有查看中的材料或未过期的读取授权。请结束查看，等待授权到期或撤销后刷新。',
 SWITCH_REVIEW:'在途或止损记录已变化，请新建备份，在「恢复核查」中双人复核，再由复核人重新验证。',
 UNTRUSTED_KEY:'公钥指纹与登记值不一致。请保留现场并核对密钥。',
 STATION_BUSY:'仍有工位作业未结束。请先封存录像，核对待传任务。',
 JOB_RUNNING:'仍有后台任务执行中。请在任务结束后刷新。',
 DELIVERY_UNCERTAIN:'有未确认的交付结果。请先核对平台回执，勿重复提交。',
 CLEANUP_ACTIVE:'原件清理正在进行。请等待清理完成并核对处置记录。',
 INTEGRITY:'检测到完整性异常。请在「恢复核查」中核实受影响的原件。',
 CHECK_FAILED:'未能核实在途记录。请保留原件，检查工位连接和业务库。',
 LOW_SPACE:'磁盘剩余空间不足。请先确认备份和临时目录容量。',
 PENDING_CHANGE:'有未办结的恢复申请。请先到「备份与恢复」核实。',
 RUNTIME_FAILED:'应用版本未通过检查。请核对安装材料和签名。',
 SWITCH_STALE:'另一位管理员已更新操作记录。请刷新后核实结果，再决定是否重提。',
 SWITCH_BUSY:'已有待复核申请。请先核实申请记录。',
 SWITCH_BLOCKED:'切换前检查未通过。请刷新后按页面提示处理。',
 SWITCH_CHANGED:'提交申请后，在途作业或版本已变化。请刷新后取消旧申请，重新核对。',
 SWITCH_EXPIRED:'申请已过期。请刷新，核对当前业务后再申请。',
 SWITCH_ISOLATED:'当前业务处于隔离状态。请核实兼容版本并重新验证。',
 SWITCH_TARGET:'目标组合不可用，请检查三个组件的版本和兼容性。',
 SWITCH_NO_CHANGE:'目标版本与当前相同。请至少更改一个组件。',
 SWITCH_PREVIOUS:'没有可回滚的兼容组合。请核对切换记录。',
 SWITCH_REPORT:'报告与所选切换或公钥指纹不一致。请刷新核对，勿分发文件。',
 SAME_OPERATOR:'申请人不能复核自己的申请。请另一位管理员登录。',
 FIELDS:'提交内容有误，请刷新后重新选择。',
 PROBE_FAILED:'新版本未通过运行检查。请检查版本与工位连接。',
 RECONCILIATION_HOLD:'完整性异常尚未解除，请先在「恢复核查」排查。',
}
export function describe(message:string){
 const code=message.split(' ')[0]
 return failures[code]||explain(message)
}
export function download(packet:{report:SwitchResult&{production_open:boolean,simulated:boolean},fingerprint:string,sha256:string,public_key:string,signature:string},state:SwitchState){
 const doc=packet?.report
 const last=state.last
 if(!last||!doc||!state.fingerprint||packet.fingerprint!==state.fingerprint||doc.id!==last.id||
    doc.trigger!==last.trigger||doc.status!==last.status||doc.actor!==last.actor||doc.reviewer!==last.reviewer||
    doc.production_open!==false||doc.simulated!==true||!packet.public_key||!packet.signature||!packet.sha256||
    !components.every(key=>doc.after?.[key]===last.after[key]))throw Error('SWITCH_REPORT')
 save(new Blob([JSON.stringify(packet,null,2)],{type:'application/json'}),'switch-'+doc.id+'.json')
}
