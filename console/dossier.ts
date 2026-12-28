import {client,invalidate,pollingAllowed,principal} from './identity'
import type {RecordFile} from './chain'
export type Step={
   version:number,action:string,cid:string,at:string,actor?:string,parcel?:string,station?:string,net_g?:number,
   files?:RecordFile[],condition?:string,note?:string,decision?:string,receipt?:string,attempt?:string,
   weights?:Record<string,number>,gross_g?:number,approved_by?:string,received_at?:string,sha256?:string,pin?:string
}
export type CaseState={cid:string,physical:boolean,missing?:string[],warnings?:string[],stage?:string,requested_by?:string,decision?:string,round_no?:number,existing?:{station:string,purpose:string,integrity:string,completeness:string,net?:string,held:boolean}[]}
export type RecordState={source:string,oid:string,revision:number,version:number,events:Step[],cases:CaseState[]}
export const operation:Record<string,string>={prepare:'分配采集编号',release:'结束未签收采集',seal:'原片归档',submit:'提交售后证据',
    judge:'风险复核',request:'申请制包',approve:'主管批准',reject:'退回重核',withdraw:'撤回授权',export:'生成申诉包'}
export const phase:Record<string,string>={INCOMPLETE:'待补齐',READY:'待复核',MORE:'待补证',JUDGED:'已完成复核',REQUESTED:'待主管审批',APPROVED:'已批准',REWORK:'待重核'}
export const decisions:Record<string,string>={AGREE:'建议支持申请',DISPUTE:'建议申诉',MORE:'要求补证'}
export const problems:Record<string,string>={
 DOSSIER_HOLD:'恢复核对或停服期间暂不可处理，请联系主管。',DOSSIER_INTEGRITY:'证据校验未通过，已停止读取。请保留现场文件并通知主管。',
 DOSSIER_STORAGE:'证据库暂不可用，请核对备份与工位连接。',DOSSIER_DENIED:'当前账号没有此项权限。',
 DOSSIER_PHOTO:'请选择可读取的 PNG 或 JPEG 图片，最多 2 MB、400 万像素。',DOSSIER_CHANGED:'订单或证据刚被更新，请刷新并重新核对。',
 DOSSIER_INCOMPLETE:'请先补齐缺少的材料。',DOSSIER_DIFFERENCE:'请先确认已核对重量及验货差异。',
 DOSSIER_SOURCE:'采集来源与订单不符，请联系主管。',DOSSIER_NOT_READY:'未找到这笔单的中央回执。请先确认签收或等待补传。',
 DOSSIER_KIND:'本单无需实物收件。',DOSSIER_ACTIVE:'请先在原片采集处中止并登记隔离。已签收的原片不能释放。',
 DOSSIER_CONFLICT:'原提交号已被使用，请刷新核对。',DOSSIER_DUPLICATE:'已完成过此操作，请刷新查看记录。',
 DOSSIER_LIMIT:'材料超出本机容量限制，请联系主管。',DOSSIER_STAGE:'进度已变化，请刷新后核对最新结果。',
 SAME_OPERATOR:'申请人不能审批自己的申请，请交给另一位主管。',DOSSIER_WITHDRAWN:'材料已变更或授权已撤回，请重新复核。',
 ORDER_FIELDS:'请核对输入内容。说明需为 4 至 240 个可打印字符。'
}
export async function download(scope:Record<string,string>,item:Step) {
 const viewer=principal.value
 const params=new URLSearchParams({...scope,name:'dossier.zip',version:String(item.version)})
 const response=await fetch('/dossier/file?'+params,{headers:client(),cache:'no-store'})
 if(response.status===401&&principal.value===viewer)invalidate()
 if(!response.ok)throw Error((await response.json()).code)
 const bytes=await response.arrayBuffer()
 const sum=Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256',bytes)),v=>v.toString(16).padStart(2,'0')).join('')
 if(sum!==item.sha256||viewer!==principal.value||!pollingAllowed())throw Error('DOSSIER_INTEGRITY')
 const link=document.createElement('a')
 const url=URL.createObjectURL(new Blob([bytes],{type:'application/zip'}))
 link.href=url
 link.download='WH1-'+scope.source+'-'+sum.slice(0,16)+'.zip'
 link.click()
 window.setTimeout(()=>URL.revokeObjectURL(url),30000)
}
