// H09 browser rehearsal. Uses four real local accounts against the launcher's disposable store.
const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
const base=process.env.P1_URL,code=process.env.IAM_SETUP
const root=path.join(process.env.FAULT_REPORT||'artifacts/fault','browser','fault')
const result={group:'fault',fingerprint:'',simulated:true,passed:false,notes:[],layouts:[],http:[],expected:[],errors:[]}
const password='Fault-Admin-Temp-165!',initial='Fault-Setup-212!',newPass='Ops-Rehearsal-446!'
const clean=value=>[password,initial,newPass,code].filter(Boolean).reduce((s,t)=>s.replaceAll(t,'***'),String(value))
const components=['queue','model','graph','stamp']
const all=parts=>parts.join()===components.join()
const id=(p,name)=>p.getByTestId('fault-'+name)
const iam=(p,name)=>p.getByTestId('iam-'+name)
const nav=p=>p.locator('[data-panel="fault"]')
function check(name,ok){
 assert.ok(ok,name)
 assert.ok(!result.notes.includes(name),'duplicate '+name)
 result.notes.push(name)
 console.log('PASS',name)
}
async function visit(browser){
 const page=await browser.newPage({locale:'zh-CN',viewport:{width:1360,height:900}})
 page.setDefaultTimeout(90000)
 page.on('pageerror',e=>result.errors.push(clean(e.message).slice(0,150)))
 page.on('response',r=>{
  if(r.status()<400)return
  const pair=[r.status(),new URL(r.url()).pathname]
  if(page.stale&&pair[0]===409&&pair[1]==='/fault/actions'){
   page.stale=false
   result.expected.push(pair)
  }else result.http.push(pair)
 })
 await page.goto(base,{waitUntil:'domcontentloaded'})
 return page
}
async function send(page,username,endpoint,data){
 const url=new URL(endpoint,base).href
 const opts={headers:{'X-Workbench':'1','X-User':username},data,timeout:120000}
 return data?page.context().request.post(url,opts):page.context().request.get(url,opts)
}
async function user(browser,admin,username,role,display){
 const created=await send(admin,'fault_admin','identity/create',{
   username,display,roles:[role],password:initial,expires_at:null,reason:'核对故障隔离与人工处理职责'
 })
 assert.ok(created.ok(),'temporary user setup')
 const page=await visit(browser)
 await iam(page,'username').fill(username)
 await iam(page,'password').fill(initial)
 await iam(page,'submit').click()
 await iam(page,'new').waitFor()
 await iam(page,'password').fill(initial)
 await iam(page,'new').fill(newPass)
 await iam(page,'confirm').fill(newPass)
 await iam(page,'submit').click()
 if(role==='ADMIN')await nav(page).waitFor()
 else await page.getByTestId('workbench').waitFor()
 return page
}
async function click(page,trigger,kind='state',status=200){
 if(status===409)page.stale=true
 const [response]=await Promise.all([
   page.waitForResponse(r=>new URL(r.url()).pathname==='/fault/'+kind,{timeout:180000}),
   trigger()
 ])
 assert.equal(response.status(),status,'fault '+kind+' '+response.status()+' '+(response.ok()?'':clean((await response.text()).slice(0,100))))
 await page.locator('[data-testid="fault"][aria-busy="false"]').waitFor()
 return response.json()
}
const open=p=>click(p,()=>nav(p).click())
const refresh=p=>click(p,()=>id(p,'refresh').click())
const submit=(p,status=200)=>click(p,()=>id(p,'submit').click(),'actions',status)
async function prepare(p,op,reason){
 await id(p,op).click()
 await id(p,'reason').fill(reason)
 await id(p,'confirm').check()
}
async function act(p,op,reason){
 await prepare(p,op,reason)
 return submit(p)
}
async function assist(page,action){
 const state=await send(page,'fault_admin','switch/state')
 assert.ok(state.ok(),'switch state')
 const updated=await send(page,'fault_admin','switch/actions',{
   action,revision:(await state.json()).revision,scope:'assist',reason:'核对辅助分析暂停与恢复的独立限制'
 })
 assert.ok(updated.ok(),'switch '+action)
}
async function layout(page,p){
 for(const width of [1360,1024,768,360,320]){
  await page.setViewportSize({width,height:900})
  await page.evaluate(()=>window.scrollTo(0,0))
  const overflow=await page.evaluate(()=>Math.max(document.documentElement.scrollWidth-innerWidth,
   ...Array.from(document.querySelectorAll('[data-panel],[data-testid="fault"] button')).map(el=>el.scrollWidth-el.clientWidth)))
  result.layouts.push({width,p,overflow})
  const labels=await page.locator('[data-testid^="fault-card-"] .tag:visible').allInnerTexts()
  check('fault-'+p+'-'+width,overflow<=1&&labels.length===4&&labels.every(v=>v===(p==='review'?'已隔离':'未隔离'))&&await id(page,'count').isVisible())
  if(width===1360||width===360){
   assert.equal(await page.locator('input[type=password]').count(),0)
   await page.screenshot({path:path.join(root,p+'-'+width+'.png'),animations:'disabled',fullPage:true})
  }
 }
 await page.setViewportSize({width:1360,height:900})
}
async function run(){
 assert.ok(code&&base&&new URL(base).hostname==='127.0.0.1','isolated local launcher required')
 fs.mkdirSync(root,{recursive:true})
 const exe=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(exe)?{executablePath:exe}:{})})
 let current
 try{
  const admin=current=await visit(browser)
  for(const [name,value] of Object.entries({bootstrap:code,username:'fault_admin',display:'值班管理员',password,confirm:password}))await iam(admin,name).fill(value)
  await iam(admin,'submit').click()
  await iam(admin,'self').waitFor()
  check('fault-management-entry',(await nav(admin).innerText())==='故障与恢复')
  const peer=current=await user(browser,admin,'fault_peer','ADMIN','复核管理员')
  check('fault-peer-entry',await nav(peer).isVisible())
  const service=current=await user(browser,admin,'fault_service','SERVICE','售后经办人')
  check('fault-no-service-admin',!await nav(service).count())
  const denied=await send(service,'fault_service','fault/state')
  check('fault-roster-denied',denied.status()===403&&(await denied.json()).code==='ACCOUNT_DENIED')
  for(const op of ['isolate','probe','recover','cancel','report']){
   const response=await send(service,'fault_service','fault/actions',{action:op,revision:0})
   check('fault-'+op+'-denied',response.status()===403&&(await response.json()).code==='ACCOUNT_DENIED')
  }
  await service.getByTestId('case-seed').click()
  await service.getByTestId('case-open').click()
  await service.getByTestId('case-created').waitFor()
  check('fault-registered-before-stop',(await service.getByTestId('case-created').innerText()).includes('O-2601'))
  check('fault-banner-clear',!await id(service,'banner').count())
  current=admin
  const initialState=await open(admin)
  check('fault-simulation-only',initialState.simulated&&initialState.production_open===false&&initialState.field_signed===false)
  check('fault-initial-clear',!initialState.isolated.length&&!initialState.alerts.length&&!initialState.pending&&!initialState.blockers.length)
  check('fault-visible-workload',initialState.metrics.available&&initialState.metrics.waiting===1&&await id(admin,'metrics').isVisible())
  check('fault-visible-pin',initialState.fingerprint.length===64&&await id(admin,'pin').textContent()===initialState.fingerprint)
  result.fingerprint=initialState.fingerprint
  check('fault-empty-action-locked',await id(admin,'isolate').isDisabled())
  check('fault-no-false-recovery',await id(admin,'mode-probe').isDisabled())
  check('fault-no-empty-export',await id(admin,'report').isDisabled())
  await layout(admin,'overview')
  await open(peer)
  await id(peer,'select-queue').check()
  await prepare(peer,'isolate','旧页面隔离申请需拦截')
  await id(admin,'select-model').check()
  await id(admin,'select-graph').check()
  await id(admin,'isolate').click()
  check('fault-selective-scope',(await id(admin,'scope').innerText())==='图像模型、新版关系查询')
  await id(admin,'reason').fill('测试')
  await id(admin,'confirm').check()
  check('fault-incomplete-reason',await id(admin,'submit').isDisabled())
  check('fault-frozen-selection',await id(admin,'all').isDisabled()&&await id(admin,'select-queue').isDisabled())
  await id(admin,'back').click()
  await id(admin,'all').click()
  check('fault-select-all',(await admin.locator('[data-testid^="fault-select-"]:checked').count())===4)
  await id(admin,'all').click()
  check('fault-clear-all',await id(admin,'isolate').isDisabled())
  await id(admin,'all').click()
  await id(admin,'isolate').click()
  check('fault-reset-approval',!(await id(admin,'confirm').isChecked())&&!(await id(admin,'reason').inputValue()))
  await id(admin,'reason').fill('联动演练，暂停派发并转人工复核')
  check('fault-explicit-confirmation',await id(admin,'submit').isDisabled())
  await id(admin,'confirm').check()
  await layout(admin,'isolate')
  const stopped=await submit(admin)
  check('fault-stopped-all',all(stopped.isolated)&&stopped.alerts.length===4&&stopped.revision>initialState.revision)
  check('fault-alert-routing',stopped.alerts.every(a=>a.actor==='fault_admin'&&!a.automatic&&a.at)&&await id(admin,'alert-model').isVisible())
  check('fault-recovery-opt-in',await id(admin,'mode-isolate').isDisabled()&&await id(admin,'probe').isDisabled())
  current=peer
  const stale=await submit(peer,409)
  check('fault-stale-denied',stale.code==='FAULT_STALE'&&await id(peer,'error').isVisible())
  check('fault-stale-guard',await id(peer,'select-queue').isDisabled()&&await id(peer,'refresh').isEnabled())
  const resynced=await refresh(peer)
  check('fault-sync',resynced.revision===stopped.revision&&resynced.events.length===1)
  current=service
  const summary=await send(service,'fault_service','fault/status')
  const status=await summary.json()
  check('fault-summary-private',summary.ok()&&all(status.isolated)&&!('events' in status)&&!('alerts' in status)&&!('fingerprint' in status)&&!('pending' in status))
  await service.reload()
  await id(service,'banner').waitFor()
  const message=await id(service,'banner').innerText()
  check('fault-service-alert',message.includes('分析队列')&&message.includes('原签收凭证')&&message.includes('原始记录')&&!message.includes('fault_admin'))
  await id(service,'manual').click()
  await service.getByTestId('case-selected').waitFor()
  const rid=await service.getByTestId('case-selected').innerText()
  check('fault-service-retained',!!rid&&await service.getByTestId('case-submit').isDisabled())
  await service.getByTestId('case-action').selectOption('REQUEST_INFO')
  await service.getByTestId('case-reason').fill('人工核实后请补充退件外箱照片')
  const [review]=await Promise.all([service.waitForResponse(r=>new URL(r.url()).pathname.endsWith('/reviews')),service.getByTestId('case-submit').click()])
  check('fault-manual-submission',review.ok())
  await service.getByTestId('case-saved').waitFor()
  check('fault-manual-saved',(await service.getByTestId('case-saved').innerText()).includes('已记录'))
  const risk=current=await user(browser,admin,'fault_risk','RISK','风控经办人')
  await id(risk,'banner').waitFor()
  check('fault-no-risk-admin',!await nav(risk).count())
  check('fault-risk-guidance',(await id(risk,'banner').innerText()).includes('风险复核'))
  check('fault-risk-case',await risk.getByTestId('case-selected').innerText()===rid)
  const [relations]=await Promise.all([
   risk.waitForResponse(r=>new URL(r.url()).pathname.endsWith('/assist/graph')),
   risk.locator('[data-panel="assist"]').click()
  ])
  const graph=risk.getByTestId('graph')
  await graph.getByText('同址申请账号',{exact:false}).first().waitFor()
  check('fault-risk-fallback-graph',relations.ok()&&(await relations.json()).provider==='networkx'&&(await graph.innerText()).includes('快照 v'))
  await risk.locator('[data-panel="triage"]').click()
  current=admin
  await assist(admin,'pause')
  const paused=await refresh(admin)
  check('fault-switch-blocker',paused.blockers.includes('FAULT_ASSIST')&&(await id(admin,'blockers').innerText()).includes('升级与回滚'))
  await id(admin,'select-stamp').check()
  check('fault-stamp-independent',await id(admin,'probe').isEnabled())
  await id(admin,'select-model').check()
  check('fault-model-interlock',await id(admin,'probe').isDisabled())
  await id(admin,'select-model').uncheck()
  const first=await act(admin,'probe','单独核实本机模拟签时服务')
  check('fault-limited-probe',first.pending?.components.join()==='stamp'&&first.last?.checks.stamp)
  check('fault-no-self-recover',await id(admin,'self').isVisible()&&!await id(admin,'recover').count())
  const cancelled=await act(admin,'cancel','保留隔离，待其他组件合并核查')
  check('fault-cancel-retains-stop',!cancelled.pending&&all(cancelled.isolated)&&cancelled.events[0].action==='cancel')
  await assist(admin,'resume')
  const ready=await refresh(admin)
  check('fault-switch-independent',!ready.blockers.length&&all(ready.isolated))
  await id(admin,'all').click()
  const requested=await act(admin,'probe','核对积压、人工补证和组件运行结果')
  check('fault-inspection',requested.last?.ok&&components.every(k=>requested.last.checks[k]===true))
  check('fault-stop-until-approval',all(requested.isolated)&&requested.pending.actor==='fault_admin')
  check('fault-window',Date.parse(requested.pending.expires)-Date.parse(requested.pending.at)===600000)
  current=peer
  const waiting=await refresh(peer)
  check('fault-review-scope',waiting.pending.id===requested.pending.id&&all(waiting.pending.components))
  check('fault-review-access',await id(peer,'recover').isEnabled()&&await id(peer,'mode-probe').isDisabled())
  await prepare(peer,'recover','复核人工处理记录与探测结果，逐项恢复')
  check('fault-review-locked',await id(peer,'cancel').isDisabled()&&await id(peer,'refresh').isDisabled())
  await layout(peer,'review')
  const done=await submit(peer)
  check('fault-restored-all',!done.isolated.length&&!done.alerts.length&&!done.pending&&done.last.ok)
  check('fault-reviewer-confirmed',done.events[0].actor==='fault_peer'&&done.events[0].action==='recover')
  check('fault-history',done.events.map(e=>e.action).join()==='recover,probe,cancel,probe,isolate')
  check('fault-review-finished',await id(peer,'mode-probe').isDisabled()&&!await id(peer,'pending').count())
  const [updated]=await Promise.all([service.waitForResponse(r=>new URL(r.url()).pathname==='/fault/status'),service.reload()])
  await service.getByTestId('case-selected').waitFor()
  check('fault-service-restored',updated.ok()&&!(await updated.json()).isolated.length&&!await id(service,'banner').count())
  const request=await send(service,'fault_service','workbench/cases/'+encodeURIComponent(rid))
  const detail=await request.json()
  check('fault-action-once',request.ok()&&detail.actions.filter(a=>a.action==='REQUEST_INFO').length===1)
  const record=await refresh(peer)
  check('fault-restored-history',record.revision===done.revision&&record.events.length===done.events.length&&await id(peer,'history').isVisible())
  await layout(peer,'restored')
  const [file,packet]=await Promise.all([peer.waitForEvent('download'),click(peer,()=>id(peer,'report').click(),'actions')])
  await file.saveAs(path.join(root,'export.json'))
  const saved=JSON.parse(fs.readFileSync(path.join(root,'export.json'),'utf8'))
  check('fault-export-bound',saved.report.format==='fault/1'&&saved.report.revision===done.revision&&saved.sha256===packet.sha256)
  check('fault-export-signed',saved.fingerprint===result.fingerprint&&!!saved.signature&&!!saved.public_key)
  check('fault-export-scope',!saved.report.isolated.length&&saved.report.simulated===true&&saved.report.production_open===false&&saved.report.field_signed===false)
  check('fault-export-trace',saved.report.events.map(e=>e.action).join()==='isolate,probe,cancel,probe,recover')
  check('fault-export-private',![code,initial,password,newPass,rid,'O-2601','IN-9016'].some(v=>JSON.stringify(saved).includes(v)))
  await require('./fault-stamp.cjs')({browser,admin,user,check})
  check('fault-no-page-errors',result.errors.length===0)
  check('fault-no-unexpected-http',result.http.length===0)
  check('fault-conflict-only',result.expected.length===1)
  result.passed=true
 }catch(e){
  if(current){
   console.error(clean((await current.locator('body').innerText().catch(()=>'')).slice(-1250)))
   console.error(JSON.stringify({http:result.http,errors:result.errors}))
   if(!await current.locator('input[type=password]').count())await current.screenshot({path:path.join(root,'failed.png'),fullPage:true})
  }
  throw e
 }finally{
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
  await browser.close()
 }
}
run().catch(e=>{console.error(clean(e.stack));process.exitCode=1})
