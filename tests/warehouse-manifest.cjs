const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
;(async()=>{
 const group='manifest'
 const root=path.join(process.argv[2],'browser',group)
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
 const requests=[]
 page.on('request',r=>{if(!r.url().startsWith('file:'))requests.push(r.url())})
 try{
   await page.goto(require('node:url').pathToFileURL(path.resolve('docs/交班逐单核对.html')).href)
   const get=s=>page.locator('#'+s)
   const text=k=>get(k).innerText()
   const issues=()=>page.locator('#list article').count()
   const sample='A1\tP1\tR1\nA2\tP2\tR2'
   const compare=async (a,b)=>{
     await get('clear').click()
     await get('left').fill(a)
     await get('right').fill(b)
     await get('go').click()
   }
   await get('demo').click()
   check('T18-04-equal-count-two-crossed',(await text('status')).includes('模拟样例')&&await issues()===2)
   await shot('crossed')
   const before=await get('left').inputValue()
   await get('demo').click()
   check('demo-never-overwrites',before===await get('left').inputValue())
   await compare(sample,sample.split('\n').reverse().join('\n'))
   check('reordered-input',await issues()===0&&(await text('status')).includes('人工复核'))
   await get('right').fill('changed')
   check('stale-result-cleared',!await get('report').isVisible())
   for(const [label,b,n] of [
     ['missing','A1\tP1\tR1',1],
     ['both-sides-unmatched',sample.replace('A1','A3'),2],
     ['reused-receipt',sample.replace('R2','R1'),2],
     ['reused-object',sample.replace('P2','P1'),2],
     ['wrong-receipt',sample.replace('R2','R3'),1],
     ['pending',sample.replace('R2','待签收'),1],
     ['case-sensitive',sample.replace('P2','p2'),1],
     ['leading-zero',sample.replace('P2','P02'),1]
   ]){
     await compare(sample,b)
     check(label,await issues()===n&&(await text('status')).includes('暂停'))
   }
   for(const [label,b] of [['duplicate',sample.replace('A2','A1')],['missing-column','A1'],['blank',''],['markup','<script>\tP1\tR1'],['header','包裹编号\t原件编号\t回执编号']]){
     await compare(sample,b)
     check(label,(await text('status'))==='未完成核对'&&await get('print').isHidden())
   }
   const large=Array.from({length:10000},(_,i)=>['N'+i,'P'+i,'R'+i].join('\t')).join('\n')
   await page.evaluate(data=>{
     for(const [id,value] of [['left',data],['right',data.replace('P9999','PX')]]){
       const field=document.getElementById(id)
       const clipboardData=new DataTransfer()
       clipboardData.setData('text/plain',value)
       field.select()
       field.dispatchEvent(new ClipboardEvent('paste',{clipboardData,cancelable:true,bubbles:true}))
     }
   },large)
   result.runMs=await page.evaluate(()=>{const t=performance.now();document.getElementById('go').click();return performance.now()-t})
   check('10000-rows-last-mismatch',await issues()===1&&(await text('list')).includes('N9999'))
   await page.setViewportSize({width:320,height:800})
   check('narrow-screen',await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1))
   await get('clear').click()
   check('shift-cleanup',!await get('left').inputValue()&&!await get('right').inputValue()&&!await get('report').isVisible())
   check('no-external-requests',!requests.length)
  check(group+'-no-uncaught-errors',!result.errors.length)
  check(group+'-no-http-errors',!result.http.length)
  result.passed=true
 }catch(e){
   await shot('failed').catch(()=>{})
   console.error(JSON.stringify({http:result.http,errors:result.errors}))

   throw e
 }finally{
   fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
   await browser.close()
 }
})().catch(e=>{console.error(e);process.exitCode=1})
