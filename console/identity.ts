import {ref} from 'vue'
export type Principal={username:string,display:string,permissions:string[],roles:string[],revision:number,must_change:boolean,expires_at:string,account_expires_at:string|null,tenant:string,shop:string,warehouse:string}
export const secure=ref(false), principal=ref<Principal>()
export const can=(p:string)=>!secure.value||!!principal.value?.permissions.includes(p)
export function client(){
 const h:Record<string,string>={}
 if(secure.value){
   h['X-Workbench']='1'
   h['X-User']=principal.value?.username||'-'
 }
 return h
}
export function invalidate(){
 if(secure.value&&principal.value)window.dispatchEvent(new Event('identity-ended'))
}
const errors:Record<string,string>={
USERNAME:'账号须以字母开头，限 3–40 个字母、数字、点、下划线或短横线。',RESERVED_USERNAME:'该账号为系统保留名，请换一个。',ROLE_ID:'岗位代码须以大写字母开头，限 3–32 个大写字母、数字或下划线。',PASSWORD_POLICY:'密码须为 12–128 个可打印字符，不能与账号相同或只重复同一字符。',PASSWORD_REUSED:'新密码不能与原密码相同。',CURRENT_PASSWORD:'当前密码不正确。',DISPLAY:'请填写 1–64 字的名称。',REASON:'请填写 1–200 字操作原因。',EXPIRY:'到期时间须晚于当前时间，管理员不能设置到期。',FIELDS:'请核对填写的内容。',USER_EXISTS:'此账号已存在。',ROLE_EXISTS:'此岗位代码已存在。',USER_NOT_FOUND:'账号不存在。',ROLE_NOT_FOUND:'岗位已变更，请刷新。',STALE_REVISION:'记录已被修改，请刷新后核对最新内容。',ROLE_IN_USE:'还有账号使用此岗位，请先调整授权。',BUILTIN_ROLE:'系统内置岗位不可修改。',SELF_CHANGE:'请由另一名管理员操作你的账号。',ADMIN_EXCLUSIVE:'账号安全管理员不能兼任业务岗位。',ORIGINALS_REQUIRE_REVIEW:'原件读取须同时授予售后或风控权限。',ROLE_REQUIRED:'请至少选择一个岗位。',PERMISSION_REQUIRED:'请至少选择一项权限。',INVALID_PERMISSION:'选择的权限无效。',LAST_ADMIN:'至少保留一位有效管理员。',ADMIN_PERMISSION_RESERVED:'自定义岗位不能授予账号管理权限。',INVALID_LOGIN:'账号或密码不正确，或账号已失效。',ACCOUNT_LOCKED:'登录失败次数过多，请稍后再试或联系管理员解锁。',INVALID_BOOTSTRAP:'初始化码无效，请核对本次启动窗口。',ALREADY_SETUP:'管理员已创建，请刷新后登录。',LOGIN_REQUIRED:'登录已失效，请重新登录。',PASSWORD_CHANGE_REQUIRED:'请先修改临时密码。',ACCOUNT_DENIED:'此操作需要账号管理权限。'}
// A poll started before a logout or credential change belongs to the old session.
let sessionChange=0
let snapshots=new AbortController()
export function snapshotSignal(){return snapshots.signal}
export function pollingAllowed(){return !!principal.value&&!principal.value.must_change&&!sessionChange}
export async function iam<T=any>(op:string,body:object={}):Promise<T>{
 const owner=principal.value
 const changesSession=['setup','login','logout','password'].includes(op)
 if(changesSession){
   sessionChange++
   snapshots.abort()
   snapshots=new AbortController()
 }
 try{
   const r=await fetch('/identity/'+op,{method:'POST',headers:{...client(),'Content-Type':'application/json'},body:JSON.stringify(body),cache:'no-store'})
   const reply=await r.json()
   if(!r.ok){
     if(reply.code==='LOGIN_REQUIRED'&&owner===principal.value&&(changesSession||!sessionChange))invalidate()
     throw Error(errors[reply.code]||'操作未完成，请刷新后重试。')
   }
   return reply
 }finally{if(changesSession)sessionChange--}
}
