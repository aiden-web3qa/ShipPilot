import type { Site } from './session'

export const supervisors = { lead: '主管甲', both: '主管乙' }
export const incidentLabels = {
  CAMERA: '主路停写',
  BINDING: '包裹错绑',
  BACKLOG: '待传持续增长',
}
export const actions = {
  ALERT: '登记告警并暂停新单',
  CLAIM: '认领处置',
  CHECK_BEGIN: '开始复测',
  CHECK: '记录复测结果',
  RESUME: '确认复工',
  HANDOVER: '发起交班',
  ACCEPT: '签收接班',
  CANCEL: '撤回交班',
}
export const pilotModes: Record<string, string> = {
  TRAINING: '普通联调', CHECKING: '等待核验', PENDING: '等待复核', LIMITED: '限量开录',
  STOPPED: '已暂停', EXHAUSTED: '名额用完', EXPIRED: '时限已到',
}
export const alerts: Record<string, string> = {
  CHECK_RECEIPTS: '封存记录与回执不符，请到「封存与签收」核查', OFFLINE: '工位离线',
  CAMERA_ID: '机位身份不明', MISSING_MAIN: '主相机未连接', MISSING_SIDE: '侧相机未连接',
  SCANNER: '扫码回环失败', DISK_OR_CAMERA: '写盘或试录失败', SCALE_CALIBRATION: '参考件试称失败',
  RECOVERY_REQUIRED: '上次任务待恢复', SIDE_LOST: '侧路缺失', FIRST_FRAME_TIMEOUT: '主路首帧超时',
  DISK_LOW: '存储余量不足',
}
export const errors: Record<string, string> = {
  STALE_REVISION: '其他窗口已更新值守记录，请核对最新状态再操作。',
  SHIFT_OWNER: '请切换到当前负责的主管。',
  INDEPENDENT_APPROVAL: '复工须由另一位主管复核。',
  SHIFT_BUSY: '本工位仍在执行上一项操作，请稍后刷新。',
  WAIT_SEAL: '请先在「工位作业」完成在途包裹的封存。',
  RECHECK_REQUIRED: '需要当班主管重新复测，当前告警仍未解除。',
  RECHECK_EXPIRED: '复测结果已过期，请重新复测。',
  GATE_CLOSED: '店铺新增已暂停，请先在「值班台」核实原因。',
  SHIFT_PENDING: '交接尚未完成，请先确认接班或撤回交班。',
  SHIFT_CLAIM: '请当班主管先认领这条告警。',
  ANOTHER_INCIDENT: '已有其他类型的告警未处理，请先核实当前事件。',
  SHIFT_CHANGED: '值守状态已变化，请刷新核对后再试。',
  LEDGER_REQUIRED: '请先回到「连续运行」，在本工位重新对账，确认所有封存件一致。',
  RECONCILE_FIRST: '请先核对待传、回执和本地封存记录，再执行复测。',
}

export type Actor = keyof typeof supervisors
export type Kind = keyof typeof incidentLabels
export type Action = Exclude<keyof typeof actions, 'CHECK_BEGIN'>
type Stream = { frames: number, sha256: string, bytes: number }
type Order = {
  label: string
  passed: boolean
  first_ms?: number | null
  locked_g?: number | null
  binding_version?: number | null
  manifest_sha256?: string | null
  streams?: { top?: Stream, side?: Stream }
  issues?: string[]
}
type Measurement = number | null
export type Result = {
  passed: boolean
  summary: string
  issues: string[]
  metrics: {
    orders?: Order[]
    quarantined?: string[]
    boundary_ok?: boolean
    binding_ok?: boolean
    files_ok?: boolean
    worst_first_ms?: Measurement
    verified_files?: Measurement
    expected_files?: Measurement
    verified?: Measurement
    first_empty_s?: Measurement
    outage_count?: Measurement
    pending_bytes?: Measurement
  }
}
export type ShiftState = {
  station: Site
  owner: Actor
  revision: number
  fallback: string
  blocked: boolean
  handover: { from: Actor, to: Actor, at: string } | null
  incident: {
    id: string
    at: string
    kind: Kind
    by: Actor
    claimed: Actor | null
    action: string
    times: number
    affected: string[]
    scenario: string | null
    check: Result | null
    remaining_s: number
  } | null
  snapshot: {
    active: number
    waiting: number
    pending: number
    verified: number
    sealed: number
    free_mb: number
    oldest_s: number | null
    problems: string[]
    discrepancies: string[]
    pilot_mode: string
    shop_paused: boolean
  }
  recent: {
    revision: number
    action: keyof typeof actions
    actor: Actor
    at: string
    info: { result?: Result, kind?: Kind } | null
  }[]
  scenarios: Record<string, string>
}
export type Archive = {
  version: string
  run_id: string
  at: string
  passed: boolean
  summary: string
  steps: {
    id: string
    role: string
    title: string
    passed: boolean
    summary: string
    metrics: Record<string, unknown>
  }[]
  limitations: string[]
  trace: Record<string, unknown>
  sha256: string
}

export function moment(iso?: string) {
  return iso ? new Date(iso).toLocaleString('zh-CN', { hour12: false }) : '—'
}

export function duration(seconds?: number | null) {
  if (seconds == null) return '—'
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.floor(seconds % 3600 / 60)
  return [hours && hours + ' 小时', minutes && minutes + ' 分', seconds % 60 + ' 秒'].filter(Boolean).join(' ')
}
