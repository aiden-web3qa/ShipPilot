import {client,invalidate,pollingAllowed,principal} from './identity'
import {problems} from './dossier'

export type Scope={source:'SIM'|'DESK',oid:string,cid:string}
export type Photo={id:string,label:string,origin:string,version:number,at:string}
export type Shot={photo:Photo,area:number[],url:string,hash:string}
type Frame={slot:number,quality:string,confidence:string,product:string,mark:string,zone:string,defect:string,package:string,code:string|null,barcode?:string|null,scan?:string,count:number|null}
type Job={id:string,mode:string,phase:string,issue?:string,pending:boolean,at:string,deadline:string,actor:string,version:string,model:string,
 completed?:string,prompt:string,sources:(Photo&{sent_hash:string,area:number[]})[],
 result?:{frames:Frame[],model:string,findings:string[],tokens:number|null,elapsed_ms?:number,effort_echoed?:boolean},feedback?:{actor:string,at:string,note:string,opinion:string}}
export type Overview=Scope&{basis:string,available:boolean,policy:{enabled:boolean,authorized:boolean,limit:number,used:number,model:string,version:string},
 photos:Photo[],jobs:Job[],measures:{sent:number|null,received:number|null,delta:number|null,physical:boolean,other:number|null,
 comparable:boolean,calibrated:boolean,captured:(number|null)[],priority:string,reasons:string[],missing:string[]}}

export const names:Record<string,string>={
 shipping:'发货',return:'退货',claim:'售后',DEMO:'本机模拟',CLOUD:'云端识别',HIGH:'高',MEDIUM:'中',LOW:'低',
 UNKNOWN:'无法判断',CLEAR:'清晰',DARK:'偏暗',GLARE:'过曝或反光',BLUR:'模糊',BLOCKED:'有遮挡',OTHER:'其他品类',MIXED:'多品类',
 APPLE:'苹果',PEAR:'梨',ORANGE:'柑橘',GRAPE:'葡萄',POMELO:'柚子',KIWI:'猕猴桃',PEACH:'桃',MANGO:'芒果',SWEET_POTATO:'甘薯',
 YAM:'山药',POTATO:'土豆',CHESTNUT:'板栗',HAZELNUT:'榛子',DATE:'枣',WALNUT:'核桃',CORN:'玉米',LOTUS:'莲藕',
 BROWN_PATCH:'棕褐色斑块',GREEN_PATCH:'灰绿色斑块',EXPOSED_FLESH:'浅色缺口',FOREIGN:'疑似异物',NORMAL:'未见明显斑块或缺口',
 BRUISE:'疑似压伤',BREAK:'疑似破裂',MOLD:'疑似霉斑',LEAK:'疑似渗漏',ROT:'疑似腐坏',NONE:'未见明显异常',
 INTACT:'外包装完整',TORN:'外包装破损',WET:'外包装潮湿',OPEN:'已打开',
 TL:'左上',TC:'上方',TR:'右上',ML:'左侧',MC:'中央',MR:'右侧',BL:'左下',BC:'下方',BR:'右下',
 RUNNING:'识别中',TIMEOUT:'已超时，先人工核对',DONE:'已返回',STALE:'材料变化或暂停，原结果不可用',CANCELLED:'已取消',
 INTERRUPTED:'任务中断，未自动重发',FAILED:'识别未完成',USE:'与原图相符',CORRECT:'需要纠正',DISMISS:'不采用'
}
const hints:Record<string,string>={
 MODEL_MISMATCH:'返回的模型不一致，本次结果未采用。',EFFORT_MISMATCH:'推理等级不符，本次结果未采用。',AI_COST:'月度预算不足或有待核对费用，请联系运维。',
 ...problems,AI_FIELDS:'请核对选择的图片与说明。',AI_CROP:'请调整裁剪范围，保留足够的画面。',AI_BUSY:'该售后已有识别任务，请稍后刷新。',
 AI_PREVIEW:'图片预览已变化，请重新选图。',AI_DENIED:'当前岗位没有此项权限。',AI_DISABLED:'云端识别未启用，可继续人工复核。',
 AI_PHOTO:'图片无法读取，请核对原件。',AI_IMAGE:'图片不在当前授权范围内。',AI_LIMIT:'图片过大，请减少选图或裁剪后重试。',
 AI_BUDGET:'本机今日云端额度已用完，请人工复核。',AI_CHANGED:'单据已变化，请刷新证据再核对。',AI_INTEGRITY:'识别记录校验失败，请交给主管核实。',
 AI_DUPLICATE:'相同图片已有识别结果，请查看记录。',AI_HOLD:'分析已暂停，请继续人工处理。',AI_STORAGE:'分析记录暂不可用，请人工核实。',
 AI_CONSENT:'请确认选图和隐私检查。',AI_CONFLICT:'提交编号与内容冲突，请重新核对。',AI_SELECTION:'一次请选择 1 到 4 张图。',
 AI_FINISHED:'处理结果已变化，请刷新查看。',AI_OVERLOAD:'识别任务已满，请先人工核对。',AUTH:'云端凭据或模型权限异常。',RATE:'服务繁忙，请稍后重试。',
 BALANCE:'模型额度不足，请联系主管。',INVALID_OUTPUT:'返回内容无法校验，未采纳。',INCOMPLETE:'模型输出不完整，未采纳。',
 NETWORK:'无法连接模型服务。',NETWORK_TIMEOUT:'模型连接超时。',UNAVAILABLE:'服务暂时不可用。',QUEUE_TIMEOUT:'排队超时，未发送图片。',DISABLED:'云端识别已关闭。',REQUEST:'云端未接受此次请求，请联系主管核对模型配置。',AI_UNKNOWN:'本单未找到该识别任务。'
}
export function explain(reason:string){return hints[reason.split(' ')[0]]||'暂时无法识别，请核对网络或登录状态，可继续人工复核。'}

export async function preview(scope:Scope,basis:string,photo:Photo,area:number[]):Promise<Shot>{
 const owner=principal.value
 const params=new URLSearchParams({...scope,basis,id:photo.id,area:area.join(',')})
 const res=await fetch('/advice/preview?'+params,{headers:client(),cache:'no-store'})
 if(res.status===401&&owner===principal.value)invalidate()
 if(!res.ok)throw Error((await res.json()).code)
 const blob=await res.blob()
 const hash=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',await blob.arrayBuffer())),x=>x.toString(16).padStart(2,'0')).join('')
 if(!pollingAllowed()||principal.value!==owner||hash!==res.headers.get('X-Preview-SHA256'))throw Error('AI_PREVIEW')
 return {photo,area,url:URL.createObjectURL(blob),hash}
}
