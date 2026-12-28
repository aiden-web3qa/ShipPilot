export const stages={
 CAPTURING:'采集中', WAITING:'待确认', CAPTURED:'待验货', INSPECTING:'验货中',
 REVIEW:'待核对', PENDING:'待同步', SYNCED:'已签收', BLOCKED:'已阻断', INTERRUPTED:'已中断', ARCHIVED:'已隔离'
}
export const conditions={INTACT:'完好',DAMAGED:'破损',SHORT:'缺件',WRONG:'错件',UNCERTAIN:'待查'}
export const weighing={goods_g:'商品实称',packaging_g:'包装',ice_g:'冰袋',other_g:'其他'}
export const targets={LOCAL:'本机签收',TLS:'联网中央服务',HUB:'中央原件库'}
export type Mode='SIMULATED'|'HARDWARE'
export type RecordFile={name:string,bytes:number,sha256:string}
export type ChainRow={
 attempt:string,station:string,parcel:string,mode:Mode,state:keyof typeof stages,
 at:string,actor:string,receipt:string,net_g:number|null,issue:string,prompt:string,prompt_id:string,
 condition:keyof typeof conditions|'',note:string,weights:Record<keyof typeof weighing,number>|null,
 files:RecordFile[],digest:string,verified_at?:string,gross_g?:number,delta_g?:number,approved_by?:string,
 preliminary?:{condition:keyof typeof conditions,note:string}
}
export type Inventory={scanning?:boolean,at?:string,serial?:number|null,cameras?:number|null,matched?:boolean,issues?:string[]}
export type Snapshot={station:string,inventory?:Inventory,configured:boolean,destination:keyof typeof targets,busy:boolean,rows:ChainRow[]}
export type Action='inventory'|'capture'|'confirm'|'cancel'|'inspect'|'approve'|'retry'|'archive'|'verify'|'reject'
export type Command={station:string,action:Action,command_id:string,attempt?:string,parcel?:string,mode?:Mode,
  prompt_id?:string,condition?:ChainRow['condition'],note?:string,ice_present?:boolean,other_present?:boolean}
export const ongoing=(r:ChainRow)=>r.state==='CAPTURING'||r.state==='WAITING'||r.state==='INSPECTING'
export const attention=(r:ChainRow)=>r.state!=='SYNCED'&&r.state!=='ARCHIVED'
export function fileLabel(name:string){
 const frames:Record<string,string>={
  'evidence/outside.png':'收件外观','evidence/side.png':'收件侧面','evidence/lock.png':'锁重时刻',
  'evidence/open-reference.png':'签收参考图','evidence/terminal.png':'采集结束',
  'intake/outside.png':'拆前外观','intake/opened.png':'开箱全貌','intake/packaging.png':'包材称重',
  'intake/product.png':'商品称重','intake/ice.png':'冰袋核对','intake/other.png':'其他辅材','intake/inspection.png':'验货留证'
 }
 if(frames[name])return frames[name]
 const channel=name.includes('top.')?'俯视':name.includes('side.')?'侧视':''
 if(channel&&name.endsWith('.ts'))return (name.startsWith('intake/')?'拆包 · ':'采集 · ')+channel+'原片'
 if(name.startsWith('previews/')&&name.endsWith('.mp4'))return (name.includes('intake-')?'拆包 · ':'采集 · ')+channel+'回放'
 return name
}
export const formatTime=(at:string)=>new Date(at).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false})
export function bytes(size:number){
 if(size>=1048576)return (size/1048576).toFixed(1)+' MB'
 return size>=1024?(size/1024).toFixed(1)+' KB':size+' B'
}
export function describe(code:string){
 const issues:Record<string,string>={
  NO_ROLE_CONFIG:'工位配置缺失或无法读取，请核对串口与双路相机配置。',
  MISSING_SERIAL:'至少需要两个可区分的串口，请检查扫码枪和秤。',
  MISSING_CAMERAS:'未发现两台相机，请核对俯拍和侧拍连接。',
  INVENTORY_SERIAL:'串口清点超时或失败，请核对驱动。',
  INVENTORY_CAMERAS:'相机清点超时或失败，请核对驱动。',
  WRONG_DEVICE:'连接设备与岗位配置不符，暂停实物采集。',
  DEVICE_CONFLICT:'出现同名设备，请核对硬件标识。',
  DEVICE_IO:'设备清点未完成。请核对本机驱动和配置后重试。',
  LOGIN_REQUIRED:'登录已失效，请重新登录。',
  CHAIN_BUSY:'工位还有采集任务，请先处理当前包裹。',
  CHAIN_PARCEL:'请核对隔离编号，使用 6 至 40 位大写字母、数字或短横线。',
  CHAIN_STALE:'记录已变化，请刷新后核对当前步骤。',
  CHAIN_DENIED:'当前账号没有该工位的操作权限。',
  CHAIN_CONFIG:'请在采集机上检查摄像头、秤和工位配置。',
  CHAIN_DUPLICATE:'该编号已存在，请在记录中找到原单后继续。',
  CHAIN_INPUT:'请核对单据、验货结果和异常说明。',
  CHAIN_MEDIA:'文件不完整或暂不可读，请保留原片并联系主管。',
  CHAIN_VERIFY:'复核未通过，请隔离原件并联系主管。',
  NET_OFFLINE:'暂时无法连接中央服务。请保留原片，系统会自动补传。',
  NET_AUTH:'工位配对信息已失效。请联系主管，保留待传记录。',
  NET_TLS:'中央证书未通过校验。请核对证书轮换状态。',
  ORIGINAL_CONFLICT:'中央已有同编号的其他原件，请联系主管核查。',
  ORIGINAL_PROOF:'签收或验货记录与原片不一致，请隔离实物并联系主管。',
  DEVICE_NOT_READY:'设备未就绪，请检查两台摄像头、扫码枪和秤的连接。',
  PROMPT_TIMEOUT:'确认超时，请保留现有证据，将实物单独暂存并通知主管。',
  MANUAL_HOLD:'操作员核对时登记了隔离。请保留原件，联系主管处理。',
  CANCELLED:'操作员已中止本次作业。',
  INTERRUPTED:'工作台重启，原采集没有完成。',
  CHAIN_NOT_FOUND:'未找到记录，请刷新列表后再试。'
 }
 return issues[code.split(' · ')[0]]||code
}
