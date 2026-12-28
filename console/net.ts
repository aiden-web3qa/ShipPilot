import { request } from './session'

export const roles = { 'ST-03':'SHIP', 'ST-04':'SHIP', 'RC-02':'RETURN', 'RC-03':'RETURN' } as const
export const lanes = { SHIP:'发货', RETURN:'退货' }
export const stages = {
  QUEUED: '待领取', LEASED: '工位已领取', CAPTURING: '模拟录制中',
  HOLD: '中断待核对', RELEASED: '已交回', DONE: '中央已签收',
}
export const labels = {
  assign:'派单', transfer:'转派', review:'核对中断', resume:'重新派单', claim:'认领告警', close:'复核关闭',
}
export type Action = keyof typeof labels
export type Command = { id:string, revision:number, action:Action } & Record<string, unknown>
export type Site = {
  station:keyof typeof roles, kind:keyof typeof lanes, device:string, online:boolean, ready:boolean,
  health:string, pending:number, last:number, job:string,
}
export type Job = {
  id:string, parcel:string, station:keyof typeof roles, stage:keyof typeof stages, at:number, receipt:string,
}
export type Alert = {
  id:string, station:keyof typeof roles, first:number, code:string, cleared:boolean, closed:boolean, claimed:string,
}
export const runtimeNames = {
  STARTING:'等待首份备份', RUNNING:'服务正常', STOPPED:'已停服', FAILED:'服务异常',
  STALE:'服务心跳超时', DEGRADED:'备份或巡检异常', UNKNOWN:'状态待核实',
}
type Runtime = {
  state:keyof typeof runtimeNames, at:number, last_success:number, next_due:number, expires:number,
  failures:number, ready:boolean,
}
export type State = {
  runtime?:Runtime,
  enabled:true, writable:boolean, warehouse:'WH1', simulated:true, production_open:false, at:number, revision:number,
  stations:Site[], alerts:Alert[], jobs:Job[], replayed?:boolean,
  events:{at:number, actor:string, station:string, action:string, detail:string}[],
}

const health:Record<string,[string,string]> = {
  OFFLINE:['心跳超时','先到原工位确认网络、待传记录和实物。已领取的任务需由原工位交回。'],
  CAMERA:['摄像头异常','核对双路画面和工位自检，保留中断记录。'],
  SCALE:['电子秤异常','检查接线、回零和测试件重量。'],
  SCANNER:['扫码枪异常','检查工位绑定与测试标签识别。'],
  LOW_DISK:['空间不足','核对本地待传材料并扩容，勿删除未签收的原件。'],
  STOPPED:['节点已停用','核对待传记录，再由原工位重启节点并检查心跳。'],
  REVOKED:['绑定已撤销','核对原设备在途作业，再请管理员配置新绑定。'],
  UNBOUND:['尚未绑定','请管理员在中央服务登记工位并在目标设备完成绑定。'],
  WAITING:['等待心跳','请在工位启动节点，并检查服务地址和证书。'],
  BACKLOG:['待补传','核对工位待传队列与中央签收记录。'],
}
export function explain(code:string) {
  return health[code] || ['状态待核对','请核对工位状态、连接记录及最新自检结果。']
}
export function status(site:Site) {
  if (!site.device) return '尚未绑定'
  if (!site.online) return !site.last ? '等待心跳' : '离线'
  if (site.health !== 'OK') return explain(site.health)[0]
  if (site.pending) return '待补传'
  if (site.job) return '有在途任务'
  return site.ready ? '可派单' : '暂停派单'
}
export function isFree(site:Site) {
  return !!site.device && site.online && site.health==='OK' && site.ready && !site.job && site.pending===0
}
export const stamp = (seconds:number) => seconds
  ? new Date(seconds*1000).toLocaleString('zh-CN',{ timeZone:'Asia/Shanghai', hour12:false }) : '暂无'

const events:Record<string,string> = {
  ...labels, bind:'绑定设备', revoke:'撤销绑定', detect:'发现异常', clear:'恢复信号', recur:'异常复发', recheck:'重新核对',
  lease:'工位领取', start:'模拟开录', finish:'中央签收', release:'工位交回', hold:'中断待核对',
}
export const eventLabel = (code:string) => events[code.toLowerCase()] || code
export function eventDetail(event:State['events'][number]) {
  const parts = event.detail.split(' · ')
  if (['detect','clear','recur','recheck','claim','close'].includes(event.action)) {
    parts[0] = explain(parts[0])[0]
  }
  return parts.join(' · ')
}

const errors:Record<string,string> = {
  DR_NOT_READY:'中央服务或备份未就绪，已暂停新派单。请联系运维核对。',
  DR_ISOLATED:'恢复库正在隔离核对，暂时不能办理。',
  NET_ROTATING:'中央证书正在切换，请稍后重新核对。',
  NET_STALE:'其他窗口或工位已更新任务，请刷新并重新核对。',
  NET_CONFLICT:'编号或请求已有记录，请刷新核对任务和签收情况。',
  NET_BUSY:'目标工位正在作业，请先核对任务进度。',
  NET_BLOCKED:'目标工位未就绪，请核对绑定、心跳、待传记录与告警。',
  NET_STAGE:'作业阶段已变化，请确认原工位是否已领取或交回。',
  NET_OWNER:'告警经办人已变化，请刷新并核对认领记录。',
  NET_ALERT:'请重新确认告警是否已恢复、由谁认领。',
  NET_LIMIT:'已达演练上限，请联系管理员。',
  NET_PROTECTED:'暂时无法派单，请联系管理员核对保护状态。',
  NET_UNAVAILABLE:'无法读取中央服务，请保留原工位记录并检查中央服务。',
  NET_DATABASE:'暂时无法读取中央记录，请联系管理员检查数据库和磁盘。',
  NET_DISABLED:'中央服务未启用，请核对工作台的启动配置。',
  FIELDS:'请核对模拟包裹编号和填写的依据。',
  ACCESS_DENIED:'主管权限已失效，请重新登录。',
}
export function explainError(error:unknown) {
  const message = error instanceof Error ? error.message : ''
  const code = message.split(' ')[0]
  return {
    denied: /HTTP (401|403)/.test(message) && code!=='NET_OWNER',
    uncertain: !/HTTP 4\d\d/.test(message),
    note: errors[code] || '未确认最新状态，请核对中央服务后重试。',
  }
}
const count = (n:number) => Number.isSafeInteger(n) && n>=0
const str = (v:unknown) => typeof v==='string'
const siteName = (s:string) => Object.hasOwn(roles,s)
export async function exchange(command?:Command):Promise<State|undefined> {
  const data:State|{enabled:false} = command
    ? await request('/network/actions',{},command,command.id)
    : await request('/network/state')
  if (data?.enabled===false) return
  const rt=data?.runtime
  if (rt!==undefined && (!rt || !Object.hasOwn(runtimeNames,rt.state) ||
      ![rt.at,rt.expires,rt.last_success,rt.next_due,rt.failures].every(count) ||
      rt.ready!==(rt.state==='RUNNING'))) throw Error('NET_UNAVAILABLE')
  if (data?.enabled!==true || typeof data.writable!=='boolean' || data.simulated!==true || data.production_open!==false || data.warehouse!=='WH1' ||
      !count(data.revision) || !count(data.at) || !Array.isArray(data.jobs) || !Array.isArray(data.alerts) ||
      !Array.isArray(data.events) || !Array.isArray(data.stations) || data.stations.length!==4 ||
      !Object.keys(roles).every(name=>data.stations.some(s=>s.station===name && s.kind===roles[s.station] &&
        str(s.job) && str(s.device) && str(s.health) && typeof s.online==='boolean' && typeof s.ready==='boolean' &&
        count(s.pending) && count(s.last))) ||
      !data.jobs.every(j=>siteName(j.station) && Object.hasOwn(stages,j.stage) && str(j.id) &&
        str(j.parcel) && count(j.at) && str(j.receipt)) ||
      !data.alerts.every(a=>siteName(a.station) && str(a.id) && str(a.claimed) && str(a.code) &&
        typeof a.closed==='boolean' && typeof a.cleared==='boolean' && count(a.first)) ||
      !data.events.every(e=>str(e.station) && str(e.actor) && str(e.action) && str(e.detail) && count(e.at))) {
    throw Error('NET_UNAVAILABLE')
  }
  return data
}
