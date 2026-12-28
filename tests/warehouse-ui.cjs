const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
;(async()=>{
 const group=process.argv[2]
 assert.ok(['floor','cases','control','login'].includes(group))
 const root=path.join(process.env.WAREHOUSE_REPORT||'artifacts/warehouse','browser',group)
 fs.mkdirSync(root,{recursive:true})
 const chrome=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(chrome)?{executablePath:chrome}:{})})
 const page=await browser.newPage({viewport:{width:1360,height:900},locale:'zh-CN',acceptDownloads:true})
 page.setDefaultTimeout(32000)
 const result={group,passed:false,simulated:true,notes:[],layouts:[],errors:[],http:[]}
 const shot=async name=>{await page.evaluate(()=>window.scrollTo(0,0));await page.screenshot({path:path.join(root,name+'.png'),fullPage:true,animations:'disabled'})}
 const check=(event,ok)=>{
   assert.ok(ok,event)
   assert.ok(!result.notes.includes(event),event)
   result.notes.push(event);console.log('PASS',event)
 }
 page.on('pageerror',e=>result.errors.push(e.message.slice(0,120)))
 page.on('response',r=>{if(r.status()>=400)result.http.push([r.status(),new URL(r.url()).pathname])})
 const desk=d=>page.locator('[data-desk="'+d+'"]').click()
 const panel=p=>page.locator('[data-panel="'+p+'"]').click()
 const id=k=>page.getByTestId(k)
 try{
  await page.goto(process.env.P1_URL,{waitUntil:'domcontentloaded'})
  if(group!=='login')await id('floor-capture').waitFor()
  await require('./warehouse-'+group+'.cjs')(page,check,shot,result)
  check(group+'-no-uncaught-errors',!result.errors.length)
  check(group+'-no-http-errors',!result.http.length)
  result.passed=true
 }catch(e){
   await shot('failed').catch(()=>{})
   console.error(JSON.stringify({http:result.http,errors:result.errors}))
   if(group!=='login')console.error((await page.locator('body').innerText()).slice(-850))
   throw e
 }finally{
   fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
   await browser.close()
 }
})().catch(e=>{console.error(e);process.exitCode=1})
