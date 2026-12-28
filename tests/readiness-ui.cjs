// Rehearse intake on the isolated launcher using the same authenticated browser throughout.
const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
const base=process.env.P1_URL,code=process.env.IAM_SETUP
const root=path.join(process.env.READINESS_REPORT||'artifacts/readiness','browser')
const result={group:'readiness',simulated:true,passed:false,notes:[],layouts:[],http:[],errors:[]}
const password='Test-Manager-442!',initial='Test-Intake-578!',newPass='Temporary-Desk-445!'
const clean=v=>[code,password,initial,newPass].filter(Boolean).reduce((s,t)=>s.replaceAll(t,'***'),String(v))
function check(name,ok){
 assert.ok(ok,name)
 assert.ok(!result.notes.includes(name),'duplicate '+name)
 result.notes.push(name)
 console.log('PASS',name)
}
async function run(){
 assert.ok(code&&base&&new URL(base).hostname==='127.0.0.1','temporary store required')
 fs.mkdirSync(root,{recursive:true})
 const exe=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(exe)?{executablePath:exe}:{})})
 try{
  const page=await browser.newPage({locale:'zh-CN',viewport:{width:1360,height:900}})
  page.setDefaultTimeout(50000)
  page.on('pageerror',e=>result.errors.push(clean(e.message).slice(0,150)))
  result.expected=[]
  page.on('response',r=>{
   if(r.status()<400)return
   const pair=[r.status(),new URL(r.url()).pathname]
   if(r.status()===401&&pair[1]==='/identity/me'&&r.headers()['x-test-delay']==='previous-login')result.expected.push(pair)
   else result.http.push(pair)
  })
  const id=s=>page.getByTestId(s),iam=s=>id('iam-'+s),panel=s=>page.locator('[data-panel="'+s+'"]')
  const order=page.getByLabel('原订单号'),tracking=page.getByLabel('退件号',{exact:true})
  const waitOpen=async()=>page.locator('[data-testid=case-open]:enabled').waitFor()
  const logout=async()=>{await iam('logout').click();await iam('username').waitFor()}
  const sign=async username=>{
   await iam('username').fill(username)
   await iam('password').fill(initial)
   await iam('submit').click()
   await iam('new').waitFor()
   await iam('password').fill(initial)
   await iam('new').fill(newPass)
   await iam('confirm').fill(newPass)
   await iam('submit').click()
   await page.locator('[data-testid=case-seed]:enabled').waitFor()
  }
  await page.goto(base,{waitUntil:'domcontentloaded'})
  for(const [name,value] of Object.entries({bootstrap:code,username:'check_admin',display:'模拟管理员',password,confirm:password}))await iam(name).fill(value)
  await iam('submit').click()
  await iam('self').waitFor()
  for(const [username,role] of [['check_first','SERVICE'],['check_second','SERVICE'],['check_risk','RISK'],['check_lead','SUPERVISOR']]){
   const created=await page.context().request.post(new URL('/identity/create',base).href,{
    headers:{'X-Workbench':'1','X-User':'check_admin'},
    data:{username,display:username,roles:[role],password:initial,expires_at:null,reason:'售后切换订单及提交恢复演练'}
   })
   assert.ok(created.ok(),'setup '+username)
  }
  await logout()
  await sign('check_first')
  await id('case-seed').click()
  await waitOpen()
  check('intake-first-demo',await order.inputValue()==='O-2601'&&await tracking.inputValue()==='IN-9016')
  await id('case-seed').click()
  await page.locator('select option').filter({hasText:/^O-[A-Z0-9]{8}$/}).waitFor({state:'attached'})
  const second=await order.inputValue()
  check('intake-new-order-tracking',second!=='O-2601'&&await tracking.inputValue()==='IN-'+second.slice(2))
  await tracking.fill('IN-CHECK-SECOND')
  await order.selectOption('O-2601')
  check('intake-no-tracking-carryover',await tracking.inputValue()===''&&await id('case-open').isDisabled())
  const layout=async p=>{
   for(const width of [1360,768,360,320]){
    await page.setViewportSize({width,height:900})
    const overflow=await page.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)
    result.layouts.push({p,width,overflow})
    check('intake-'+p+'-'+width,overflow<=1)
    if(width===1360||width===360){
     assert.equal(await page.locator('input[type=password]').count(),0)
     await page.screenshot({path:path.join(root,p+'-'+width+'.png'),animations:'disabled',fullPage:true})
    }
   }
   await page.setViewportSize({width:1360,height:900})
  }
  const headers={'X-Workbench':'1','X-User':'check_first'}
  const inspect=async endpoint=>{
   const r=await page.context().request.get(new URL(endpoint,base).href,{headers})
   assert.ok(r.ok(),'inspect '+endpoint)
   return r.json()
  }
  const cases=()=>inspect('/workbench/cases')
  const sample=(await inspect('/lab/state')).sample
  const multi='O-MULTI-DEMO'
  Object.assign(sample,{order_id:multi,event_id:require('node:crypto').randomUUID(),external_order_no:'EXT-MULTI-DEMO'})
  Object.assign(sample.packages[0],{package_id:'P-MULTI-DEMO',tracking_no:'OUT-MULTI-DEMO'})
  Object.assign(sample.packages[0].lines[0],{package_line_id:'L-MULTI-DEMO',quantity:3})
  const added=await page.context().request.post(new URL('/v1/orders/events',base).href,{
   headers:{...headers,'Idempotency-Key':require('node:crypto').randomUUID()},data:sample
  })
  assert.ok(added.ok(),'multi-quantity order')
  await page.getByRole('button',{name:'刷新余量'}).click()
  await page.locator('option').filter({hasText:multi}).waitFor({state:'attached'})
  await order.selectOption(multi)
  await tracking.fill('IN-READINESS-ONE')
  await waitOpen()
  const sent=[]
  page.on('request',r=>{
   if(new URL(r.url()).pathname==='/v1/returns'&&r.method()==='POST')
    sent.push({key:r.headers()['idempotency-key'],body:r.postData()})
  })
  const drop=async(after)=>{
   await page.route('**/v1/returns',async route=>{
    if(after){
     const committed=await route.fetch()
     assert.ok(committed.ok(),'commit before response loss')
     await committed.dispose()
    }
    await route.abort('failed')
   },{times:1})
   await id('case-open').click()
   await page.locator('[data-testid=case-recover]:enabled').waitFor()
   return JSON.parse(sent.at(-1).body).return_id
  }
  const first=await drop(true)
  check('intake-post-committed',(await cases()).rows.filter(r=>r.return_id===first&&r.order_id===multi).length===1)
  check('intake-uncertain-locked',(await page.locator('.intake [role=alert]').innerText()).includes('连接中断')&&await order.isDisabled()&&await tracking.isDisabled()&&await id('case-open').isDisabled())
  await panel('docket').click()
  await id('case-row').filter({hasText:first}).waitFor()
  await panel('intake').click()
  await page.locator('[data-testid=case-recover]:enabled').waitFor()
  check('intake-pending-restored',await order.inputValue()===multi&&(await id('case-recover').innerText()).includes(first))
  check('intake-original-fields',await tracking.inputValue()==='IN-READINESS-ONE'&&await order.isDisabled())
  await layout('pending')
  await id('case-recover').click()
  await id('case-created').filter({hasText:first}).waitFor()
  check('intake-ack-lost-no-second-post',sent.length===1)
  check('intake-accepted-blocks-duplicate',!await id('case-open').count()&&await id('case-another').isVisible())
  await layout('accepted')
  await id('case-another').click()
  check('intake-explicit-new',await tracking.inputValue()===''&&await id('case-open').isDisabled()&&!await id('case-created').count())
  await tracking.fill('IN-READINESS-TWO')
  const retry=await drop(false)
  check('intake-dropped-before-commit',retry!==first&&!(await cases()).rows.some(r=>r.return_id===retry))
  await id('case-recover').click()
  await id('case-created').filter({hasText:retry}).waitFor()
  check('intake-retry-same-key',sent.length===3&&!!sent[1].key&&sent[1].key===sent[2].key&&sent[1].key!==sent[0].key)
  check('intake-retry-same-body',sent[1].body===sent[2].body)
  const actual=await cases()
  check('intake-only-two-cases',actual.rows.length===2&&[first,retry].every(rid=>actual.rows.some(r=>r.return_id===rid&&r.order_id===multi)))
  check('intake-exact-reservation',actual.lines.some(l=>l.order_id===multi&&l.reserved===2&&l.available===1))
  await page.getByRole('button',{name:'查看此案'}).click()
  await id('case-selected').filter({hasText:retry}).waitFor()
  check('intake-open-matching-case',await id('case-selected').innerText()===retry)
  await panel('intake').click()
  await id('case-created').filter({hasText:retry}).waitFor()
  check('intake-revisit-guard',await order.inputValue()===multi&&!await id('case-open').count())
  await id('case-another').click()
  await tracking.fill('IN-READINESS-THREE')
  const declined=await drop(false)
  check('intake-private-pending',!page.url().includes(declined)&&!await page.evaluate(id=>[localStorage,sessionStorage].some(s=>JSON.stringify(s).includes(id)),declined))
  let hold,release
  const held=new Promise(resolve=>{hold=resolve})
  const signedIn=new Promise(resolve=>{release=resolve})
  await page.route('**/identity/me',async route=>{
   hold()
   await signedIn
   await route.fulfill({status:401,headers:{'x-test-delay':'previous-login'},json:{code:'LOGIN_REQUIRED'}})
  },{times:1})
  await held
  await logout()
  await sign('check_second')
  const delayed=page.waitForResponse(r=>r.headers()['x-test-delay']==='previous-login')
  release()
  await (await delayed).finished()
  await page.getByRole('button',{name:'刷新余量'}).click()
  await waitOpen()
  check('intake-old-session-ignored',result.expected.length===1&&!await iam('username').count())
  check('intake-distinct-login',!await id('case-recover').count()&&!await id('case-created').count()&&!await page.getByText(declined).count())
  check('intake-no-prior-fields',await order.inputValue()!==multi&&await tracking.inputValue()!=='IN-READINESS-THREE')
  await require('./readiness-review.cjs')({page,base,check,initial,newPass,logout,first,multi})
  check('intake-no-http-errors',result.http.length===0)
  check('intake-no-script-errors',result.errors.length===0)
  result.passed=true
 }finally{
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
  await browser.close()
 }
}
run().catch(e=>{console.error(clean(e.stack));process.exitCode=1})
