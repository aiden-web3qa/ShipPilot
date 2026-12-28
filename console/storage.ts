export type Drill = {
 at:string,seconds:number,orders:number,cases:number,evidence:number,receipts:number,files:number,holds:number,audit:number,anchored:number,consistent:boolean
}
export type Backup = {
 id:string,at:string,kind:string,bytes:number,verified_at:string|null,drill:Drill|null,eligible:boolean
}
export type Pending = {
 id:string,actor:string,reason:string,at:string,expires:string,approved:boolean,approver?:{username:string}
}
export type ArchiveEvent = {at:string,action:string,actor:string,id:string,reason:string}
export type StorageState = {
 active:string,interval_minutes:number,keep:number,external:boolean,healthy:boolean,last_error:string,last_auto:string|null,
 free_bytes:number,version:number,backups:Backup[],pending:Pending|null,events:ArchiveEvent[]
}
export type Decision='request'|'approve'|'cancel'
export type Action='backup'|'verify'|'drill'|Decision
export const labels:Record<Action,string>={
 backup:'立即备份',verify:'验证备份',drill:'恢复演练',request:'申请恢复',approve:'批准恢复',cancel:'取消恢复'
}
export const resultText:Record<Action,string>={
 backup:'已创建手动备份。',verify:'已完成备份校验。',drill:'恢复演练结束，请核对演练结果。',request:'已提交恢复申请，请由另一位管理员复核。',
 approve:'已批准恢复，重启后生效。',cancel:'恢复已取消。'
}
const kinds:Record<string,string>={auto:'自动备份',manual:'手动备份',shutdown:'退出备份',safety:'回退副本'}
export const kind=(key:string)=>kinds[key.toLowerCase()]||key
const verbs:Record<string,string>={
 ...labels,...kinds,backup:'备份完成',restore:'恢复业务数据',
 init:'初始化业务库',recovered:'异常后重新启动',restart:'服务启动',migrate:'数据库迁移',failed:'操作失败',expired:'恢复申请过期',invalidated:'恢复申请失效',prune:'备份清理'
}
export const verb=(key:string)=>verbs[key.toLowerCase()]||key
const errors:Record<string,string>={
 BACKUP_FAILED:'未能完成备份。请检查备份目录、空间和启动窗口中的记录。',
 BACKUP_BUSY:'备份任务正在运行，请稍后刷新。',BACKUP_INVALID:'备份未通过完整性校验。请保留异常副本，核查后再选其他备份。',
 BACKUP_MISSING:'找不到该备份，请刷新列表后重选。',DRILL_REQUIRED:'请先对该备份执行恢复演练，并核实结果一致。',
 NEWER_STATE:'备份后的业务记录已有变化。为保护最新记录，请重新备份并演练。',
 PENDING_CHANGE:'恢复申请状态已变化或已过期，请刷新后复核。',SAME_OPERATOR:'申请人不能批准自己的申请，请另一位管理员登录复核。',
 STATION_BUSY:'请先完成工位上正在进行的作业，再重试。',NO_SPACE:'备份位置可用空间不足。请保留证据和既有副本，核实容量后重试。',
 RECOVERY_FAILED:'恢复未完成。请保留现场数据，核对启动窗口和恢复记录。',REASON:'请填写 4 至 200 字操作原因。',
 ACCOUNT_DENIED:'此页面仅供账号安全管理员使用。',RECOVERY_MISMATCH:'隔离恢复结果与原始清单不一致。请保留异常副本并核对业务记录。',
 ACCESS_DENIED:'此页面仅供账号安全管理员使用。',LOGIN_REQUIRED:'会话已失效，请重新登录。'
}
export function explain(message:string){
 const code=message.split(' ')[0]
 return errors[code]||(/^[A-Z][A-Z0-9_]+$/.test(code)?'操作未完成，请根据错误代码核查。'+code:'未能确认操作结果。请检查启动窗口，刷新后核对操作记录。')
}
export function stamp(value:string|null){
 if(!value||!Number.isFinite(Date.parse(value)))return '暂无记录'
 return new Date(value).toLocaleString('sv-SE',{timeZone:'Asia/Shanghai',hourCycle:'h23'})
}
export function bytes(value:number){
 if(!Number.isFinite(value)||value<0)return '未知'
 const units=['B','KiB','MiB','GiB','TiB']
 let i=0
 while(value>=1024&&i<units.length-1){value/=1024;i++}
 return value.toLocaleString('zh-CN',{maximumFractionDigits:i===0?0:2})+' '+units[i]
}
