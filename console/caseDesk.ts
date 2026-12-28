import {switchNotice} from './session'
export type Line={order_id:string,package_id:string,package_line_id:string,sku_id:string,unit:string,qty:number,reserved:number,consumed:number,available:number}
export type Summary={return_id:string,order_id:string,status:string,version:number,round_no:number,deadline_at:string|null,kind:string,reason_code:string,next_action:string,score:number|null,decision:string|null,pending:number}
export type Index={lines:Line[],rows:Summary[],as_of:string}
export type Asset={asset_id:string,asset_version:string,role:string,available:boolean}
export type Material={evidence_id:string,purpose:string,assets:Asset[],gross_g:number|null,net_g:number|null,packaging_g:number|null,ice_g:number|null,other_tare_g:number|null,missing:string[]}
export type Task={task_id:string,local_ticket_id:string|null,reason:string,version:number,due_at:string,owner_id:string}
export type Fact={fact_id:string,valid:boolean,code:string,actor_id:string,confirmed_by:string|null,source_ref:string,reason:string,evidence_ids:string[],lines:{package_line_id:string,quantity:number}[]}
type Evaluation={eval_id:string,cutoff_at:string,policy_version:string,final_risk_score:number,reason_codes:string[],decision:string,is_shadow_mode:false,checks:{code:string,outcome:string,reason:string}[],rule_hits:{rule_code:string,reason:string,score_delta:number}[]}
export type Detail=Pick<Summary,'return_id'|'order_id'|'status'|'version'|'round_no'|'deadline_at'|'kind'|'reason_code'>&{
  pending_outcomes:{reference:string,occurred_at:string,outcome_code:'FULFILLED'|'REFUNDED'|'PARTIAL'}[],
  latest_eval:Evaluation|null,lines:{package_id:string,package_line_id:string,qty:number,reserved:number,consumed:number,released:number}[],
  active_receipts:string[],inspection_ids:string[],facts:Fact[],missing_items:string[],
  actions:{actor_id:string,action:string,case_version:number,created_at:string,reason:string|null}[],
  materials:{expected_tracking_masked:string[],items:Material[],pending:Task[]}
}
export const text:Record<string,string>={
  OPEN:'待处理',IN_REVIEW:'复核中',NEED_INFO:'待补证',WAIT_RETURN:'待收货',CLOSED:'已办结',DECIDED:'等结果',CANCELLED:'已撤销',
  RETURN_REFUND:'退货退款',REFUND_ONLY:'仅退款',QUANTITY:'数量差异',WEIGHT:'称量争议',QUALITY:'商品品质',DAMAGE:'包装破损',OTHER:'其他',
  REQUEST_INFO:'请求补证',INSPECT_FIRST:'先验货',APPROVE:'主管核准',ESCALATE:'升级复核',CANCEL:'撤销申请',REPLACE_TRACKING:'更新运单',ADD_EVIDENCE:'补充证据',REOPEN:'重开案件',OUTCOME:'登记结果',
  FACT_RECORD:'记录待核事实',FACT_CONFIRM:'复核事实',FACT_VOID:'作废事实',MANUAL_REVIEW:'需人工复核',AUTO_APPROVE:'具备核准条件',
  W01:'净重差异',T01:'退件号不符',S01:'封签矛盾',C01:'缺少整组包裹',G01:'关系线索',ALLOCATION:'逐行核对履约量',
  CHECKED:'已检查',MISSING:'缺资料',NOT_APPLICABLE:'不适用',UNAPPROVED:'配置未批准',
  SHIPMENT:'发货凭证缺失',MULTIPLE_SOURCES:'多份发货凭证',MULTIPLE_PARCELS:'多件退货',INTAKE:'待核收件',INSPECTION:'待核验货记录',UNVERIFIED:'待核验',IDENTITY:'归属未核',MAPPING_PENDING:'改绑待审批',FROZEN:'争议冻结',
  POLICY_UNAPPROVED:'规则尚未批准',DEADLINE:'截止时间缺失',OVERDUE:'已超期',WEIGHT_UNAVAILABLE:'净重不可比',SCOPE:'退货范围待核',MISSING_MEDIA:'影像缺件',GAPS:'录像缺口',RETURN_OPEN:'缺开箱画面',WEIGHT_REVIEW:'称量待核',
  IDENTITY_CONFLICT:'运单冲突',MAPPING:'归属待核',MULTIPLE:'多箱待逐件核对',CLOCK:'时钟待核',DEMO_NO_MEDIA:'样例缺影像',
  SEAL:'封签',TRACE:'称量轨迹',VIDEO:'录像',PHOTO:'照片',LABEL:'面单',
  QUEUED:'排队中',READY:'可下载',BUILDING:'生成中',PREVIEW_ONLY:'限内部预览',BLOCKED:'已阻止',REVOKED:'已撤回',FAILED:'生成失败',EXPIRED:'已过期',
  reviewer:'审核员',inspector:'复核员',lead:'主管',both:'值班主管',receiver:'收件员'
}
export const name=(id:string)=>text[id]||id
const clock=new Intl.DateTimeFormat('zh-CN',{timeZone:'Asia/Shanghai',hour12:false,year:'numeric',month:'numeric',day:'numeric',hour:'numeric',minute:'2-digit',second:'2-digit'})
export const local=(date:string|null)=>date&&Number.isFinite(Date.parse(date))?clock.format(Date.parse(date)):'截止时间待核'
export function trackingIssue(codes:string[]){
 if(!codes.length)return '请填写退件号。'
 if(new Set(codes).size!==codes.length)return '退件号重复，请核对后保留一份。'
 return codes.some(c=>c.length>256||c.includes('\0'))?'退件号不得超过 256 个字符或含空字符。':''
}
// Work assignments and incoming platform receipts can change without incrementing the case version.
export function reviewState(item:Detail){
 return JSON.stringify([item.version,item.status,item.latest_eval?.eval_id,item.pending_outcomes,item.materials,
   item.active_receipts,item.inspection_ids,item.facts,item.lines,item.missing_items,item.deadline_at])
}
export const gram=(v:number|null)=>v===null?'待补称':v.toLocaleString()+' g'
export const closed=(s:string)=>['CANCELLED','CLOSED'].includes(s)
export const path=(rid:string)=>'/v1/returns/'+encodeURIComponent(rid)
export function explain(error:unknown){
 if(error instanceof TypeError&&/fetch|network|load failed/i.test(error.message))return '连接中断，请检查网络并核对最新记录。'
 const message=(error as Error).message
 const description:Record<string,string>={
  INSUFFICIENT_QUANTITY:'剩余可退数量已变化，请刷新订单。',WORK_CHANGED:'待办已变化，请核对新记录。',UNRELATED_EVIDENCE:'证据归属已变化，请核对最新材料。',NO_CONFIRMED_MISMATCH:'验货记录未确认退件号不符。',SEAL_MISSING:'需同时核实发货与退货的封签原件。',COUNT_NOT_SHORT:'应收件数未超过实收件数。',NEED_RECEIPT:'请先核实退回包裹的收件凭证。',GATE_CLOSED:'店铺已暂停此项操作，请联系值班主管。',STALE_VERSION:'案件版本已变化。',EVALUATION_CHANGED:'评估已变化。',SECOND_PERSON:'请由另一名人员复核。',APPROVAL_BLOCKED:'尚未满足核准条件。',ALLOCATION_PENDING:'平台已返回结果，请先逐行核实履约数量，按原回执办结。',DUE_TIME:'转交时间已过，请刷新后重新核对。'
 }
 return (switchNotice(message.split(' ')[0])||description[message.split(' ')[0]]||'操作未确认，请核查记录后再继续。')+' '+message
}
