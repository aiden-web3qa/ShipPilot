export type Account={
 username:string, display:string, roles:string[], permissions:string[], revision:number,
 must_change:boolean, enabled:boolean, expires_at:string|null, locked_until:string|null,
 last_login:string|null, active_sessions:number
}
export type Job={id:string,display:string,permissions:string[],builtin:boolean,revision:number,assigned:number}
export type Catalog={items:Job[],permissions:Record<string,string>}
export type AuditEntry={id:string,at:string,actor:string,action:string,target:string,reason:string,detail:string}
export type Command={
 op:'create'|'update'|'reset'|'revoke'|'unlock'|'role_save'|'role_delete',
 body:object, selection:string, feedback:string
}

export const labels:Record<string,string>={
 accounts:'账号与岗位授权管理',shipping:'发货作业',returns:'退货与验货',service:'售后受理与补证',risk:'风险复核',
 originals:'按案读取原件',appeal:'申诉材料与交付',approve:'主管审批',manage:'业务管理',ops:'设备健康查看',audit:'业务审计只读'
}
export function beijing(date:string|null){
 return date?new Date(Date.parse(date)+8*3600000).toISOString().slice(0,16):''
}
export function when(date:string|null){
 return beijing(date).replace('T',' ')
}
export function locked(person:Account){
 return !!person.locked_until&&Date.parse(person.locked_until)>Date.now()
}
export function state(person:Account){
 if(!person.enabled)return '已停用'
 if(person.expires_at&&Date.parse(person.expires_at)<=Date.now())return '已到期'
 if(locked(person))return '已锁定'
 return person.must_change?'待改密':'正常'
}
