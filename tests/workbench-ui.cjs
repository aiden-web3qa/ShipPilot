const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
;(async()=>{
 const group=process.argv[2]
 assert.ok(['floor','cases','manage','layout','handoff'].includes(group))
 const root=path.join(process.env.WORKBENCH_REPORT||'artifacts/workbench','browser',group)
 fs.mkdirSync(root,{recursive:true})
 const chrome=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(chrome)?{executablePath:chrome}:{})})
 const page=await browser.newPage({viewport:{width:1360,height:900},locale:'zh-CN',acceptDownloads:true})
 page.setDefaultTimeout(16000)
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
  await id('floor-capture').waitFor()
  if(group==='layout'){
    const panels={shipping:['capture','archive'],returns:['capture','archive','inspect'],service:['intake','docket','appeal'],risk:['triage','assist','binding'],manage:['overview','stations','access','control','audit']}
    for(const [d,list] of Object.entries(panels)){
      await desk(d)
      for(const p of list){
        await panel(p)
        await page.locator('[data-work="'+d+'-'+p+'"]').waitFor()
        await page.waitForTimeout(460)
        for(const width of [1360,1024,768,360,320]){
          await page.setViewportSize({width,height:860})
          await page.waitForTimeout(100)
          const overflow=await page.evaluate(()=>document.documentElement.scrollWidth-window.innerWidth)
          result.layouts.push({d,p,width,overflow})
          if(overflow>1)console.log('OVERFLOW',d,p,width,overflow)
          if((p===list[0]||overflow>1)&&[1360,360].includes(width))await shot(d+'-'+p+'-'+width)
        }
        check('content-'+d+'-'+p,(await page.locator('.work-body').innerText()).length>6)
      }
    }
    check('responsive-layouts',result.layouts.length===80&&result.layouts.every(x=>x.overflow<=1))
    await page.reload();await id('management-audit').waitFor()
    check('refresh-route-without-token',!page.url().includes('#')&&page.url().endsWith('desk=manage&panel=audit'))
    await page.goBack();await id('store-control').waitFor()
    check('history-back',page.url().includes('panel=control'))
    await page.goForward();await id('management-audit').waitFor()
    check('history-forward',true)
    await page.getByRole('button',{name:'演练指南与工程联调台'}).click()
    await page.getByRole('button',{name:'打开工程联调台'}).click()
    await id('product-entry').waitFor()
    check('lab-intact-mobile',await page.locator('nav button').count()===23)
    await id('product-entry').click()
    await id('floor-capture').waitFor()
    await page.setViewportSize({width:1360,height:900})
    await id('wb-guide').click()
    await page.keyboard.press('Escape')
    await id('wb-engineer').click()
    await id('product-entry').waitFor()
    check('lab-intact-desktop',await page.locator('nav button').count()===23)
    await id('product-entry').click()
    await id('floor-capture').waitFor()
    check('return-to-product',true)
  }else{
    await require('./workbench-'+group+'.cjs')(page,check,shot,result)
  }
  check(group+'-no-uncaught-errors',!result.errors.length)
  check(group+'-no-http-errors',!result.http.length)
  result.passed=true
 }catch(e){
   await shot('failed').catch(()=>{})
   console.error(JSON.stringify({http:result.http,errors:result.errors}))
   console.error((await page.locator('body').innerText()).slice(-850))
   throw e
 }finally{
   fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
   await browser.close()
 }
})().catch(e=>{console.error(e);process.exitCode=1})
