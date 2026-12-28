import type { Site } from './session'
import type { ShiftState } from './shift'
import { errors } from './shift'

export const sites: Record<Site, string> = { 'ST-03': '发货', 'RC-02': '退货' }
export const deviceNames = { top:'主摄像头', side:'侧摄像头', scale:'电子秤', scanner:'扫码枪' }
export const roles: Record<string, string> = {
  PACKER:'发货员', RECEIVER:'退货员', SUPERVISOR:'主管', ORDER_SOURCE:'订单接入',
  APPEAL:'申诉专员', REVIEWER:'审核员', EVALUATOR:'评估员',
}
export const duties: Record<string,string> = {
  PACKER:'发货工位采集，须核对工位凭据', RECEIVER:'退货工位收件与拆箱复核',
  REVIEWER:'查阅授权案件，提交人工复核', EVALUATOR:'评估模型与质检结果',
  SUPERVISOR:'停复工、交接和权限核查', ORDER_SOURCE:'导入订单和售后事件',
  APPEAL:'按用途和审批记录领用材料',
}
export const statuses = { LOCKED:'已锁定', PENDING:'待改密', ACTIVE:'有效', EXPIRED:'已到期', REVOKED:'已撤销' }
export const advice: Record<string,string> = {
  NORMAL:'已为在途录像预留空间', CLEAR_PREVIEW:'清理可重建的预览，保留原件',
  REQUEST_RELEASE:'切换备用工位，核对待传量并申请扩容', STOP:'停止新单，先保护在途录像并核查磁盘',
}
export const hints: Record<string,string> = {
  ...errors,
  STALE_GATE:'其他窗口已更新店铺状态。请重新核对店铺和操作依据。',
  STALE_DEVICE:'自检记录已变化，请核对最新结果。',
  STATION_BUSY:'请先结束在途录像并封存，再运行自检。',
  NO_SCOPE:'当前账号的主管权限已失效，请核对授权。',
  NOTICE_RECORDED:'更正已登记。请在审计记录里核对操作。',
  GATE_CLOSED:'店铺新增已暂停，请先核对店铺状态。',
  RECONCILE_FIRST:'请先核对工位自检、待传记录和回执。',
  LEDGER_REQUIRED:'请先在工程联调台的连续运行页面完成封存对账。',
}
const metrics = {
  orders:'订单', parcels:'有效包裹', evidence:'已关联证据', flagged:'待签或隔离证据',
  cases:'售后总数', active:'未关单', waiting:'待退回', reviewing:'复核中',
  gaps:'待补证', due:'已超期或两小时内到期', unknown:'期限未知', blocked:'受阻或失败的导出',
}
export type Check = {
  serials: Record<keyof typeof deviceNames,string>, at:string, last_good:string|null,
  firmware:string, calibration_mg:number[], issues:string[], fallback:string
}
export type Post = Omit<ShiftState,'snapshot'> & {
  device:Check, snapshot: Omit<ShiftState['snapshot'],'discrepancies'>
}
export type State = {
  shop:string, warehouse:string, at:string, counts: Record<keyof typeof metrics,number>,
  sites: Record<Site,Post>,
  notices: { delivery_id:string, return_id:string, owner_id:string, recipient_ref:string, due_at:string }[],
  staff: { actor_id:string, role_code:string, permission?:string, expires_at:string|null, status:keyof typeof statuses }[],
  gate: { revision:number,write_enabled:boolean,workers_enabled:boolean,reason:string },
  storage: { action:string, free:number,used_percent:number,seconds_left:number|null,write_bps:number }
}
export type Trail = {
  verified:boolean,
  events:{ action:string, actor:string, resource:string, detail:string, at:string, request:string }[]
}
export function localTime(iso?:string|null) {
  return iso ? new Date(iso).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}) : '暂无'
}
export function download(data:State) {
  // Only fixed labels and server-generated aggregates. Never export raw audit notes or actor input.
  const rows: (string|number)[][] = [
    ['范围','指标','数值'],[data.shop,'统计时间（北京时间）',localTime(data.at)],
    [data.shop,'环境','本次模拟会话'],[data.shop,'新增作业',data.gate.write_enabled?'模拟运行':'已暂停'],
  ]
  for (const key of Object.keys(metrics) as (keyof typeof metrics)[]) {
    rows.push([data.shop,metrics[key],data.counts[key]])
  }
  rows.push([data.shop,'更正待登记',data.notices.length])
  for (const post of Object.values(data.sites)) {
    const snap = post.snapshot
    rows.push([post.station,'在途',snap.active],[post.station,'已封存',snap.sealed],
      [post.station,'待核验',snap.pending],[post.station,'回执已核验',snap.verified],
      [post.station,'自检问题',snap.problems.length],[post.station,'未结告警',post.incident?1:0])
  }
  const body = rows.map(row => row.map(value => '"'+String(value).replaceAll('"','""')+'"').join(',')).join('\r\n')
  const link = document.createElement('a')
  link.href = URL.createObjectURL(new Blob(['\uFEFF'+body],{type:'text/csv;charset=utf-8'}))
  link.download = 'operations-'+data.shop+'-'+data.at.slice(0,19).replaceAll(':','')+'Z.csv'
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href),1000)
}
