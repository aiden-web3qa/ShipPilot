import { request, switchNotice, type Lab } from './session'
import type { Actor } from './shift'

export const stage = {
  DRAFT: '待生成', PREVIEW: '已生成预览', PENDING: '待另一人复核', APPROVED: '已批准',
  REVOKED: '已撤销', SUBMITTED: '模拟已签收', CORRECTION: '待通知补正', UNCERTAIN: '回执待核对',
}
export const commands = {
  BUILD: '生成材料', REQUEST: '申请复核', APPROVE: '批准', REJECT: '退回修改',
  REVOKE: '撤销授权', SUBMIT: '模拟提交', RECONCILE: '核对回执', CORRECT: '建立补正草稿',
}
export const activities: Record<string, string> = {
  ...commands, START: '开始读图', ANSWER: '提交答卷', CANCEL: '取消读图', DOWNLOAD: '开始下载', DOWNLOAD_END: '结束传输',
  GRANT: '签发下载授权', EXPIRE: '授权到期', SOURCE_CHANGED: '材料来源变化',
}
export const scenes = { NORMAL: '正常签收', REJECTED: '平台拒收', LOST_ACK: '回执丢失' }
export const topics = { WEIGHT: '重量差异', SEAL: '封口状态', COUNT: '商品数量' }
export const marks = { NONE: '无标注', SHIP: '发货称重', SEAL: '封箱特写', RETURN: '退货拆箱' }
export const keyframes = [
  { label: marks.SHIP, clip: 'ship', file: 'ship.png', mark: 'SHIP' },
  { label: marks.SEAL, clip: 'ship', file: 'seal.png', mark: 'SEAL' },
  { label: marks.RETURN, clip: 'return', file: 'return.png', mark: 'RETURN' },
] as const
export const materialLabels: Record<string, string> = {
  'summary.png': '摘要图', 'summary.pdf': '摘要文档', 'ship.png': '发货称重',
  'seal.png': '封箱特写', 'return.png': '退货拆箱', 'ship.mp4': '发货录像',
  'return.mp4': '退货录像', 'submission.zip': '提交材料包',
}
const errors: Record<string, string> = {
  REVIEW_REQUIRED: '复核材料与当前版本不一致，请刷新后再次检查。',
  RECEIPT_INVALID: '回执校验失败。请保留已有记录，人工对账，切勿重复提交。',
  APPROVAL_EXPIRED: '批准已到期，不能再领取下载凭证。',
  FILE_CHANGED: '材料与封存摘要不同，请保留原件并重新核对。',
  STALE_REVISION: '案件版本已变化，请核对新版本后重试。',
  INDEPENDENT_APPROVAL: '请切换至另一位主管复核。',
  NOT_REQUESTER: '只有申请人可以下载或模拟提交。',
  BAD_STAGE: '当前状态不允许此操作，请核对案件进度。',
  GRANT_EXPIRED: '下载授权已过期，请重新申请。',
  GRANT_REVOKED: '原授权已撤销，不能继续下载。',
  READING_CLOSED: '本次练习已关闭，请重新开始。',
  READER_USED: '这个编号已使用或正在练习，请选择其他编号。',
  TOO_EARLY: '显示时间不足五秒，未记录答卷。',
  SOURCE_CHANGED: '案件材料已变化，请核对来源后重新生成。',
  GATE_CLOSED: '当前店铺已暂停，请到值班台核对。',
  KEY_REUSED: '上次请求内容已变，请先刷新。',
}
export type Action = keyof typeof commands
export type Scenario = keyof typeof scenes
export type Platform = 'SIM' | 'IMAGES' | 'PDD' | 'TAOBAO' | 'DOUDIAN'
export type Profile = {
  label: string, allowed: boolean, mode: string, reason: string, version: string,
  expires_at: string | null, max_files: number | null, max_bytes: number | null, max_total: number | null,
}
export type CaseRow = { id: string, label: string, kind: 'RETURN_REFUND' | 'REFUND_ONLY', demo: boolean }
export type Index = { cases: CaseRow[], profiles: Record<Platform, Profile> }
export type Draft = {
  platform: Platform, positions: number[], mask: 'STANDARD' | 'STRICT', mark: keyof typeof marks,
  x: number, y: number, note: keyof typeof topics, compact: boolean,
}
export type Spec = Omit<Draft, 'platform'> & {
  ship_g: number | null, return_g: number | null, comparable: boolean, refund_only: boolean, reference: string,
}
export type Material = { name: string, sha256: string, bytes: number }
export type Reading = { answered: number, correct: number, gross: number, used: number[] }
type Clip = { duration_ms: number, frames: number }
export type Appeal = CaseRow & {
  revision: number, status: keyof typeof stage, reference: string,
  platform: Platform, spec: Spec, clips: { ship?: Clip, return?: Clip }, issues: string[],
  frames: ({ ms: number, frame: number } | null)[], receiver_fingerprint: string,
  preview: boolean, files: Material[], deliver: Material[], zip_sha256: string | null,
  requester: Actor | null, approver: Actor | null, expires_at: string | null, reading: Reading,
  receipt: { id: string, received_at: string, recipient: string, reference: string, fingerprint: string,
    signature: string, previous: string | null, items: Material[] } | null, previous: string | null, fingerprint: string, message?: string,
  simulated: true, production_open: false, field_signed: false,
  history: { at: string, action: string, actor: Actor, revision: number, info: unknown }[],
}
export function draftFor(state: Appeal): Draft {
  const { positions, mask, mark, x, y, note, compact } = state.spec
  return { platform: state.platform, positions: positions.slice(), mask, mark, x, y, note, compact }
}
export function message(e: unknown) {
  const text = (e as Error).message
  return switchNotice(text.split(' ')[0]) || errors[text.split(' ')[0]] || (e instanceof TypeError ? '连接中断，请先刷新并核对当前进度。' : text)
}
export function bytes(n: number | null) {
  if (n == null) return '未核实'
  if (n < 1024) return n + ' B'
  if (n < 1048576) return (n / 1024).toFixed(1) + ' KiB'
  return (n / 1048576).toFixed(2) + ' MiB'
}
export function sameCase(data: Appeal, id: string) {
  return data.id === id && data.simulated === true && data.production_open === false &&
    data.field_signed === false && Object.hasOwn(stage, data.status) && Number.isInteger(data.revision)
}
import {client} from './identity'
export async function identity(actor: Actor) {
  const lab: Lab = await request('/lab/state')
  if (!lab.auth[actor]) throw Error('请从本机启动窗口重新进入。')
  return lab.auth[actor]
}
export async function post(route: string, actor: Actor, body: object) {
  const key = crypto.randomUUID()
  const path = '/appeal/' + route
  const auth = await identity(actor)
  try {
    return await request(path, auth, body, key)
  } catch (e) {
    // A lost response must not cause a second submission.
    if (!(e instanceof TypeError)) throw e
    return await request(path, auth, body, key)
  }
}
export async function blob(path: string, actor: Actor, expected: string) {
  const headers = {...await identity(actor),...client()}
  const response = await fetch(path, { headers, cache: 'no-store' })
  if (!response.ok) {
    const body = await response.json().catch(() => ({}))
    throw Error(body.code || '文件读取失败，请检查授权。')
  }
  const payload = await response.blob()
  const sum = await crypto.subtle.digest('SHA-256', await payload.arrayBuffer())
  const sha = [...new Uint8Array(sum)].map(b => b.toString(16).padStart(2, '0')).join('')
  if (sha !== expected) throw Error('文件内容与材料清单不一致，已停止读取。')
  return payload
}
export async function preview(record: Appeal, actor: Actor, name: string) {
  const file = record.files.find(m => m.name === name)
  if (!record.preview || !file) throw Error('当前版本缺少这份预览，请重新核对。')
  const params = new URLSearchParams({ case_id: record.id, revision: String(record.revision), name })
  return blob('/appeal/preview?' + params, actor, file.sha256)
}
export function save(data: Blob, name: string) {
  const link = document.createElement('a')
  link.href = URL.createObjectURL(data)
  link.download = name.split('/').at(-1) || 'appeal'
  link.click()
  setTimeout(() => URL.revokeObjectURL(link.href), 1500)
}
