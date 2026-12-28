// Loopback TLS with only the fresh fixture's public key trusted.
const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const fs=require('node:fs'),path=require('node:path')
async function run(){
 const url=process.env.TRADE_URL,output=process.env.TRADE_REPORT
 assert.equal(new URL(url).hostname,'127.0.0.1')
 assert.equal(new URL(url).protocol,'https:')
 const team=JSON.parse(process.env.TRADE_USERS)
 const chrome=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,args:['--ignore-certificate-errors-spki-list='+process.env.TEST_PIN],...(fs.existsSync(chrome)?{executablePath:chrome}:{})})
 const page=await browser.newPage({locale:'zh-CN',viewport:{width:1360,height:920}})
 const notes=[],layouts=[],errors=[],http=[]
 const id=n=>page.getByTestId(n)
 const check=(k,b)=>{assert.ok(b,k);assert.ok(!notes.includes(k));notes.push(k);console.log('PASS',k)}
 const idle=()=>page.locator('[data-testid=hosting][aria-busy=false]').waitFor()
 page.setDefaultTimeout(20000)
 page.on('pageerror',e=>errors.push(e.name))
 page.on('response',r=>{if(r.status()>=400&&new URL(r.url()).pathname!=='/hosting/state')http.push([new URL(r.url()).pathname,r.status()])})
 async function login(key){
  const desk=key==='ops'?'manage':key
  const resp=await page.goto(url+'/?desk='+desk+'&panel='+(desk==='manage'?'hosting':'orders'),{waitUntil:'domcontentloaded'})
  check(key+'-tls',resp.headers()['strict-transport-security']==='max-age=15552000')
  check(key+'-policy',resp.headers()['content-security-policy'].includes("frame-ancestors 'none'"))
  await id('iam-username').fill(team[key].username)
  await id('iam-password').fill(team[key].password)
  await id('iam-submit').click()
  await id('iam-logout').waitFor()
  const cookies=await page.context().cookies()
  check(key+'-cookie',cookies.some(c=>c.secure&&c.httpOnly&&c.sameSite==='Strict'))
 }
 async function logout(){
  await id('iam-logout').click()
  await id('iam-login').waitFor()
 }
 const status=async backup=>page.evaluate(async post=>{
  const user=(await (await fetch('/identity/status')).json()).user
  const headers={'X-User':user?.username||'', 'X-Workbench':'1'}
  if(post)headers['Content-Type']='application/json'
  return (await fetch('/hosting/state',{method:post?'POST':'GET',headers,body:post?JSON.stringify({action:'backup'}):undefined})).status
 },backup)
 try{
  for(const key of ['manage','ops']){
   await login(key)
   await idle()
   const text=async id_=>id(id_).innerText()
   const panel=await text('qa-report')
   check(key+'-review',await text('qa-status')==='合成图未达标，需复核')
   check(key+'-excluded',panel.includes('未接真实硬件')&&panel.includes('售后责任'))
   check(key+'-model',panel.includes('6.3 Astra')&&panel.includes('极高推理'))
   check(key+'-totals',(await text('qa-meta')).includes('24 / 24 图')&&panel.includes('1920 tokens'))
   check(key+'-split',(await text('host-split')).includes('验收 6 次')&&(await text('host-split')).includes('岗位识别 2 次'))
   check(key+'-daily',(await text('host-daily')).trim()==='8 / 30')
   check(key+'-miss',(await text('qa-code')).includes('3 / 4')&&(await text('qa-code')).includes('未达标'))
   check(key+'-clean',(await text('qa-product')).includes('12 / 12'))
   check(key+'-sensitivity',(await text('qa-sensitivity')).includes('6 / 6'))
   check(key+'-negative',(await text('qa-specificity')).includes('6 / 6'))
   check(key+'-meta',panel.includes('回显 0 次')&&!panel.includes('local-fake'))
   await id('qa-errors').locator('summary').click()
   check(key+'-drilldown',(await text('qa-errors')).includes('Q01')&&(await text('qa-errors')).includes('单码逐位一致'))
   await id('qa-version').locator('summary').click()
   check(key+'-digest',(await text('qa-version')).match(/[0-9a-f]{64}/g)?.length===2)
   check(key+'-readonly',await id('qa-report').locator('input,select,button,form').count()===0)
   for(const width of [1360,1024,768,360,320]){
    await page.setViewportSize({width,height:920})
    const overflow=await page.evaluate(()=>Math.max(document.documentElement.scrollWidth-innerWidth,...[...document.querySelectorAll('.recognition,.qa-metrics,.qa-metrics article,details')].filter(e=>e.clientWidth).map(e=>e.scrollWidth-e.clientWidth)))
    layouts.push({name:key,width,overflow})
    if(width===1360||width===360)await id('qa-report').screenshot({path:path.join(output,key+'-'+width+'.png'),animations:'disabled'})
    check(key+'-'+width,overflow<=1&&await id('qa-report').isVisible())
   }
   await page.setViewportSize({width:1360,height:920})
   await id('host-refresh').click()
   await idle()
   check(key+'-read-only-refresh',(await text('host-daily')).trim()==='8 / 30')
   await logout()
  }
  await login('risk')
  check('risk-hidden',await page.locator('[data-panel=hosting]').count()===0)
  check('risk-denied',await status(false)===403)
  check('risk-write',await status(true)===403)
  await logout()
  check('anonymous-denied',[401,403].includes(await status(false)))
  assert.deepEqual(errors,[])
  assert.deepEqual(http,[])
  fs.writeFileSync(path.join(output,'checks.json'),JSON.stringify({passed:true,provider:'stub',simulated:true,notes,layouts,errors,http},null,2))
 }catch(e){
  console.error('diagnostic',errors,http,(await page.locator('[role=alert]').allTextContents()).slice(-2))
  await page.screenshot({path:path.join(output,'error.png'),mask:[page.locator('input')],fullPage:true})
  throw e
 }finally{await browser.close()}
}
run().catch(e=>{console.error(e);process.exitCode=1})
