// End-to-end checks against the isolated launcher's real HTTP store.
const { chromium } = require('playwright')
const fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict')
const target = process.env.P1_URL, code = process.env.IAM_SETUP
const root = path.join(process.env.CONTINUITY_REPORT || 'artifacts/continuity', 'browser', 'continuity')
const result = { group:'continuity',fingerprint:'', simulated:true, passed:false, notes:[], layouts:[], http:[], errors:[] }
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
 page.setDefaultTimeout(90000)
 page.on('pageerror',e=>result.errors.push(clean(e.message).slice(0,160)))
 page.on('response',r=>{if(r.status()>=400)result.http.push([r.status(),new URL(r.url()).pathname])})
 await page.goto(target,{waitUntil:'domcontentloaded'})
 return page
}
const field=(p,k)=>p.getByTestId('iam-'+k)
const area=(p,k)=>p.getByTestId('continuity-'+k)
const nav=p=>p.locator('[data-panel="continuity"]')
async function create(owner,username,roles,display){
 const res=await owner.context().request.post(new URL('identity/create',target).href,{
   headers:{'X-Workbench':'1','X-User':'continuity_admin'},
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
  check('continuity-'+mode+'-'+width,overflow<=1)
  if(width===1360||width===360)await shot(page,mode+'-'+width)
 }
 await page.setViewportSize({width:1360,height:900})
}

async function request(page,username,endpoint,data){
 const opts={headers:{'X-Workbench':'1','X-User':username},data,timeout:180000}
 const url=new URL(endpoint,target).href
 return data?page.context().request.post(url,opts):page.context().request.get(url,opts)
}
async function state(page,trigger){
 const [r]=await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/continuity/state'),
   trigger()
 ])
 assert.ok(r.ok(),'state '+r.status())
 await page.locator('[data-testid="continuity"][aria-busy="false"]').waitFor()
 return r.json()
}
async function open(page){return state(page,()=>nav(page).click())}
async function refresh(page){return state(page,()=>area(page,'refresh').click())}
async function action(page,id){
 const [r]=await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/continuity/actions',{timeout:210000}),
   area(page,id).click()
 ])
 assert.ok(r.ok(),'continuity '+id+' failed with '+r.status()+' '+(r.ok()?'':clean((await r.text()).slice(0,100))))
 const value=await r.json()
 await page.locator('[data-testid="continuity"][aria-busy="false"]').waitFor()
 return value
}
async function select(page,point){
 await area(page,'picker').selectOption(point)
 assert.equal(await area(page,'id').innerText(),point)
}
function lookup(state,id){return state.points.find(p=>p.id===id)?.result}
async function run(){
 assert.ok(code&&target&&new URL(target).hostname==='127.0.0.1','local continuity fixture is required')
 fs.mkdirSync(root,{recursive:true})
 const exe=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(exe)?{executablePath:exe}:{})})
 let current
 try{
  const admin=current=await visit(browser)
  await field(admin,'bootstrap').fill(code)
  await field(admin,'username').fill('continuity_admin')
  await field(admin,'display').fill('仓库账号管理员')
  await field(admin,'password').fill(password)
  await field(admin,'confirm').fill(password)
  await field(admin,'submit').click()
  await field(admin,'self').waitFor()
  check('continuity-admin-entry',await nav(admin).isVisible())
  await create(admin,'continuity_second',['ADMIN'],'复核管理员')
  await create(admin,'continuity_service',['SERVICE'],'售后经办人')
  const other=current=await login(browser,'continuity_second')
  await nav(other).waitFor()
  check('continuity-second-entry',await nav(other).isVisible())
  const staff=current=await login(browser,'continuity_service')
  await staff.getByTestId('case-seed').waitFor()
  check('continuity-service-no-entry',await nav(staff).count()===0)
  const forbidden=await request(staff,'continuity_service','continuity/state')
  check('continuity-state-denied',forbidden.status()===403&&(await forbidden.json()).code==='ACCOUNT_DENIED')
  for(const action of ['inspect','review','report']){
    const denied=await request(staff,'continuity_service','continuity/actions',{action,id:'0'.repeat(32)})
    check('continuity-'+action+'-denied',denied.status()===403&&(await denied.json()).code==='ACCOUNT_DENIED')
  }
  await staff.getByTestId('case-seed').click()
  await staff.getByTestId('case-open').click()
  await staff.getByTestId('case-created').waitFor()
  check('continuity-case-prepared',(await staff.getByTestId('case-created').innerText()).includes('O-2601'))
  current=admin
  const initialState=await open(admin)
  const oldest=initialState.points.at(-1)
  check('continuity-first-witness',oldest?.available&&!oldest.eligible)
  check('continuity-initial-state',initialState.simulated&&!!initialState.active&&!!initialState.fingerprint)
  check('continuity-empty-result',await area(admin,'empty').isVisible())
  check('continuity-not-authorized-for-live',!(await admin.getByRole('button',{name:/放行|批准恢复|切换当前库/}).count()))
  const backup=await request(admin,'continuity_admin','storage/actions',{action:'backup'})
  assert.ok(backup.ok(),'failed to create the manual point')
  const reference=(await backup.json()).backups.find(x=>x.kind==='manual').id
  const next=await refresh(admin)
  check('continuity-manual-witness',next.points.some(x=>x.id===reference&&x.available&&x.eligible))
  await select(admin,reference)
  check('continuity-point-selected',await area(admin,'inspect').isEnabled())
  const inspected=await action(admin,'inspect')
  const entry=lookup(inspected,reference)
  check('continuity-isolated',inspected.active===initialState.active&&entry?.isolated&&!entry.production_open&&!entry.field_signed)
  check('continuity-current-verified',entry?.consistent&&entry.current&&!entry.stale&&!entry.differences.length&&entry.seconds>=0)
  check('continuity-orders-and-returns',entry.counts.orders===1&&entry.counts.cases===1&&entry.anchored&&entry.audit>0)
  check('continuity-replay',entry.replay.unresolved===0&&!entry.lost_receipts.length&&!entry.blocked_stations.length)
  check('continuity-all-sample-categories',entry.samples.length===4&&entry.samples.every(s=>s.total===s.checked))
  check('continuity-missing-samples-visible',(await area(admin,'samples').innerText()).includes('无样本'))
  const reproduction=await area(admin,'reproduction').innerText()
  check('continuity-replay-scenarios',entry.scenarios.map(s=>s.kind).join(',')==='normal,refund,corrected,history'&&['正常单','仅退款','错绑纠正','跨版本案件','无可用导出','无样本'].every(x=>reproduction.includes(x)))
  check('continuity-verified-caption',(await area(admin,'summary').innerText()).includes('逐件核对一致'))
  check('continuity-self-no-review',await area(admin,'self').isVisible()&&!await area(admin,'review').count())
  check('continuity-export-disabled',await area(admin,'report').isDisabled())
  const selfReview=await request(admin,'continuity_admin','continuity/actions',{action:'review',id:reference,run_id:entry.run_id,reason:'拒绝同一人复核'})
  check('continuity-self-rejected',selfReview.status()===403&&(await selfReview.json()).code==='SAME_OPERATOR')
  const preflight=await request(admin,'continuity_admin','continuity/actions',{action:'report',id:reference,run_id:entry.run_id})
  check('continuity-unsigned-not-exported',preflight.status()===409&&(await preflight.json()).code==='REVIEW_REQUIRED')
  await layout(admin,'inspection')
  current=other
  await open(other)
  await select(other,reference)
  check('continuity-second-can-review',await area(other,'review').isEnabled())
  await area(other,'review').click()
  await area(other,'reason').fill('取消意见')
  await area(other,'close').click()
  await area(other,'review').click()
  check('continuity-clear-draft',!(await area(other,'reason').inputValue()))
  check('continuity-selection-locked',await area(other,'picker').isDisabled()&&await area(other,'refresh').isDisabled())
  await area(other,'confirm').check()
  await area(other,'reason').fill('核对')
  check('continuity-short-reason',await area(other,'submit').isDisabled())
  await area(other,'reason').fill('差异\n核对')
  check('continuity-printable-reason',await area(other,'submit').isDisabled())
  await area(other,'confirm').uncheck()
  const reason='核对订单和退件记录，未发现差异。未采集录像的类别留待现场复验。'
  await area(other,'reason').fill(reason)
  check('continuity-confirm-required',await area(other,'submit').isDisabled())
  await area(other,'confirm').check()
  check('continuity-reviewed-button',await area(other,'submit').isEnabled())
  await layout(other,'review')
  const revised=await action(other,'submit')
  const reviewed=lookup(revised,reference)
  check('continuity-different-reviewer',reviewed.review?.actor==='continuity_second'&&reviewed.actor==='continuity_admin')
  check('continuity-reviewed-no-switch',!reviewed.production_open&&revised.active===initialState.active)
  check('continuity-opinion-rendered',(await area(other,'reviewed').innerText()).includes(reason))
  check('continuity-reviewed-no-repeat',!await area(other,'review').count())
  const [file,data]=await Promise.all([other.waitForEvent('download'),action(other,'report')])
  const dest=path.join(root,'export.json')
  await file.saveAs(dest)
  const exported=JSON.parse(fs.readFileSync(dest,'utf8'))
  result.fingerprint=revised.fingerprint
  check('continuity-signed-json',exported.fingerprint===result.fingerprint&&!!exported.signature_b64&&!!exported.public_key_b64&&exported.sha256===data.sha256)
  check('continuity-report-bound',exported.report.run_id===entry.run_id&&exported.report.id===reference&&exported.report.review.actor==='continuity_second')
  check('continuity-report-no-secret',![password,initial,employee,code,'OUT-0081','IN-9016'].some(word=>JSON.stringify(exported).includes(word)))
  current=admin
  await refresh(admin)
  check('continuity-shared-review',(await area(admin,'reviewed').innerText()).includes('continuity_second'))
  await select(admin,oldest.id)
  const history=await action(admin,'inspect')
  const prior=lookup(history,oldest.id)
  check('continuity-older-point',prior?.consistent&&!prior.current&&prior.isolated&&!prior.production_open)
  check('continuity-differences-listed',prior.differences.some(x=>x.kind==='orders')&&prior.differences.some(x=>x.kind==='cases'))
  check('continuity-impact-highlighted',await area(admin,'history').isVisible()&&(await area(admin,'differences').innerText()).includes('订单'))
  check('continuity-blocked-no-switch',history.active===initialState.active)
  await layout(admin,'differences')
  current=other
  await refresh(other)
  await select(other,oldest.id)
  check('continuity-difference-can-review',await area(other,'review').isEnabled())
  current=staff
  await Promise.all([staff.waitForResponse(r=>new URL(r.url()).pathname==='/v1/orders/events'),staff.getByTestId('case-seed').click()])
  current=other
  const latest=await refresh(other)
  check('continuity-stale-result',lookup(latest,oldest.id).stale&&await area(other,'stale').isVisible())
  check('continuity-stale-recheck-required',!await area(other,'review').count()&&await area(other,'inspect').isEnabled())
  const rejected=await request(other,'continuity_second','continuity/actions',{action:'review',id:oldest.id,run_id:prior.run_id,reason:'禁止复核已失效的报告'})
  check('continuity-stale-review-rejected',rejected.status()===409&&(await rejected.json()).code==='NEWER_STATE')
  await select(other,reference)
  check('continuity-signed-history-available',lookup(latest,reference).stale&&await area(other,'report').isEnabled())
  check('continuity-event-trail',['inspect','review','report'].every(op=>latest.events.some(e=>e.action===op)))
  await shot(other,'stale')
  check('continuity-no-browser-errors',!result.errors.length)
  check('continuity-no-http-errors',!result.http.length)
  result.passed=true
 }catch(e){
  if(current){
    console.error(clean((await current.locator('body').innerText().catch(()=>'' )).slice(-1000)))
    console.error(JSON.stringify({http:result.http,errors:result.errors}))
  }
  throw e
 }finally{
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
  await browser.close()
 }
}
run().catch(e=>{console.error(clean(e.stack));process.exitCode=1})
