import type {Site} from './session'

export type Plan={
 station:Site,orders:string[],limit:number,start:string,end:string,
 primary:string,backup:string,reviewers:string[],minutes:number,reserve:number
}
export type Lane={controlled:boolean,allowed:boolean,code:string,remaining:number}
export type Person={username:string,display:string,permissions:string[]}
export type TrialState={
 simulated:true,production_open:false,field_signed:false,revision:number,now:string,fingerprint:string,
 orders:string[],people:Person[],controlled:Site[],lanes:Record<Site,Lane>,batches:Batch[],
 events:{action:string,at:string,id:string,actor:string,reason:string}[]
}
export const stages={
 PENDING:'待复核',APPROVED:'待签到',ACTIVE:'当班中',HANDOVER:'待接班',PAUSED:'已暂停',
 REJECTED:'未批准',CANCELLED:'已撤销',CLOSED:'已结束'
}
export const actions={
 create:'申请放行',approve:'批准试点',reject:'驳回申请',cancel:'撤销申请',
 checkin:'当班签到',handover:'发起交班',takeover:'确认接班',withdraw:'撤回交班',
 pause:'暂停接单',resume:'复核并恢复',close:'结束批次',report:'下载签名报告'
}
export type Action=keyof typeof actions
export type Batch=Plan & {
 id:string,status:keyof typeof stages,actor:string,reviewer:string,reason:string,approval:string,
 operator:string,paused_by:string,unavailable?:boolean,used:number,remaining:number,expired:boolean,early:boolean,busy:boolean,
 blockers:string[],capacity:number,required:number,actions:Action[],
 metrics:{arrived:number,completed:number,pending:number,oldest_minutes:number|null,due_soon:number,overdue:number}
}
export const sites:Record<Site,string>={'ST-03':'发货台 ST-03','RC-02':'退货台 RC-02'}
export const closed=(batch:Batch)=>['CLOSED','REJECTED','CANCELLED'].includes(batch.status)
export const stage=(batch:Batch)=>!closed(batch)&&batch.expired?'已到期 · 待处理':stages[batch.status]
export const words:Record<Exclude<Action,'report'>,string>={
 create:'提交后由另一位有审批权限的主管复核。请确认时段、订单和人工安排。',
 approve:'批准后该工位将持续受试点管控。以后即使本批已结束，也须有有效排班并签到才能接新单。',
 reject:'本次申请将不再生效。如需调整，请由主管重新申请。',
 cancel:'撤销本次申请后需重新填写并提交。',
 checkin:'请确认本人已到岗。签到后还需领取本班工位许可，方可扫码。',
 handover:'交班期间暂停新单，指定的备用人员须用本人账号接班。已使用名额不重置。',
 takeover:'请核实工位、实物和剩余名额。接班后由你领取工位许可，原当班人停止接单。',
 withdraw:'交班请求将撤回，仍由原当班人员负责。',
 pause:'立即暂停新单，已经开录的包裹仍可继续封存。恢复接单需经独立复核。',
 resume:'核实暂停原因已消除。恢复后沿用原排班和剩余名额，未完成的签到或接班仍需办理。',
 close:'批次结束后不可重开。请确认在途作业已收尾，未结事项已交接。工位继续受试点管控。'
}
const errors:Record<string,string>={
 FIELD:'请核对时间、限额及人员格式。',ORDER:'请先导入本店有效订单，再选择白名单。',ORDERS:'请核对订单归属及数量，刷新后重选白名单。',
 PEOPLE:'请核对人员是否在岗、已改密并具有对应权限。各职责须由不同人员承担。',
 STALE:'班次已变更，请刷新核实后再操作。',CAPACITY:'人工处理能力不足。请减少批量、补充人手或另行排班。',
 CONFLICT:'工位或人员的班次有冲突，请调整安排。',WINDOW:'当前不在有效时段，请核对北京时间或重新排班。',
 BUSY:'还有录像或候单待处理，请先核对实物并完成收尾。',SHIFT:'当前没有可用的当班许可，请先核对排班并签到。',
 LIMIT:'本批开录名额已用完。',PAUSED:'本批已暂停接单。请联系主管核实。',
 ACTOR:'请由指定的当班人、接班人或另一位复核人使用本人账号办理。',
 PROTECTED:'当前受恢复或版本限制，请先联系管理员核查。',STATE:'当前状态不允许此操作，请刷新核对。',
 CHANGED:'订单、人员或工位信息已变化，请刷新后核对。',WAITING:'请先核对候单的交接号、运单和剩余额度。已有候单请确认接单，异常时请主管在「停复工与交接」中处理。',
 TICKET:'原许可于签到前签发，请重新领取本班许可后再扫码。',
 AMBIGUOUS:'运单匹配多笔记录，请核实归属后再扫。',UNAVAILABLE:'试点核查暂不可用，请保留实物并联系主管。',
 SCOPE:'运单不在本批白名单或无法辨认，请保留实物并联系主管。',REPORT:'报告与所选批次或公钥指纹不一致，请勿分发。'
}
export function trialNotice(code:string){
 return errors[code?.replace(/^TRIAL_/,'')]||'暂不能接新单，请刷新班次并联系主管。'
}
export function explain(error:unknown){
 const code=error instanceof Error?error.message.split(' ')[0]:''
 if(code.startsWith('TRIAL_'))return trialNotice(code)+'（'+code+'）'
 if(code==='SAME_OPERATOR')return '需要另一位主管独立复核。'
 if(code==='ACCESS_DENIED'||code==='ACCOUNT_DENIED')return '当前账号无权办理该操作。'
 if(code==='FIELDS'||code==='REASON')return '请核对表单和操作原因。'
 return '操作结果尚未确认，请刷新并核对批次与记录。'+(/^[A-Z0-9_]+$/.test(code)?'（'+code+'）':'')
}
