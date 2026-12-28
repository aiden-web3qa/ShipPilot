// Browser rehearsal on the launcher's disposable installation, with separate users.
const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
const base=process.env.P1_URL,setup=process.env.IAM_SETUP
const root=path.join(process.env.TRIAL_REPORT||'artifacts/trial','browser','trial')
const result={group:'trial',fingerprint:'',simulated:true,passed:false,notes:[],layouts:[],http:[],expected:[],errors:[]}
const bootstrap='Trial-Store-New-275!',initial='Trial-Temp-552!',password='Trial-Person-903!'
const clean=value=>[setup,bootstrap,initial,password].filter(Boolean).reduce((s,t)=>s.replaceAll(t,'***'),String(value))
function check(name,value){
 assert.ok(value,name)
 assert.ok(!result.notes.includes(name),'repeated '+name)
 result.notes.push(name)
 console.log('PASS',name)
}
const id=(page,key)=>page.getByTestId('trial-'+key)
const iam=(page,key)=>page.getByTestId('iam-'+key)
const floor=(page,key)=>page.getByTestId('floor-'+key)
const nav=page=>page.locator('[data-panel="trial"]')
async function visit(browser,desk){
 const page=await browser.newPage({locale:'zh-CN',viewport:{width:1360,height:900}})
 page.setDefaultTimeout(45000)
 page.on('pageerror',e=>result.errors.push(clean(e.message).slice(0,120)))
 page.on('response',r=>{
  if(r.status()<400)return
  const tuple=[r.status(),new URL(r.url()).pathname]
  if(page.stale&&tuple[0]===409&&tuple[1]==='/trial/actions'){result.expected.push(tuple);page.stale=false}
  else result.http.push(tuple)
 })
 await page.goto(base+(desk?'?desk='+desk:''),{waitUntil:'domcontentloaded'})
 return page
}
async function create(browser,admin,username,role,display,desk){
 const response=await admin.context().request.post(new URL('identity/create',base).href,{
  headers:{'X-Workbench':'1','X-User':'trial_admin'},
  data:{username,display,roles:[role],password:initial,reason:'核对模拟班次职责',expires_at:null}
 })
 assert.ok(response.ok(),'user provisioning '+response.status())
 const page=await visit(browser,desk)
 await iam(page,'username').fill(username)
 await iam(page,'password').fill(initial)
 await iam(page,'submit').click()
 await iam(page,'new').waitFor()
 await iam(page,'password').fill(initial)
 await iam(page,'new').fill(password)
 await iam(page,'confirm').fill(password)
 await iam(page,'submit').click()
 await page.getByTestId('workbench').waitFor()
 if(desk!=='service'&&!await nav(page).isVisible())await page.locator('[data-desk="'+desk+'"]').click()
 return page
}
async function response(page,run,kind='state',status=200){
 if(status===409)page.stale=true
 const [res]=await Promise.all([
  page.waitForResponse(r=>new URL(r.url()).pathname==='/trial/'+kind),
  run()
 ])
 assert.equal(res.status(),status,'trial '+kind+' '+(res.ok()?'':clean((await res.text()).slice(0,120))))
 await page.locator('[data-testid="trial"][aria-busy="false"]').waitFor()
 return res.json()
}
const open=page=>response(page,()=>nav(page).click())
const refresh=page=>response(page,()=>id(page,'refresh').click())
async function prepare(page,op,reason){
 await id(page,op).click()
 await id(page,'reason').fill(reason)
 await id(page,'confirm').check()
}
const submit=(page,status=200)=>response(page,()=>id(page,'submit').click(),'actions',status)
async function perform(page,op,reason){
 await prepare(page,op,reason)
 return (await submit(page)).batches[0]
}
async function layout(page,p){
 for(const width of [1360,1024,768,360,320]){
  await page.setViewportSize({width,height:900})
  await page.evaluate(()=>window.scrollTo(0,0))
  const overflow=await page.evaluate(()=>Math.max(document.documentElement.scrollWidth-innerWidth,
   ...Array.from(document.querySelectorAll('[data-panel],[data-testid="trial"] button')).map(el=>el.scrollWidth-el.clientWidth)))
  result.layouts.push({width,p,overflow})
  check('trial-'+p+'-'+width,overflow<=1)
  if(width===1360||width===360){
   assert.equal(await page.locator('input[type=password]').count(),0)
   await page.screenshot({path:path.join(root,p+'-'+width+'.png'),animations:'disabled',fullPage:true})
  }
 }
 await page.setViewportSize({width:1360,height:900})
}
async function run(){
 assert.ok(setup&&base&&new URL(base).hostname==='127.0.0.1','isolated browser launcher required')
 fs.mkdirSync(root,{recursive:true})
 const exe=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(exe)?{executablePath:exe}:{})})
 let current
 try{
  const admin=current=await visit(browser)
  for(const [key,value] of Object.entries({bootstrap:setup,username:'trial_admin',display:'本机账号管理员',password:bootstrap,confirm:bootstrap}))await iam(admin,key).fill(value)
  await iam(admin,'submit').click()
  await iam(admin,'self').waitFor()
  check('trial-admin-separated',await nav(admin).count()===0)
  const support=current=await create(browser,admin,'trial_service','SERVICE','售后一班','service')
  await support.getByTestId('case-seed').click()
  await support.getByTestId('case-open').click()
  await support.getByTestId('case-created').waitFor()
  check('trial-service-intake',(await support.getByTestId('case-created').innerText()).includes('O-2601'))
  check('trial-service-no-entry',await nav(support).count()===0)
  const rejected=await support.context().request.get(new URL('trial/state',base).href,{headers:{'X-Workbench':'1','X-User':'trial_service'}})
  check('trial-service-no-roster',rejected.status()===403)
  const primary=current=await create(browser,admin,'trial_first','PACKER','白班打包员','shipping')
  const initialState=await open(primary)
  check('trial-worker-empty',!initialState.people.length&&!initialState.orders.length&&!initialState.batches.length)
  check('trial-worker-no-plan',!await id(primary,'new').count())
  const relief=current=await create(browser,admin,'trial_backup','PACKER','替班打包员','shipping')
  await open(relief)
  check('trial-standby-entry',(await nav(relief).innerText())==='我的班次')
  const peer=current=await create(browser,admin,'trial_peer','SUPERVISOR','复核主管','manage')
  await open(peer)
  const lead=current=await create(browser,admin,'trial_lead','SUPERVISOR','排班主管','manage')
  const view=await open(lead)
  check('trial-manager-entry',(await nav(lead).innerText())==='试点与班次')
  check('trial-local-only',view.simulated&&view.production_open===false&&view.field_signed===false)
  check('trial-original-ungated',!view.controlled.length&&!view.batches.length)
  check('trial-roster-scope',view.people.every(p=>!('password' in p)&&p.username!=='trial_admin')&&view.people.length===5)
  check('trial-store-orders',view.orders.length===1&&view.orders[0]==='O-2601')
  check('trial-key-visible',view.fingerprint?.length===64)
  result.fingerprint=view.fingerprint
  await id(lead,'new').click()
  check('trial-empty-invalid',await id(lead,'review').isDisabled())
  await id(lead,'station').selectOption('RC-02')
  check('trial-return-only',!await id(lead,'primary').locator('option[value="trial_first"]').count())
  await id(lead,'station').selectOption('ST-03')
  await id(lead,'primary').selectOption('trial_first')
  check('trial-backup-must-differ',await id(lead,'backup').locator('option[value="trial_first"]').evaluate(el=>el.disabled))
  await id(lead,'backup').selectOption('trial_backup')
  await lead.locator('[data-trial-worker="trial_service"]').check()
  await id(lead,'filter').fill('UNLISTED')
  check('trial-search-empty',await lead.locator('[data-trial-order]').count()===0)
  await id(lead,'filter').fill('2601')
  await lead.locator('[data-trial-order="O-2601"]').check()
  check('trial-order-chosen',(await id(lead,'selected').innerText())==='O-2601')
  await id(lead,'limit').fill('2')
  check('trial-limit-bounded',await id(lead,'review').isDisabled())
  await id(lead,'limit').fill('1')
  await id(lead,'reserve').fill('81')
  check('trial-reserve-bounded',await id(lead,'review').isDisabled())
  await id(lead,'reserve').fill('20')
  await id(lead,'minutes').fill('120')
  check('trial-capacity-warning',await id(lead,'insufficient').isVisible())
  await id(lead,'minutes').fill('10')
  check('trial-capacity-estimate',(await id(lead,'projection').innerText()).includes('9 件'))
  const end=await id(lead,'end').inputValue()
  await id(lead,'end').fill(await id(lead,'start').inputValue())
  check('trial-duration-bounded',await id(lead,'review').isDisabled())
  await id(lead,'end').fill(end)
  await layout(lead,'plan')
  await id(lead,'review').click()
  await id(lead,'reason').fill('核对')
  await id(lead,'confirm').check()
  check('trial-short-reason',await id(lead,'submit').isDisabled())
  check('trial-locked-plan',await id(lead,'primary').isDisabled())
  await id(lead,'back').click()
  await id(lead,'review').click()
  check('trial-clear-reason',!await id(lead,'confirm').isChecked()&&!await id(lead,'reason').inputValue())
  await id(lead,'reason').fill('仅限白班已导入的一笔试点订单')
  check('trial-consent-required',await id(lead,'submit').isDisabled())
  await id(lead,'confirm').check()
  const pending=(await submit(lead)).batches[0]
  check('trial-prepared',pending.status==='PENDING'&&pending.station==='ST-03'&&pending.limit===1)
  check('trial-beijing-window',new Date(pending.end).getTime()===Date.parse(end+':00+08:00'))
  check('trial-capacity-real',pending.metrics.pending===1&&pending.required===2&&pending.capacity>=pending.required)
  check('trial-primary-backup',pending.primary==='trial_first'&&pending.backup==='trial_backup')
  check('trial-independent-approval',!await id(lead,'approve').count()&&!!await id(lead,'cancel').count())
  current=peer
  const offered=(await refresh(peer)).batches[0]
  check('trial-approval-visible',offered.id===pending.id&&await id(peer,'approve').isEnabled())
  check('trial-approval-load',(await id(peer,'load').innerText()).includes('需处理 2 件'))
  check('trial-approval-whitelist',(await id(peer,'orders').innerText())==='O-2601')
  await prepare(peer,'approve','核对两名工位人员与本班人工余量')
  check('trial-persistent-warning',(await id(peer,'confirmation').innerText()).includes('持续受试点管控'))
  await layout(peer,'approval')
  const approved=await submit(peer)
  check('trial-approved',approved.batches[0].status==='APPROVED'&&approved.batches[0].reviewer==='trial_peer')
  check('trial-only-shipping',approved.controlled.join()==='ST-03'&&!approved.lanes['RC-02'].controlled)
  current=lead
  await prepare(lead,'cancel','使用旧页面尝试撤回申请')
  const stale=await submit(lead,409)
  check('trial-stale-blocked',stale.code==='TRIAL_STALE'&&await id(lead,'error').isVisible())
  check('trial-stale-reload',await id(lead,'cancel').isDisabled()&&await id(lead,'refresh').isEnabled())
  await refresh(lead)
  current=relief
  await refresh(relief)
  check('trial-no-early-takeover',!await id(relief,'takeover').count()&&!await id(relief,'checkin').count())
  current=primary
  const mine=await refresh(primary)
  check('trial-worker-privacy',!mine.people.length&&!mine.events.length&&!mine.batches[0].orders.length&&!mine.batches[0].reviewers.length)
  check('trial-worker-restricted',!await id(primary,'report').count()&&!await id(primary,'close').count()&&!await id(primary,'approve').count())
  check('trial-before-signin',!mine.lanes['ST-03'].allowed&&await id(primary,'checkin').isEnabled())
  const signed=await perform(primary,'checkin','确认本人到岗并核对发货台')
  check('trial-checked-in',signed.status==='ACTIVE'&&signed.operator==='trial_first')
  current=lead
  await refresh(lead)
  const stopped=await perform(lead,'pause','暂缓新单并核实当班人')
  check('trial-stop',stopped.status==='PAUSED'&&stopped.paused_by==='trial_lead')
  check('trial-no-self-resume',!await id(lead,'resume').count())
  current=primary
  await refresh(primary)
  await id(primary,'capture').click()
  await floor(primary,'trial').filter({hasText:'暂停'}).waitFor()
  check('trial-floor-paused',await floor(primary,'issue').isDisabled()&&await floor(primary,'start').isDisabled())
  await open(primary)
  current=peer
  await refresh(peer)
  const reopened=await perform(peer,'resume','复核暂缓原因已解除')
  check('trial-resume-same-shift',reopened.status==='ACTIVE'&&reopened.operator==='trial_first')
  current=lead
  await refresh(lead)
  const hand=await perform(lead,'handover','主班离岗前已核对工位')
  check('trial-requested-relief',hand.status==='HANDOVER'&&hand.used===0)
  current=relief
  const awaiting=await refresh(relief)
  check('trial-waiting-blocked',!awaiting.lanes['ST-03'].allowed&&await id(relief,'takeover').isEnabled())
  await prepare(relief,'takeover','核对实物和剩余批量后接班')
  assert.equal(await id(relief,'submit').innerText(),'确认接班')
  assert.ok((await id(relief,'lane').innerText()).includes('核对实物并确认接班'))
  await layout(relief,'shift')
  const active=await submit(relief)
  check('trial-relief-only',active.lanes['ST-03'].allowed&&active.batches[0].operator==='trial_backup')
  current=primary
  const former=await refresh(primary)
  check('trial-prior-operator-blocked',!former.lanes['ST-03'].allowed&&former.lanes['ST-03'].code==='TRIAL_ACTOR')
  current=relief
  await id(relief,'capture').click()
  await floor(relief,'issue').click()
  await floor(relief,'start').click()
  await floor(relief,'state').filter({hasText:'双路录制中'}).waitFor()
  check('trial-live-recording',await floor(relief,'match').isVisible())
  await floor(relief,'weigh').click()
  await floor(relief,'tare').click()
  await floor(relief,'seal').click()
  await floor(relief,'open-archive').click()
  await floor(relief,'upload').click()
  await floor(relief,'receipt').waitFor()
  check('trial-receipt-after-quota',await floor(relief,'receipt').isVisible())
  await relief.locator('[data-panel="capture"]').click()
  await floor(relief,'trial').filter({hasText:'名额已用完'}).waitFor()
  check('trial-no-overflow',await floor(relief,'start').isDisabled())
  current=lead
  const final=(await refresh(lead)).batches[0]
  check('trial-slot-charged',final.used===1&&final.remaining===0&&!final.busy)
  const closed=await perform(lead,'close','工位已签收，待办已安排交接')
  check('trial-closed',closed.status==='CLOSED'&&closed.operator==='trial_backup')
  check('trial-no-more-actions',closed.actions.join()==='report'&&!await id(lead,'pause').count())
  check('trial-event-trace',(await id(lead,'history').innerText()).includes('确认接班'))
  const prior=await refresh(lead)
  check('trial-history-retained',prior.batches[0].id===pending.id&&prior.batches[0].status==='CLOSED')
  check('trial-control-retained',prior.lanes['ST-03'].controlled&&!prior.lanes['ST-03'].allowed)
  await layout(lead,'closed')
  const [file,packet]=await Promise.all([lead.waitForEvent('download'),response(lead,()=>id(lead,'report').click(),'actions')])
  await file.saveAs(path.join(root,'export.json'))
  const saved=JSON.parse(fs.readFileSync(path.join(root,'export.json'),'utf8'))
  check('trial-download-bound',saved.report.batch.id===pending.id&&saved.report.batch.status==='CLOSED'&&saved.sha256===packet.sha256)
  check('trial-download-key',saved.report.format==='trial/1'&&saved.fingerprint===result.fingerprint&&!!saved.public_key&&!!saved.signature)
  check('trial-download-audit',saved.report.events.map(e=>e.action).join()==='create,approve,checkin,pause,resume,handover,takeover,close')
  check('trial-download-redacted',!saved.report.batch.orders&&saved.report.batch.orders_sha256?.length===64&&![initial,password,setup,'OUT-0081','O-2601'].some(k=>JSON.stringify(saved).includes(k)))
  check('trial-no-page-errors',!result.errors.length)
  check('trial-stale-only',result.expected.length===1)
  check('trial-no-http-errors',!result.http.length)
  result.passed=true
 }catch(err){
  if(current){
   console.error(clean((await current.locator('body').innerText().catch(()=>'' )).slice(-1000)))
   console.error(JSON.stringify({http:result.http,errors:result.errors}))
   if(await current.getByTestId('workbench').count())await current.screenshot({path:path.join(root,'failed.png'),fullPage:true})
  }
  throw err
 }finally{
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
  await browser.close()
 }
}
run().catch(e=>{console.error(clean(e.stack));process.exitCode=1})
