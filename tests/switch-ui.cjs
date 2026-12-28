// End-to-end checks against the isolated launcher's real HTTP store.
const { chromium } = require('playwright')
const fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict')
const target = process.env.P1_URL, code = process.env.IAM_SETUP
const root = path.join(process.env.SWITCH_REPORT || 'artifacts/switch', 'browser', 'switch')
const result = { group:'switch',fingerprint:'', simulated:true, passed:false, notes:[], layouts:[], http:[], expected:[], errors:[] }
const password='Local-Switch-Pilot-750!', initial='Local-Switch-Temp-830!', employee='Local-Switch-Staff-530!'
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
 page.on('response',r=>{
  if(r.status()<400)return
  const key = [r.status(),new URL(r.url()).pathname]
  if(page.expected && key[0]===page.expected[0] && key[1]===page.expected[1]){
   result.expected.push(key)
   delete page.expected
  }else result.http.push(key)
 })
 await page.goto(target,{waitUntil:'domcontentloaded'})
 return page
}
const field=(p,k)=>p.getByTestId('iam-'+k)
const area=(p,k)=>p.getByTestId('switch-'+k)
const nav=p=>p.locator('[data-panel="switch"]')
async function create(owner,username,roles,display){
 const res=await owner.context().request.post(new URL('identity/create',target).href,{
   headers:{'X-Workbench':'1','X-User':'switch_admin'},
   data:{username,display,roles,password:initial,expires_at:null,reason:'验证版本控制与业务岗位隔离'}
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
  await page.locator('[data-testid="switch-matrix"]').waitFor()
  const overflow=await page.evaluate(()=>Math.max(document.documentElement.scrollWidth-innerWidth,
    ...Array.from(document.querySelectorAll('[data-panel], [data-testid="switch"] button')).map(el=>el.scrollWidth-el.clientWidth)))
  result.layouts.push({p:mode,width,overflow})
  check('switch-'+mode+'-'+width,overflow<=1)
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
   page.waitForResponse(r=>new URL(r.url()).pathname==='/switch/state'),
   trigger()
 ])
 assert.ok(r.ok(),'state '+r.status())
 await page.locator('[data-testid="switch"][aria-busy="false"]').waitFor()
 return r.json()
}
async function open(page){return state(page,()=>nav(page).click())}
async function refresh(page){return state(page,()=>area(page,'refresh').click())}
async function action(page,id,expected=200){
 if(expected!==200)page.expected=[expected,'/switch/actions']
 const [r]=await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/switch/actions',{timeout:210000}),
   area(page,id).click()
 ])
 assert.ok(r.status()===expected,'switch '+id+' failed with '+r.status()+' '+(r.ok()?'':clean((await r.text()).slice(0,100))))
 const value=await r.json()
 await page.locator('[data-testid="switch"][aria-busy="false"]').waitFor()
 return value
}

const parts=['service','ST-03','RC-02']
const equal=(a,b)=>!!a&&!!b&&parts.every(k=>a[k]===b[k])
async function select(page,key,version){await area(page,'version-'+key).selectOption(version)}
async function fill(page,op,reason){
 await area(page,op).click()
 await area(page,'reason').fill(reason)
 await area(page,'confirm').check()
}
async function perform(page,op,reason){
 await fill(page,op,reason)
 return action(page,'submit')
}
async function run(){
 assert.ok(code&&target&&new URL(target).hostname==='127.0.0.1','local switch fixture is required')
 fs.mkdirSync(root,{recursive:true})
 const exe=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(exe)?{executablePath:exe}:{})})
 let current
 try{
  const admin=current=await visit(browser)
  await field(admin,'bootstrap').fill(code)
  await field(admin,'username').fill('switch_admin')
  await field(admin,'display').fill('值班管理员')
  await field(admin,'password').fill(password)
  await field(admin,'confirm').fill(password)
  await field(admin,'submit').click()
  await field(admin,'self').waitFor()
  check('switch-admin-entry',await nav(admin).isVisible())
  await create(admin,'switch_second',['ADMIN'],'复核管理员')
  await create(admin,'switch_service',['SERVICE'],'售后经办人')
  const other=current=await login(browser,'switch_second')
  await nav(other).waitFor()
  check('switch-second-entry',await nav(other).isVisible())
  const staff=current=await login(browser,'switch_service')
  await staff.getByTestId('case-seed').waitFor()
  check('switch-service-no-entry',await nav(staff).count()===0)
  const forbidden=await request(staff,'switch_service','switch/state')
  check('switch-state-denied',forbidden.status()===403&&(await forbidden.json()).code==='ACCOUNT_DENIED')
  for(const action of ['pause','resume','plan','apply','cancel','rollback','report','recover']){
    const denied=await request(staff,'switch_service','switch/actions',{action,revision:0})
    check('switch-'+action+'-denied',denied.status()===403&&(await denied.json()).code==='ACCOUNT_DENIED')
  }
  current=admin
  const initialState=await open(admin)
  const original=initialState.active
  check('switch-simulated-exclusive',initialState.simulated&&initialState.production_open===false)
  check('switch-pinned',initialState.fingerprint.length===64)
  check('switch-all-original',parts.every(k=>original[k]==='v1'))
  check('switch-ready',!initialState.blockers.length&&!initialState.isolated&&initialState.free_mb>0)
  check('switch-health',parts.every(k=>initialState.health.some(h=>h.component===k&&h.ok&&h.version==='v1'&&h.sha256.length===64)))
  check('switch-stations',initialState.stations.length===2&&initialState.stations.every(s=>!s.recording&&!s.pending))
  check('switch-unchanged-disabled',await area(admin,'plan').isDisabled())
  check('switch-no-fallback-yet',await area(admin,'rollback').isDisabled())
  check('switch-no-report-yet',!(await area(admin,'report').count()))
  const opening=await open(other)
  check('switch-second-same-revision',opening.revision===initialState.revision)
  await area(admin,'pause').click()
  await area(admin,'reason').fill('不提交的意见')
  await area(admin,'confirm').check()
  await area(admin,'close').click()
  await area(admin,'pause').click()
  check('switch-cleared',!(await area(admin,'reason').inputValue())&&!(await area(admin,'confirm').isChecked()))
  check('switch-lock-choice',await area(admin,'scope-RC-02').isDisabled()&&await area(admin,'version-service').isDisabled()&&await area(admin,'refresh').isDisabled())
  await area(admin,'confirm').check()
  for(const [key,reason] of [['short','核对'],['space','      '],['line','操作\n原因']]){
    await area(admin,'reason').fill(reason)
    check('switch-invalid-'+key,await area(admin,'submit').isDisabled())
  }
  await area(admin,'reason').fill('核对系统暂停期间的接单范围')
  await area(admin,'confirm').uncheck()
  check('switch-confirm-required',await area(admin,'submit').isDisabled())
  await area(admin,'confirm').check()
  const paused=await action(admin,'submit')
  check('switch-halt-all',paused.paused.join()==='service'&&await area(admin,'resume').isVisible())
  check('switch-subordinate-limited',(await area(admin,'scope-ST-03').innerText()).includes('受限')&&(await area(admin,'scope-RC-02').innerText()).includes('受限'))
  current=staff
  staff.expected=[409,'/v1/orders/events']
  const [blocked]=await Promise.all([staff.waitForResponse(r=>new URL(r.url()).pathname==='/v1/orders/events'),staff.getByTestId('case-seed').click()])
  check('switch-business-blocked',blocked.status()===409&&(await blocked.json()).code==='SWITCH_PAUSED')
  await staff.getByText(/该入口已暂停/).first().waitFor()
  check('switch-business-reason',(await staff.locator('body').innerText()).includes('继续封存'))
  current=other
  await fill(other,'pause','同一旧页面不得重复暂停')
  const stale=await action(other,'submit',409)
  check('switch-stale-rejected',stale.code==='SWITCH_STALE'&&await area(other,'error').isVisible())
  check('switch-stale-locked',await area(other,'pause').isDisabled()&&await area(other,'refresh').isEnabled())
  const synced=await refresh(other)
  check('switch-refresh-retry',synced.revision===paused.revision&&await area(other,'resume').isEnabled())
  const started=await perform(other,'resume','经核对可以恢复正常接单')
  check('switch-resume-all',!started.paused.length&&started.revision>paused.revision)
  current=staff
  await staff.getByTestId('case-seed').click()
  await staff.getByTestId('case-open').click()
  await staff.getByTestId('case-created').waitFor()
  check('switch-new-case',(await staff.getByTestId('case-created').innerText()).includes('O-2601'))
  current=admin
  const seeded=await refresh(admin)
  check('switch-case-visible',seeded.counts.orders===1&&seeded.counts.cases===1)
  await area(admin,'scope-RC-02').click()
  const held=await perform(admin,'pause','仅暂停退货工位接收新任务')
  check('switch-local-pause',held.paused.join()==='RC-02'&&(await area(admin,'scope-ST-03').innerText()).includes('未暂停'))
  await select(admin,'service','v2')
  await area(admin,'fault').selectOption('service')
  check('switch-failure-explained',await area(admin,'fault-note').isVisible())
  await select(admin,'service','v1')
  check('switch-failure-auto-reset',await area(admin,'fault').inputValue()==='none'&&await area(admin,'fault').isDisabled())
  await select(admin,'ST-03','v2')
  const test=await perform(admin,'plan','验证未复核的申请可以取消')
  check('switch-before-cancel',test.pending?.target['ST-03']==='v2'&&equal(test.active,original))
  const cancelled=await perform(admin,'cancel','取消演练申请，保留工位原限制')
  check('switch-after-cancel',!cancelled.pending&&equal(cancelled.active,original)&&cancelled.paused.join()==='RC-02')
  await select(admin,'service','v2')
  await select(admin,'ST-03','v2')
  await layout(admin,'selection')
  const candidate=await perform(admin,'plan','分批升级业务服务和发货工位，退货台继续使用原版本')
  check('switch-before-review',candidate.pending?.actor==='switch_admin'&&candidate.pending.kind==='upgrade'&&equal(candidate.active,original))
  check('switch-plan-checkpoint',!!candidate.pending.backup_id&&candidate.pending.digest.length===64)
  check('switch-mixed-target',candidate.pending.target.service==='v2'&&candidate.pending.target['ST-03']==='v2'&&candidate.pending.target['RC-02']==='v1')
  check('switch-self-hidden',await area(admin,'self').isVisible()&&!await area(admin,'apply').count())
  check('switch-halt-during-plan',await area(admin,'resume').isDisabled()&&(await area(admin,'intake').innerText()).includes('暂停接新单'))
  const self=await request(admin,'switch_admin','switch/actions',{action:'apply',revision:candidate.revision,id:candidate.pending.id,reason:'申请人不能自行执行'})
  check('switch-self-denied',self.status()===403&&(await self.json()).code==='SAME_OPERATOR')
  current=other
  const queued=await refresh(other)
  check('switch-review-shared',queued.pending.id===candidate.pending.id&&await area(other,'apply').isEnabled())
  await fill(other,'apply','已核对两台工位在途作业与预检结果')
  check('switch-review-readonly',!await area(other,'version-service').count()&&await area(other,'cancel').isDisabled())
  check('switch-review-target',(await area(other,'compare').innerText()).includes('保持不变'))
  await layout(other,'review')
  const switched=await action(other,'submit')
  check('switch-applied',switched.last?.status==='APPLIED'&&equal(switched.active,candidate.pending.target)&&!switched.pending)
  check('switch-before-preserved',equal(switched.previous,original)&&equal(switched.last.before,original))
  check('switch-after-verified',switched.last.before_digest===switched.last.after_digest&&switched.last.differences===0)
  check('switch-after-gates',switched.paused.join()==='RC-02'&&switched.counts.orders===1)
  check('switch-after-review',switched.last.reviewer==='switch_second'&&switched.last.actor==='switch_admin')
  check('switch-report-enabled',await area(other,'report').isEnabled())
  for(const key of parts)check('switch-after-'+key,(await area(other,'active-'+key).innerText())===switched.active[key])
  current=staff
  const [newOrder]=await Promise.all([staff.waitForResponse(r=>new URL(r.url()).pathname==='/v1/orders/events'),staff.getByTestId('case-seed').click()])
  check('switch-new-business',newOrder.ok())
  current=admin
  const newer=await refresh(admin)
  check('switch-new-order-visible',newer.counts.orders===2&&await area(admin,'rollback').isEnabled())
  const undo=await perform(admin,'rollback','保留升版后新增订单，切回上一兼容组合')
  check('switch-rollback-preserves-plan',undo.pending?.kind==='rollback'&&equal(undo.pending.target,original)&&equal(undo.active,switched.active))
  current=other
  await refresh(other)
  const previous=await perform(other,'apply','已核实回滚版本与新增业务记录')
  check('switch-rollback-applied',previous.last?.kind==='rollback'&&previous.last.status==='APPLIED'&&equal(previous.active,original))
  check('switch-new-order-survives',previous.last.differences===0&&previous.counts.orders===2&&previous.counts.cases===1)
  check('switch-manual-retained',previous.paused.join()==='RC-02')
  current=admin
  await refresh(admin)
  await area(admin,'scope-RC-02').click()
  const resumed=await perform(admin,'resume','核实后恢复退件接收')
  check('switch-manual-resumed',!resumed.paused.length)
  await select(admin,'service','v2')
  await area(admin,'fault').selectOption('service')
  const fail=await perform(admin,'plan','验证切换后运行检查失败时的自动回退')
  check('switch-simulation-explicit',fail.pending.fault==='service'&&await area(admin,'fault-note').isVisible())
  current=other
  await refresh(other)
  check('switch-review-failure-known',(await area(other,'fault-note').innerText()).includes('自动退回'))
  const fallback=await perform(other,'apply','确认演练业务服务验证失败，核对回退结果')
  const last=fallback.last
  check('switch-failed-candidate',last.status==='ROLLED_BACK'&&last.error==='PROBE_FAILED')
  check('switch-automatically-reverted',equal(fallback.active,original)&&!fallback.isolated&&!fallback.pending)
  check('switch-failure-displayed',(await area(other,'status').innerText()).includes('自动回退'))
  check('switch-failure-no-new-data-loss',last.before_digest===last.after_digest&&last.differences===0&&fallback.counts.orders===2)
  check('switch-trace-preserved',fallback.events.some(e=>e.action==='pause')&&fallback.events.some(e=>e.action==='cancel')&&fallback.events.some(e=>e.action==='rollback'))
  await layout(other,'fallback')
  const [file,data]=await Promise.all([other.waitForEvent('download'),action(other,'report')])
  const dest=path.join(root,'export.json')
  await file.saveAs(dest)
  const exported=JSON.parse(fs.readFileSync(dest,'utf8'))
  result.fingerprint=initialState.fingerprint
  check('switch-report-signature',exported.fingerprint===result.fingerprint&&!!exported.signature_b64&&!!exported.public_key_b64&&exported.sha256===data.sha256)
  check('switch-report-bound',exported.report.id===last.id&&exported.report.actor==='switch_admin'&&exported.report.reviewer==='switch_second'&&exported.report.status==='ROLLED_BACK')
  check('switch-report-no-secret',![password,initial,employee,code,'OUT-0081','IN-9016'].some(word=>JSON.stringify(exported).includes(word)))
  check('switch-no-uncaught-errors',!result.errors.length)
  check('switch-expected-conflicts',result.expected.length===2)
  check('switch-no-unexpected-http-errors',!result.http.length)
  result.passed=true
 }catch(e){
  if(current){
   console.error(clean((await current.locator('body').innerText().catch(()=>'')).slice(-950)))
   console.error(JSON.stringify({http:result.http,errors:result.errors}))
  }
  throw e
 }finally{
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
  await browser.close()
 }
}
run().catch(e=>{console.error(clean(e.stack));process.exitCode=1})
