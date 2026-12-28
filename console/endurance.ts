import type { Site } from './session'
import type { Actor, Kind } from './shift'

export const groups = { model: '负载模拟', samples: '采样核查', ledger: '本机对账' }
export const actions = { MODEL: groups.model, SAMPLES: groups.samples, LEDGER: groups.ledger, ALERT: '登记值守告警' }
export const causes: Record<string, string> = {
  INSUFFICIENT_RESERVE: '可用空间不足以满足预留要求', WRONG_RECEIPT: '回执不符',
  UNVERIFIED: '仍有记录未核验', RECOVERY_TIMEOUT: '复网后未按时清空', NO_RECOVERY_LOAD: '复网后没有新增负载',
  RESUME_INCOMPLETE: '断点续传未完成',
  NO_TICKET: '班次许可缺失', STATION_BUSY: '工位忙', WINDOW_TOO_SHORT: '剩余时间不足', NO_SPACE: '磁盘不足',
}
export const statuses = { VERIFIED: '已核验', PENDING: '待核验', DIFFERENCE: '有差异' }
export const errors: Record<string, string> = {
  STALE_REVISION: '其他窗口已更新本工位记录，请核对最新结果再操作。',
  SHIFT_CHANGED: '值守状态已变化，请重新核对当前工位的告警和交接情况。',
  GATE_CLOSED: '店铺已暂停新增，请前往「值班台」查看原因。',
  NO_ALERT: '没有可登记的异常，或工位已有告警。请核对最新结果。',
  RECHECK_REQUIRED: '上次核查结果已失效，请重新对账。',
}

export type Group = keyof typeof groups
export type Action = keyof typeof actions
export type Plan = { orders_per_hour: number, uplink_mbps: number, free_gb: number }
export type DrainWindow = {
  end_s?: number
  elapsed_s?: number
  link_down_s?: number
  oldest_s?: number | null
  added_bytes: number
  verified_bytes: number
  net_bytes: number
  pending_bytes: number
}
type Result<T> = {
  station: Site
  scenario: string
  passed: boolean
  simulated: true
  issues: string[]
  summary: string
  metrics: T
}
type Model = {
  plan: Plan
  offline_seconds: number
  outage_count: number
  outage_bytes: number
  opened: number
  recovery_new: number
  verified: number
  rejected: number
  blocked: Record<string, number>
  quarantined: string[]
  awaiting: number
  pending_bytes: number
  min_free_bytes: number
  first_empty_s: number | null
  recovery_seconds: number
  disconnects: number
  resumes: number
  shifts: { number: number, opened: number, rejected: number, waiting: number }[]
  windows: DrainWindow[]
}
type Samples = {
  samples: number
  link_samples: number
  offline_s: number
  recovery_s: number
  max_gap_ms: number
  link_gap_ms: number | null
  continuous_24h: boolean
  link_covered: boolean
  counters_reset: boolean
  conserved: boolean
  clock_jumps: number
  min_free_bytes: number
  peak_backlog: number
  offline_pending_bytes: number
  recovery_added_bytes: number
  recovery_verified_bytes: number
  net_drain_bytes: number
  first_empty_s: number | null
  final_pending_bytes: number
  final_backlog: number
  positive_windows: number
  window_count: number
  windows: DrainWindow[]
}
type Ledger = {
  checked: number
  verified: number
  pending: number
  differences: number
  assets: number
  bytes: number
  offline: boolean
  rows: { id: string, at: string, status: keyof typeof statuses, assets: number, bytes: number, issues: string[] }[]
}
export type Endurance = {
  station: Site
  revision: number
  simulated: true
  field_signed: false
  production_open: false
  model: Result<Model> | null
  samples: Result<Samples> | null
  ledger: Result<Ledger> | null
  scenarios: Record<'model' | 'samples', Record<string, string>>
  recent: {
    revision: number
    action: Action
    at: string
    actor: Actor
    info: { scenario?: string, passed?: boolean, summary?: string } | null
  }[]
  snapshot: {
    active: number
    waiting: number
    sealed: number
    verified: number
    pending: number
    oldest_s: number | null
    free_mb: number
    problems: string[]
    shop_paused: boolean
  }
  shift_revision: number
  incident: { id: string, kind: Kind, at: string, times: number } | null
  handover: boolean
  can_alert: boolean
  ledger_stale: boolean
}

export function bytes(value?: number | null) {
  if (value == null || !Number.isFinite(value)) return '—'
  const units = ['B', 'kB', 'MB', 'GB', 'TB']
  let index = 0
  while (Math.abs(value) >= 1000 && index < units.length - 1) {
    value /= 1000
    index++
  }
  return value.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) + ' ' + units[index]
}

export function inScope(value: Endurance | undefined, site: Site) {
  return value?.station === site && value.simulated === true &&
    value.field_signed === false && value.production_open === false &&
    [value.model, value.samples, value.ledger].every(row =>
      row == null || (row.station === site && row.simulated === true))
}
