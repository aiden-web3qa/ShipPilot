const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
;(async()=>{
 const dest=path.join(process.env.PILOT_REPORT||'artifacts/pilot','station')
 fs.mkdirSync(dest,{recursive:true})
 const chrome=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(chrome)?{executablePath:chrome}:{})})
 const pages=await Promise.all([1360,360].map(width=>browser.newPage({viewport:{width,height:850},locale:'zh-CN',acceptDownloads:true})))
 const [lead,work]=pages,events=[],errors=[],layouts=[],notes=[]
 const button=(p,t)=>p.getByRole('button',{name:t,exact:true})
 const press=(p,t)=>button(p,t).click()
 const shown=(p,t)=>p.getByText(t,{exact:false}).first().waitFor()
 const item=k=>lead.getByTestId(k)
 const act=async key=>{
   await item(key).click()
   await lead.getByRole('status').filter({hasText:'正在核对'}).waitFor({state:'hidden'})
 }
 const mode=s=>item('pilot-mode').filter({hasText:s}).waitFor()
 const record=(event,ok,...info)=>{notes.push({event,ok,info});console.log(ok?'PASS':'FAIL',event,...info)}
 const layout=async (p,t)=>{
  for(const width of [320,360,768,1280]){
    await p.setViewportSize({width,height:820})
    const el=await p.evaluate(async()=>{
      await document.fonts.ready
      await new Promise(ok=>requestAnimationFrame(()=>requestAnimationFrame(ok)))
      const overflow=document.documentElement.scrollWidth-innerWidth
      const offenders=overflow>1?[...document.querySelectorAll('main *')].filter(x=>x.getBoundingClientRect().right>innerWidth+1&&x.clientWidth>0).map(n=>n.tagName+'.'+n.className).slice(0,6):[]
      return {overflow,offenders}
    })
    layouts.push({t,width,...el})
    if(el.overflow>1)console.log("OVERFLOW",t,width,el.overflow,el.offenders)
  }
 }
 const shot=(p,n)=>p.screenshot({path:path.join(dest,n+'.png'),fullPage:true})
 for(const page of pages){
   page.setDefaultTimeout(20000)
   page.on('pageerror',e=>errors.push(e.message.slice(0,120)))
   page.on('response',r=>{
     const endpoint=new URL(r.url()).pathname
     if(endpoint==='/pilot/actions'||endpoint==='/edge/v1/scans'||r.status()>=400)
       events.push({endpoint,status:r.status()})
   })
 }
 try{
  await Promise.all(pages.map(p=>p.goto(process.env.P1_URL)))
  await mode('普通联调')
  await press(work,'订单联调')
  await press(work,'导入首单')
  await shown(work,'APPLIED')
  await press(work,'工位作业')
  await press(work,'领取班次许可')
  await shown(work,'设备就绪')
  await item('limit').selectOption('2')
  await act('arm')
  await mode('等待核验')
  await work.waitForTimeout(2200)
  const buttonClosed=async (event)=>{
   const enabled=await button(work,'扫码开录').isEnabled()
   const saysReady=await work.getByText('可以扫码',{exact:false}).count()
   record(event,!enabled&&!saysReady,{enabled,saysReady})
   if(enabled){
     const r=work.waitForResponse(x=>x.url().endsWith('/edge/v1/scans'))
     await press(work,'扫码开录')
     const res=await r
     record(event+'-server',res.status()===409&&(await res.json()).code==='PILOT_CLOSED')
   }
  }
  await buttonClosed('blocked-at-preflight')
  await shot(work,'preflight')
  await act('check-all')
  await item('score').filter({hasText:'9 / 9'}).waitFor()
  await act('request')
  await item('actor').selectOption('both')
  await act('approve')
  await mode('限量开录')
  await press(work,'扫码开录')
  await shown(work,'双路录制中')
  await work.reload()
  await press(work,'工位作业')
  await shown(work,'双路录制中')
  await act('stop')
  await mode('已暂停')
  await press(work,'回放称量')
  await shown(work,'2,280 g')
  await press(work,'记录分项')
  await shown(work,'1,800 g')
  await press(work,'封箱')
  await shown(work,'本地封存完成')
  await button(work,'扫码开录').waitFor()
  await work.waitForTimeout(1200)
  record('recording-survives-reload-and-stop',true)
  await buttonClosed('blocked-after-stop')
  await shot(work,'stopped')
  await press(work,'封存与签收')
  await shown(work,'本地已封存')
  await press(work,'上传并核验')
  await work.getByText('验签通过',{exact:true}).first().waitFor({timeout:60000})
  await shown(work,'材料齐全')
  record('sealed-delivery',true)
  await shot(work,'signed')
  await press(work,'工位作业')
  await press(work,'收货台')
  await press(work,'领取班次许可')
  await shown(work,'设备就绪')
  record('other-station-not-blocked',await button(work,'扫码开录').isEnabled())
  await press(work,'打包台')
  await work.waitForTimeout(1300)
  await buttonClosed('blocked-on-return')
  const download=lead.waitForEvent('download')
  await item('export-report').click()
  const file=path.join(dest,'batch.json')
  await (await download).saveAs(file)
  const data=JSON.parse(fs.readFileSync(file,'utf8')).report
  record('one-start-and-no-production',data.events.filter(e=>e.action==='START').length===1&&data.state.used===1&&data.state.mode==='STOPPED'&&!data.production_open)
  await press(work,'收货台')
  await button(work,'扫码开录').waitFor()
  await press(lead,'值班台')
  const shop=lead.locator('.row').filter({hasText:'SHOP-A'}).first()
  await lead.getByLabel('操作依据').fill('店铺暂停演练')
  await press(shop,'暂停新增')
  await shown(shop,'暂停写入')
  await work.getByTestId('pilot-block').waitFor()
  await buttonClosed('shop-paused-on-other-window')
  await lead.getByLabel('操作依据').fill('仅恢复普通联调')
  await press(shop,'恢复模拟写入')
  await shown(shop,'模拟运行')
  await shown(work,'设备就绪')
  record('training-restored',await button(work,'扫码开录').isEnabled())
  await press(work,'打包台')
  await work.getByTestId('pilot-block').waitFor()
  await buttonClosed('old-batch-not-restored')
  const tabs=await lead.locator('nav button').allTextContents()
  assert.equal(tabs.length,23)
  for(const tab of tabs){
   await press(lead,tab)
   await lead.waitForTimeout(380)
   await layout(lead,tab)
  }
  record('all-pages',layouts.length===92&&layouts.every(x=>x.overflow<=1))
  record('no-client-errors',!errors.length,errors)
  record('no-unexpected-http-errors',!events.some(e=>e.status>=400&&!(e.endpoint==='/edge/v1/scans'&&e.status===409)),events.length)
  assert.ok(notes.every(n=>n.ok))
 }catch(err){console.error((await work.locator('body').innerText()).slice(0,480));throw err}
 finally{
  fs.writeFileSync(path.join(dest,'result.json'),JSON.stringify({notes,events,layouts,errors},null,2))
  await browser.close()
 }
})().catch(e=>{console.error(e);process.exitCode=1})
