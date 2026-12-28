import {request} from './session'
import {can} from './identity'

export type Money={cents?:number}
export type SKU=Money & {id:number,name:string,origin:string,grams:number,chilled:boolean}
export type Item=Money & {id:number,ordered:string,shop:number,product:string,units:number,state:string,manual:boolean,reason?:string}
export type Event={stamp:string,actor:string,action:string,oid?:number,cid?:number}
export type Summary={ready:boolean,desk:number,day:string,volume:number,orders:number,cases:number,staff:number,buyers:number,
  pending:number,end_day:string,seed:number,shops:({id:number,name:string,orders:number}&Money)[],skus:SKU[],audit?:Event[]}
export type Line=Money & {name:string,origin:string,batch:string,sku:number,quantity:number,grams:number,carrier?:string,tail?:string}
export type Claim=Money & {id:number,scenario:string,state:string,opened:string,kind:string,tracking?:string,arrived?:string,
  reviewed?:string,condition?:string,net:number|null,other:number,wrap:number,agent:string,receiver:string,reviewer:string}
export type Order=Item & {revision:number,buyer?:number,region:string,packer:string,sent:string,signed:string,
  net:number,wrap:number,ice:number,tracking:string,carrier:string,remaining:number,lines:Line[],cases:Claim[],
  history?:(Claim&{oid:number})[],events?:Event[],evidence?:{station:string,integrity:string,completeness:string}[]}
export type Listing={items:Item[],page:number,size:number,total:number}
export type Input={action:string,command_id:string,[k:string]:unknown}
export const scenarios:Record<string,string>={SHORT:'退回短重',SWAP:'疑似换品',BRUISE:'运输压伤',ONLY:'仅退款',
  REPEAT:'多次申请',SHADOW:'图片阴影',PARTIAL:'部分退款',MIXED:'混入其他物品'}
export const clues:Record<string,string>={
  SHORT:'核对退回数量、包装皮重和发货批次。',SWAP:'品种存在差异，请对照批次和留证。',BRUISE:'对照发货外观和运输环节记录，暂不判断责任。',
  ONLY:'未要求退回实物，请核实申请依据。',REPEAT:'关联客户曾提出其他申请，请逐单核对。',SHADOW:'预设商品完好，图片有阴影。需要补充不同光线下的照片。',
  PARTIAL:'多次申请须合并核算，累计金额不超过订单金额。',MIXED:'去除包装和夹杂物后再比较商品净重。'}
export const labels:Record<string,string>={WAIT:'待发货',SHIPPED:'运输中',SIGNED:'已签收',AFTER:'有售后',PENDING:'售后待处理',MANUAL:'手动下单',
  OPEN:'待处理',RECEIVED:'已收件',REVIEWED:'已复核',create:'创建订单',dispatch:'模拟发货',sign:'模拟签收',claim:'登记售后',
  receive:'退货称重',review:'完成复核',generate:'生成经营数据'}
export const errors:Record<string,string>={
  DOSSIER_REQUIRED:'此单已进入留证流程，请打开「原片与售后证据」完成操作。',
  ORDER_AMOUNT:'申请金额超出当前可用额度，请核对累计金额。',ORDER_FIELDS:'请检查编号、日期、件数和称量值。',ORDER_EMPTY:'请先联系主管生成模拟数据。',
  ORDER_CHANGED:'单据已变化，请刷新后核对最新版本。',ORDER_MISSING:'未找到订单，请核对来源和编号。',ORDER_CASE_MISSING:'此订单下没有对应售后单。',
  ORDER_STATE:'当前进度不允许此操作，请刷新后核对。',ORDER_DENIED:'当前账号或工位无权执行此操作。',ORDER_EXISTS:'已生成过经营数据，请刷新。原记录不会被覆盖。',
  ORDER_RETURN_EXISTS:'此单已登记实物退回，请处理原售后单。',ORDER_HISTORY:'该客户暂无其他订单的售后申请，请选择实际原因。',
  STATION_BUSY:'当前正在采集，请在空闲时生成数据。',ORDER_STORAGE:'数据库检查未通过，请查看本机存储状态。',ORDER_CONFLICT:'提交编号冲突，请先核对原单。',
  SWITCH_PAUSED:'正在停服，暂不可写。',SWITCH_ISOLATED:'系统处于隔离状态。',RECONCILIATION_HOLD:'恢复核对中，暂不可写。',PENDING_CHANGE:'已批准恢复，暂不可写。'}
export const price=(n?:number)=>n===undefined?'':(n/100).toLocaleString('zh-CN',{style:'currency',currency:'CNY'})
export const stamp=(s?:string)=>s?s.slice(0,16).replace('T',' '):'—'
export const code=(id:number,prefix='MO-')=>prefix+String(id).padStart(8,'0')
export const sku=(id:number)=>'SKU-'+String(id).padStart(3,'0')
export const money=()=>can('manage')||can('risk')||can('service')
export const right=(role:string)=>can('manage')||can(role)
export function get<T>(path:string,params:Record<string,string>={}):Promise<T>{
  const qs=new URLSearchParams(Object.entries(params).filter(([,v])=>!!v)).toString()
  return request('/orders/'+path+(qs?'?'+qs:''))
}
export const post=(data:Input):Promise<{oid?:number,replayed:boolean}>=>request('/orders/actions',{},data,data.command_id)
