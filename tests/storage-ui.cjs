// End-to-end checks against the isolated launcher's real HTTP store.
const { chromium } = require('playwright')
const fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict')
const target = process.env.P1_URL, code = process.env.IAM_SETUP
const root = path.join(process.env.STORAGE_REPORT || 'artifacts/storage', 'browser', 'storage')
const result = { group:'storage', simulated:true, passed:false, notes:[], layouts:[], http:[], errors:[] }
const password='Local-Archive-Pilot-750!', initial='Local-Archive-Temp-830!', employee='Local-Archive-Staff-530!'
const clean=text=>[password,initial,employee,code].filter(Boolean).reduce((s,t)=>s.replaceAll(t,'***'),String(text))
function check(name,ok){
 assert.ok(ok,name)
 assert.ok(!result.notes.includes(name),name)
 result.notes.push(name)
 console.log('PASS',name)
}
async function visit(browser){
 const page=await browser.newPage({viewport:{width:1360,height:900},locale:'zh-CN'})
 page.setDefaultTimeout(45000)
 page.on('pageerror',e=>result.errors.push(clean(e.message).slice(0,160)))
 page.on('response',r=>{if(r.status()>=400)result.http.push([r.status(),new URL(r.url()).pathname])})
 await page.goto(target,{waitUntil:'domcontentloaded'})
 return page
}
const field=(p,k)=>p.getByTestId('iam-'+k)
const area=(p,k)=>p.getByTestId('storage-'+k)
const nav=p=>p.locator('[data-panel="storage"]')
async function create(owner,username,roles,display){
 const res=await owner.context().request.post(new URL('identity/create',target).href,{
   headers:{'X-Workbench':'1','X-User':'storage_admin'},
   data:{username,display,roles,password:initial,expires_at:null,reason:'验证备份与恢复职责隔离'}
 })
 assert.ok(res.ok(),'could not provision temporary account')
}
async function login(browser,username){
 const p=await visit(browser)
 await field(p,'username').fill(username)
 await field(p,'password').fill(initial)
 await field(p,'submit').click()
 await field(p,'new').waitFor()
 await field(p,'password').fill(initial)
 await field(p,'new').fill(employee)
 await field(p,'confirm').fill(employee)
 await field(p,'submit').click()
 return p
}
async function shot(page,name){
 await page.evaluate(()=>window.scrollTo(0,0))
 assert.equal(await page.locator('input[type=password]').count(),0)
 await page.screenshot({path:path.join(root,name+'.png'),fullPage:true,animations:'disabled'})
}
async function layout(page,mode){
 for(const width of [1360,1024,768,360,320]){
  await page.setViewportSize({width,height:900})
  const overflow=await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth)
  result.layouts.push({p:mode,width,overflow})
  check('storage-'+mode+'-'+width,overflow<=1)
  if(width===1360||width===360)await shot(page,mode+'-'+width)
 }
 await page.setViewportSize({width:1360,height:900})
}
async function action(p,id){
 const [response]=await Promise.all([
   p.waitForResponse(r=>new URL(r.url()).pathname==='/storage/actions',{timeout:180000}),
   area(p,id).click()
 ])
 assert.ok(response.ok(),'storage '+id+' failed with '+response.status())
 const snapshot=await response.json()
 await p.locator('[data-testid="storage"][aria-busy="false"]').waitFor()
 await area(p,'result').waitFor()
 return snapshot
}
async function decide(page,id,reason){
 await area(page,id).click()
 await area(page,'reason').fill('核对')
 await area(page,'confirm').check()
 check('storage-reason-required-'+id,await area(page,'submit').isDisabled())
 await area(page,'reason').fill('第一行\n第二行')
 check('storage-reason-format-'+id,await area(page,'submit').isDisabled())
 await area(page,'confirm').uncheck()
 await area(page,'reason').fill(reason)
 check('storage-confirm-required-'+id,await area(page,'submit').isDisabled())
 await area(page,'confirm').check()
 if(id==='approve')await layout(page,'approve')
 return action(page,'submit')
}
async function refresh(p){
 const [response]=await Promise.all([
   p.waitForResponse(r=>new URL(r.url()).pathname==='/storage/state'),
   area(p,'refresh').click()
 ])
 assert.ok(response.ok())
 await p.locator('[data-testid="storage"][aria-busy="false"]').waitFor()
 return response.json()
}
async function run(){
 assert.ok(code&&target&&new URL(target).hostname==='127.0.0.1','local storage fixture is required')
 fs.mkdirSync(root,{recursive:true})
 const exe=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(exe)?{executablePath:exe}:{})})
 let current
 try{
  const admin=current=await visit(browser)
  await field(admin,'bootstrap').fill(code)
  await field(admin,'username').fill('storage_admin')
  await field(admin,'display').fill('仓库账号管理员')
  await field(admin,'password').fill(password)
  await field(admin,'confirm').fill(password)
  await field(admin,'submit').click()
  await field(admin,'self').waitFor()
  check('storage-admin-entry',await nav(admin).isVisible())
  await create(admin,'storage_second',['ADMIN'],'复核管理员')
  await create(admin,'storage_service',['SERVICE'],'售后经办人')
  const other=current=await login(browser,'storage_second')
  await nav(other).waitFor()
  check('storage-second-entry',await nav(other).isVisible())
  const staff=current=await login(browser,'storage_service')
  await staff.getByTestId('case-seed').waitFor()
  check('storage-service-no-entry',await nav(staff).count()===0)
  const headers={'X-Workbench':'1','X-User':'storage_service'}
  const forbidden=await staff.context().request.get(new URL('storage/state',target).href,{headers})
  check('storage-state-private',forbidden.status()===403&&(await forbidden.json()).code==='ACCOUNT_DENIED')
  const denied=await staff.context().request.post(new URL('storage/actions',target).href,{headers,data:{action:'backup'}})
  check('storage-actions-private',denied.status()===403&&(await denied.json()).code==='ACCOUNT_DENIED')
  check('storage-workbench-retained',(await staff.locator('footer').innerText()).includes('保存在本机'))
  await field(staff,'profile').click()
  await field(staff,'new').waitFor()
  check('storage-profile-no-entry',await nav(staff).count()===0)
  await staff.getByRole('button',{name:'返回工作台'}).click()
  await staff.getByTestId('case-seed').click()
  await staff.getByTestId('case-open').click()
  await staff.getByTestId('case-created').waitFor()
  check('storage-case-created',(await staff.getByTestId('case-created').innerText()).includes('O-2601'))
  current=admin
  await nav(admin).click()
  await area(admin,'summary').waitFor()
  check('storage-profile-retained',(await admin.locator('footer').innerText()).includes('保存在本机'))
  const state=await refresh(admin)
  check('storage-schedule',state.interval_minutes>0&&state.keep>0&&state.free_bytes>0&&!!state.active)
  const backup=await action(admin,'backup')
  const reference=await area(admin,'id').innerText()
  const entry=backup.backups.find(b=>b.id===reference)
  check('storage-manual-selected',entry?.kind==='manual'&&entry.bytes>0)
  check('storage-drill-required',await area(admin,'request').isDisabled())
  const verified=await action(admin,'verify')
  check('storage-confirm-verification',!!verified.backups.find(b=>b.id===reference)?.verified_at)
  const trial=await action(admin,'drill')
  const drill=trial.backups.find(b=>b.id===reference)?.drill
  await area(admin,'drill-report').waitFor()
  check('storage-independent-trial',drill?.consistent&&drill.orders===1&&drill.cases===1&&drill.seconds>=0&&trial.active===state.active)
  check('storage-report-rendered',(await area(admin,'drill-report').innerText()).includes('核对一致'))
  check('storage-audit-anchored',drill.audit>0&&drill.anchored===drill.audit&&(await area(admin,'audit').innerText()).includes('覆盖 '+drill.audit+' 条'))
  check('storage-request-ready',await area(admin,'request').isEnabled())
  await layout(admin,'drill')
  await area(admin,'request').click()
  await area(admin,'reason').fill('撤销本次草稿')
  await admin.getByRole('button',{name:'返回',exact:true}).click()
  check('storage-abandon-intent',!await area(admin,'pending').count()&&!await area(admin,'reason').count())
  const requested=await decide(admin,'request','演练样例与清单一致，请独立复核')
  check('storage-submit-intent',requested.pending?.id===reference&&!requested.pending.approved&&requested.pending.actor==='storage_admin')
  check('storage-self-cannot-approve',!await area(admin,'approve').count()&&await area(admin,'backup').isDisabled())
  current=other
  await nav(other).click()
  await area(other,'pending').waitFor()
  check('storage-recheck-pending',(await area(other,'pending').innerText()).includes('storage_admin')&&await area(other,'approve').isEnabled())
  const approved=await decide(other,'approve','已核实申请人与演练结果，同意恢复')
  check('storage-distinct-approval',approved.pending?.id===reference&&approved.pending.approved)
  check('storage-restart-instruction',(await area(other,'pending').innerText()).includes('重启'))
  check('storage-approver-visible',(await area(other,'pending').innerText()).includes('storage_second'))
  await shot(other,'restart')
  current=admin
  await refresh(admin)
  check('storage-shared-decision',(await area(admin,'pending').innerText()).includes('已批准'))
  const stopped=await decide(admin,'cancel','本次仅验证恢复授权，不切换业务库')
  check('storage-revoke-approved',!stopped.pending&&stopped.active===state.active&&await area(admin,'backup').isEnabled())
  check('storage-audit-retained',stopped.events.some(e=>e.actor==='storage_second')&&stopped.events.some(e=>e.actor==='storage_admin'))
  current=staff
  await Promise.all([
    staff.waitForResponse(r=>new URL(r.url()).pathname==='/v1/orders/events'),
    staff.getByTestId('case-seed').click()
  ])
  current=admin
  const latest=await refresh(admin)
  await admin.locator('[data-backup="'+reference+'"]').click()
  check('storage-old-point-stale',latest.backups.find(b=>b.id===reference)?.eligible===false)
  check('storage-block-regression',await area(admin,'newer').isVisible()&&await area(admin,'request').isDisabled())
  await shot(admin,'newer-state')
  check('storage-no-browser-errors',!result.errors.length)
  check('storage-no-http-errors',!result.http.length)
  result.passed=true
 }catch(e){
  if(current){
    console.error(clean((await current.locator('body').innerText().catch(()=>'' )).slice(-850)))
    console.error(JSON.stringify({http:result.http,errors:result.errors}))
  }
  throw e
 }finally{
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
  await browser.close()
 }
}
run().catch(e=>{console.error(clean(e.stack));process.exitCode=1})
