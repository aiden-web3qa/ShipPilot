const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
;(async()=>{
 const group='identity',root=path.join(process.env.IDENTITY_REPORT||'artifacts/iam','browser',group)
 fs.mkdirSync(root,{recursive:true})
 const chrome=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(chrome)?{executablePath:chrome}:{})})
 const page=await browser.newPage({viewport:{width:1360,height:900},locale:'zh-CN',acceptDownloads:true})
 page.setDefaultTimeout(16000)
 const credentials={username:'site_admin',password:'Pilot-Console-Admin-637!'}
 const result={group,passed:false,simulated:true,notes:[],layouts:[],errors:[],http:[]}
 const redact=text=>[credentials.password,process.env.IAM_SETUP].filter(Boolean).reduce((s,t)=>s.replaceAll(t,'***'),String(text))
 const id=name=>page.getByTestId('iam-'+name)
 const shot=async name=>{
   await page.evaluate(()=>window.scrollTo(0,0))
   const secrets=page.locator('input[type="password"]')
   await page.screenshot({path:path.join(root,name+'.png'),fullPage:true,animations:'disabled',
     mask:await secrets.evaluateAll(fields=>fields.some(f=>!!f.value))?[secrets]:[]})
 }
 const check=(event,ok)=>{
   assert.ok(ok,event);assert.ok(!result.notes.includes(event),event)
   result.notes.push(event);console.log('PASS',event)
 }
 const layout=async name=>{
   for(const width of [1360,1024,768,360,320]){
     await page.setViewportSize({width,height:880})
     const overflow=await page.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)
     result.layouts.push({p:name,width,overflow})
     check('iam-layout-'+name+'-'+width,overflow<=1)
     if([1360,360].includes(width))await shot('iam-'+name+'-'+width)
   }
   await page.setViewportSize({width:1360,height:900})
 }
 page.on('pageerror',e=>result.errors.push(redact(e.message).slice(0,120)))
 page.on('response',r=>{if(r.status()>=400)result.http.push([r.status(),new URL(r.url()).pathname])})
 try{
   assert.ok(process.env.IAM_SETUP&&process.env.P1_URL,'local identity fixture required')
   await page.goto(process.env.P1_URL,{waitUntil:'domcontentloaded'})
   await id('bootstrap').waitFor()
   check('iam-setup-required',!await id('admin').count()&&(await id('login').getAttribute('data-flow'))==='setup')
   await layout('setup')
   await id('bootstrap').fill(process.env.IAM_SETUP)
   await id('username').fill(credentials.username)
   await id('display').fill('本仓账号管理员')
   await id('password').fill(credentials.password)
   await id('confirm').fill(credentials.password)
   await id('submit').click()
   await id('self').waitFor()
   check('iam-bootstrap-admin',!await id('bootstrap').count()&&!await page.locator('[data-desk]').count())
   await page.reload()
   await id('self').waitFor()
   check('iam-admin-survives-reload',await id('logout').isVisible())
   await page.locator('[data-panel="profile"]').click()
   await id('new').waitFor()
   check('iam-profile-linked',(await id('admin').innerText()).includes(credentials.username))
   await layout('profile')
   await page.locator('[data-panel="users"]').click()
   await id('self').waitFor()
   await require('./identity-admin.cjs')(page,check,shot,credentials,result.layouts)
   if(require('fs').existsSync('tests/identity-seats.cjs'))await require('./identity-seats.cjs')(page,check,shot,credentials)
   await id('logout').click()
   await id('username').waitFor()
   check('iam-logout-clears-shell',!await id('admin').count()&&(await id('login').getAttribute('data-flow'))==='login')
   await page.reload()
   await id('username').waitFor()
   check('iam-logout-survives-reload',!await id('admin').count()&&!await id('bootstrap').count())
   await layout('login')
   await id('username').fill(credentials.username)
   await id('password').fill(credentials.password)
   await id('submit').click()
   await id('find').waitFor()
   check('iam-returning-admin',await id('admin').isVisible())
   await id('logout').click()
   await id('username').waitFor()
   check('iam-no-uncaught-errors',!result.errors.length)
   check('iam-no-http-errors',!result.http.length)
   result.passed=true
 }catch(e){
   await shot('failed').catch(()=>{})
   console.error(redact(JSON.stringify({http:result.http,errors:result.errors})))
   console.error(redact((await page.locator('body').innerText()).slice(-650)))
   throw Error(redact(e.stack))
 }finally{
   fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
   await browser.close()
 }
})().catch(e=>{console.error(e);process.exitCode=1})
