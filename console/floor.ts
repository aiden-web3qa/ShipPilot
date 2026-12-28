import {request, switchNotice, type Lab} from './session'

export type ReturnRow={return_id:string,order_id:string,version:number,status:string,tails:string[]}
export type Lot={
 id:string,ticket:string,custody:{slot:string,hand_off_id:string}|null,
 mapping:number,intake:string|null,gross:number|null,net:number|null,weight:number,
 assets:string[],integrity:string,bound:boolean,missing:string[],
 history:{revision:number,at:string,notes:string[],scope:string}[]
}
export type ReturnDesk=ReturnRow & {lots:Lot[]}

export async function receiveRequest(path:string,body?:object,key?:string){
 const current:Lab=await request('/lab/state')
 return request(path,current.auth['RC-02'],body,key)
}
export const floorCase=(rid:string):Promise<ReturnDesk>=>receiveRequest('/floor/returns?'+new URLSearchParams({rid}))
export const grams=(n:number|null|undefined)=>n==null?'待确认':n.toLocaleString('zh-CN',{maximumFractionDigits:3})+' g'
export const localTime=(iso:string)=>new Date(iso).toLocaleString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'})
const words:Record<string,string>={
 NO_RESPONSIBLE_STAFF:'本仓缺少可接收异常的主管。请保留本机原件，联系管理员分配主管并完成首次改密，再重新上传',
 CAMERA_ID:'机位身份不明',MISSING_MAIN:'主机位未连接',MISSING_SIDE:'侧机位未连接',SCANNER:'扫码回环失败',
 DISK_OR_CAMERA:'写盘或试录失败',SCALE_CALIBRATION:'参考件试称失败',RECOVERY_REQUIRED:'上次任务待恢复',
 SIDE_LOST:'侧路缺失',FIRST_FRAME_TIMEOUT:'主路首帧超时',DISK_LOW:'磁盘空间不足',STALE_VERSION:'状态已变化，请重新核实',
 STATION_OFFLINE:'收货台已离线，联网复查后再继续',MEDIA_INCOMPLETE:'录制不完整，请保留实物',SHIFT_REQUIRED:'需要有效的班次许可',
 SIM_SCALE_RANGE:'请检查模拟分项克数',TICKET_USED:'此交接号已用，请核对实物，避免重复交接',
 NOT_VISIBLE:'未找到本店可见的退件',INTAKE_CONFLICT:'已有交接记录，请刷新后核对',CUSTODY_MISMATCH:'库位或交接批次与保管记录不符',
 INVALID_BARCODE:'条码格式有误，请重扫',PILOT_CLOSED:'工位已暂停接单',TRACKING_CHANGED:'退件号已变化，请核对归属',
 RETURN_OPEN:'缺少开箱影像',GAPS:'录制有缺口',VIDEO_TOP:'主路原片',VIDEO_SIDE:'侧路原片',SEAL:'封签记录',FRAME:'关键帧',TRACE:'称量轨迹',
 WEIGHT_REVIEW:'重量待复核',NO_LOCK:'示值未稳定，请重新称量',RETRY_TRANSFER:'传输暂不可用，请保留原件稍后重试',
 NEED_CUSTODY:'请先登记保管',NEGATIVE_NET:'分项合计大于毛重，请核对后重称',MEASUREMENT_REQUIRED:'分项与锁定读数不符，请重新称量'
}
export const meaning=(code:string)=>words[code]||code
export function floorError(err:unknown){
 const msg=err instanceof Error?err.message:''
 return switchNotice(msg.split(' ')[0])||(words[msg.split(' ')[0]]||'操作未完成，请检查连接或输入并刷新状态')+(msg?'。'+msg:'')
}
