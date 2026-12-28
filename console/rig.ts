import type { Site } from './session'
import type { Actor } from './shift'

export const groups = { io: '扫码与称重', video: '多路试录' }
export const actions = {
  ARM: '启动联调并停单', CHECK_BEGIN: '开始校验', CHECK: '完成校验',
  REQUEST: '提交复核', APPROVE: '批准模拟批次', STOP: '停用批次',
}
export const modes = {
  IDLE: '未启用', CHECKING: '等待校验', PENDING: '待另一位主管复核',
  APPROVED: '模拟批准', STOPPED: '已停用', EXPIRED: '校验已过期', CHANGED: '设备状态已变化',
}
export const errors: Record<string, string> = {
  SHIFT_BUSY: '请先在「首班值守」处理告警或完成交接。',
  WAIT_SEAL: '本工位正在作业，请先完成当前包裹的封存。',
  GATE_CLOSED: '店铺已暂停新增，请前往「值班台」查看原因。',
  STALE_REVISION: '其他窗口已更新这台工位。请核对最新批次后再操作。',
  STOP_FIRST: '请先停用当前批次，再更换路数或重新联调。',
  MODE: '当前批次状态已改变，请核对校验进度。',
  NOT_READY: '请核对两项结果，使用正常场景重新校验未通过的项目。',
  INDEPENDENT_APPROVAL: '不能复核自己提交的批次，请切换另一位主管。',
  RECHECK_REQUIRED: '校验意外中断，原结果不能继续使用，请重新校验。',
  RIG_CHANGED: '设备配置或记录已变化，请核对后重新联调。',
  RIG_CHAIN: '设备操作记录失去连续性。请停止接单并核查原始记录。',
  RIG_PROOF: '设备校验结果与记录不符，请停止接单并核对文件。',
  RIG_BUSY: '当前设备忙，请等候本次校验结束。',
}

export type Group = keyof typeof groups
export type Mode = keyof typeof modes
export type Operation = Exclude<keyof typeof actions, 'CHECK_BEGIN'>
export type Channels = 2 | 3 | 4
type Device = { serial: string, port: string }
type Reference = {
  reference_g: number
  position: string
  locked_g?: number | null
  error_g?: number | null
  lock_ms?: number | null
  zero_before?: boolean
  zero_after?: boolean
  passed: boolean
  issues?: string[]
}
type Stream = {
  channel: number
  role: string
  frames?: number
  first_ms?: number | null
  actual_fps_x100?: number | null
  max_offset_ms?: number | null
  gaps?: [number, number][]
  foreign_frames?: number
  passed: boolean
  issues?: string[]
}
type Metrics = {
  binding_ok?: boolean
  scanner_ok?: boolean
  scale_ok?: boolean
  devices?: Partial<Record<'scanner' | 'scale', Device>>
  protocol?: string
  baud?: number
  scan_count?: number
  retries?: number
  disconnects?: number
  calibration?: Reference[]
  error_limit_g?: number
  max_error_g?: number | null
  worst_lock_ms?: number | null
  unlocked?: number
  mislocks?: number
  width?: number
  height?: number
  fps?: number
  frames_per_channel?: number
  encoder?: string
  duration_ms?: number
  worst_first_ms?: number | null
  worst_offset_ms?: number | null
  gap_count?: number
  foreign_frames?: number
  upload_verified?: boolean
  upload_bytes?: number
  upload_kbps?: number
  upload_target_mbps?: number
  streams?: Stream[]
}
export type Trial = {
  station: Site
  scenario: string
  simulated: true
  passed: boolean
  summary: string
  issues: string[]
  metrics: Metrics
}
export type Rig = {
  station: Site
  revision: number
  batch: string | null
  channels: Channels
  mode: Mode
  blocked: boolean
  requester: Actor | null
  approver: Actor | null
  remaining_s: number
  active: boolean
  shift_blocked: boolean
  shop_paused: boolean
  eligible: boolean
  simulated: boolean
  field_signed: boolean
  production_open: boolean
  io: Trial | null
  video: Trial | null
  scenarios: Record<Group, Record<string, string>>
  recent: {
    revision: number
    at: string
    actor: Actor
    action: keyof typeof actions
    info?: { reason?: string, group?: Group, scenario?: string, passed?: boolean } | null
  }[]
}

export function outcome(v?: boolean) {
  return v == null ? '未完成' : v ? '通过' : '未通过'
}

export function number(value?: number | null, unit = '') {
  return value == null ? '—' : value.toLocaleString('zh-CN') + unit
}
