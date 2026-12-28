import { request } from './session'

export const scenarios = {
  NORMAL: '恢复模拟信号', OFFLINE: '中断心跳', CAMERA: '摄像头故障', SCANNER: '扫码枪故障',
  SCALE: '电子秤故障', LOW_DISK: '磁盘空间不足', BACKLOG: '待核验积压',
}
export const stages = { ASSIGNED: '待开录', CAPTURING: '模拟录制中', HOLD: '中断待核对', DONE: '已完成演练' }
export const actions = {
  scenario: '变更模拟信号', assign: '派单', start: '模拟开录', finish: '完成演练',
  transfer: '转派', review: '核对中断', claim: '认领告警', close: '复核关闭',
}
export const kinds = { SHIP: '发货', RETURN: '退货' }
export const devices = { top: '俯拍', side: '侧拍', scanner: '扫码枪', scale: '电子秤' }
export const serviceStates = {
  READY:'就绪', STARTING:'启动中', OFFLINE:'离线', PAUSED:'采集暂停探测',
  STOPPED:'已停止', STALE:'报告已过期', UNAVAILABLE:'状态不可用', VERIFYING:'正在核对设备',
}
export type Scenario = keyof typeof scenarios
export type Action = keyof typeof actions
export type Station = {
  station: string, kind: keyof typeof kinds, primary: boolean, owner: string,
  heartbeat: string, online: boolean, scenario: Scenario, issues: string[],
  ready: boolean, busy: boolean, pending: number, standby: string, job: string,
  devices: Record<keyof typeof devices, boolean>, free_mb: number,
}
export type Job = {
  id: string, parcel: string, kind: keyof typeof kinds, station: string,
  stage: keyof typeof stages, at: string, actor: string,
}
export type Issue = {
  id: string, station: string, code: string, level: 'STOP'|'WARN',
  first: string, last: string, count: number, owner: string, claimed: string,
  cleared: boolean, closed: boolean,
}
export type Fleet = {
  replayed: boolean,
  feed?: {
    at:string, state:keyof typeof serviceStates, boot:number, epoch:number, busy:boolean, hold:boolean,
    serial_simulated:boolean, camera_simulated:boolean, free_mb:number, seq:number,
  } | null,
  revision: number, at: string, simulated: true, production_open: false, field_signed: false,
  version: 'fleet/1', warehouse: 'WH1', writable: boolean, stations: Station[], jobs: Job[], alerts: Issue[],
  events: { at: string, actor: string, action: string, station: string, detail: string }[],
}
export type Command = { id: string, revision: number, action: Action } & Record<string, unknown>

const reasons: Record<string, [string, string]> = {
  OFFLINE: ['心跳超时', '检查供电、进程和连接，恢复心跳后再复核。'],
  CAMERA: ['摄像头故障', '检查俯拍和侧拍画面，核对两路是否持续写入。'],
  SCANNER: ['扫码枪故障', '检查扫码枪接线和设备绑定，用测试标签复测。'],
  SCALE: ['电子秤故障', '检查串口和回零，用参考件复测稳定读数。'],
  LOW_DISK: ['空间不足', '保留唯一原件，核对可用空间及待传量，联系值班人员扩容。'],
  BACKLOG: ['待核验积压', '核对待传清单和签收。已开录的演练可收尾，请先暂停新单。'],
  PROTECTED: ['入口受保护', '联系管理员检查恢复和版本操作。'],
  BUSY: ['原工位在途', '先在工作台完成在途处理，再核对排班与设备。'],
  DEVICE: ['设备自检异常', '在下方工位详情复核自检结果并处理异常。'],
  UNAVAILABLE: ['状态不可用', '请检查工位服务与本机数据库，恢复后重新核对。'],
  PAUSED: ['工位已暂停', '请到停复工与交接核对工位和店铺状态。'],
}
export function explain(code: string) {
  return reasons[code] || [code, '请核对该工位的设备、在途单据和停复工记录。']
}
export function status(s: Station) {
  if (!s.online) return '离线'
  if (s.issues.length) return explain(s.issues[0])[0]
  if (s.scenario === 'OFFLINE') return '等待心跳'
  if (s.busy && !s.job) return '原工位在途'
  if (!s.ready) return '暂停接单'
  return s.busy ? '作业中' : '可派单'
}
const labels: Record<string,string> = {
  ...actions, detect: '发现异常', recheck: '信号中断，需重新核对', clear: '信号恢复', recur: '故障再次出现', hold: '中断待核对',
}
export const eventLabel = (code: string) => labels[code] || code
export function eventText(item: Fleet['events'][number]) {
  const parts = item.detail.split(' · ')
  if (item.action === 'scenario') return scenarios[item.detail as Scenario] || item.detail
  if (['detect','clear','recheck','recur','claim','close','hold'].includes(item.action)) {
    const pos = item.action === 'hold' ? 1 : 0
    if (parts[pos]) parts[pos] = explain(parts[pos])[0]
  }
  return parts.join(' · ')
}
const errors: Record<string,string> = {
  FLEET_STALE: '其他窗口或设备已更新状态，请刷新后重新核对。',
  FLEET_CONFLICT: '请求或包裹已有记录，请刷新查看当班任务。',
  FLEET_BLOCKED: '该工位暂不可接单，请检查故障和未关闭的告警。',
  FLEET_STAGE: '作业进度已变更，请核对包裹和工位后再操作。',
  FLEET_ALERT: '告警状态已变化，请刷新并确认故障已排除。',
  FLEET_OWNER: '请先由当前账号认领告警，再复核关闭。',
  FLEET_BUSY: '目标工位已占用，请核对在途任务或选择同类空闲工位。',
  FLEET_PARCEL: '请核对模拟包裹编号，已派单的包裹不可重复办理。',
  FLEET_LIMIT: '已达到演练上限，请核对待办并联系管理员。',
  FLEET_PROTECTED: '当前处于保护状态，请联系管理员核对恢复和版本操作。',
  FLEET_UNAVAILABLE: '监测服务暂不可用，请保留本次操作记录并联系值班人员。',
  FIELDS: '请核对指令内容、编号和操作依据。', REASON: '请填写 4 至 120 字的操作依据。',
  ACCESS_DENIED: '当前账号的主管权限已失效，请重新登录。',
}
export function describe(error: unknown) {
  const message = error instanceof Error ? error.message : ''
  const code = message.split(' ')[0]
  return {
    denied: code !== 'FLEET_OWNER' && /HTTP (401|403)/.test(message),
    uncertain: !/HTTP 4\d\d/.test(message) || code === 'FLEET_UNAVAILABLE',
    text: errors[code] || '无法确认最新状态，请检查本机服务并刷新。',
  }
}
export async function readFleet(cmd?: Command): Promise<Fleet> {
  const board: Fleet = cmd ? await request('/fleet/actions', {}, cmd, cmd.id) : await request('/fleet/state')
  if (board?.version !== 'fleet/1' || board.warehouse !== 'WH1' || board.simulated !== true ||
      board.production_open !== false || board.field_signed !== false || !Number.isSafeInteger(board.revision) ||
      !Array.isArray(board.jobs) || !Array.isArray(board.alerts) || !Array.isArray(board.events) ||
      !Array.isArray(board.stations) || board.stations.length !== 4 ||
      !['ST-03','ST-04','RC-02','RC-03'].every(name => board.stations.some(s => s.station === name))) {
    throw Error('FLEET_UNAVAILABLE')
  }
  return board
}
