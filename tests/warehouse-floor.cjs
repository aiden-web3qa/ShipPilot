// Give this exercise a fresh workbench session. Faults drop only the browser
// response, after the same real server has processed the request.
module.exports=async (page,check,shot=async()=>{})=>{
 const get=k=>page.getByTestId('floor-'+k)
 const click=k=>get(k).click()
 const ready=k=>get(k).and(page.locator(':enabled')).waitFor()
 const desk=k=>page.locator('[data-desk="'+k+'"]').click()
 const scan=async code=>{
   await page.keyboard.press('F9')
   await page.keyboard.type(code)
   await page.keyboard.press('Enter')
 }
 const drop=async route=>{
   const response=await route.fetch()
   if(!response.ok())return route.fulfill({response})
   await route.abort('failed')
 }
 const count=[]
 page.on('request',r=>{
   const path=new URL(r.url()).pathname
   if(r.method()==='POST'&&path==='/edge/v1/scans')count.push(1)
 })
 await get('state').filter({hasText:'待领班次许可'}).waitFor()
 await click('issue')
 await click('seed')
 await ready('start')
 await get('scan').fill('OUT 中文')
 check('floor-scan-invalid',await get('start').isDisabled())
 await get('scan').fill('OUT-0081')
 await scan('X'.repeat(130))
 await get('capture').getByText(/条码不完整/).waitFor()
 check('floor-long-frame-no-submit',!count.length&&await get('scan').inputValue()==='OUT-0081')
 await page.keyboard.press('F9')
 await page.keyboard.type('BAD')
 await page.keyboard.press('Escape')
 check('floor-cancel-safe',!count.length&&await get('scan').inputValue()==='OUT-0081')
 await scan('OUT-0081')
 await get('weigh').waitFor()
 check('floor-scanner-rearmed',count.length===1)
 await click('weigh')
 await click('tare')
 await ready('seal')
 await page.route('**/edge/v1/sessions/*/commands',drop,{times:1})
 await click('seal')
 await get('open-archive').waitFor()
 check('floor-seal-reconciled',(await get('capture').innerText()).includes('查回本地封存'))
 check('floor-new-box-rescan',await get('start').isDisabled()&&await get('scan').inputValue()==='')
 await shot('floor-reconciled')
 await click('open-archive')
 await page.route('**/lab/archive/*?station=*',drop,{times:1})
 await click('upload')
 await get('upload-recovered').waitFor()
 check('floor-verified-after-drop',await get('receipt').count()===1&&await get('upload').count()===0)
 const receipt=await get('receipt').locator('.code').innerText()
 const search=page.getByLabel('查交接号或关联编号')
 await search.fill(receipt)
 check('floor-lookup-receipt',receipt.length>5&&await get('entry').count()===1)
 await search.fill('')
 const ledger=async route=>{
   const response=await route.fetch()
   const body=await response.json()
   body.rows=Array.from({length:120},(_,i)=>({...body.rows[0],id:'SAMPLE-'+i,ticket:'BOX-'+i}))
   await route.fulfill({response,json:body})
 }
 await page.route('**/lab/archive?station=ST-03',ledger,{times:1})
 await page.getByRole('button',{name:'刷新签收'}).click()
 await get('more').waitFor()
 check('floor-bounded-dom',await get('entry').count()===12)
 await click('more')
 check('floor-next-twelve',await get('entry').count()===24)
 await search.fill('BOX-119')
 check('floor-find-outside-page',await get('entry').count()===1&&(await get('entry').innerText()).includes('BOX-119'))
 await desk('service')
 await page.getByTestId('case-open').click()
 await page.getByTestId('case-created').waitFor()
 await desk('returns')
 await click('issue')
 await click('start')
 for(const key of ['outside','weigh','unpack','tare','components','seal','open-archive','upload','to-inspect']){
   await click(key)
 }
 await get('receive').waitFor()
 for(const [name,value] of [['保管库位','B-03'],['交接批次','H-01']]){
   const input=page.getByLabel(name)
   if(await input.isEnabled())await input.fill(value)
 }
 const retry=async (kind,button)=>{
   const attempts=[]
   const fault=async route=>{
     attempts.push([route.request().headers()['idempotency-key'],route.request().postData()])
     if(attempts.length===1)await drop(route)
     else await route.continue()
   }
   await page.route('**/v1/returns/*/'+kind,fault,{times:2})
   await click(button)
   await get('write-uncertain').waitFor()
   check('floor-'+kind+'-locked',await page.getByLabel('选取退件').isDisabled()&&await get(button).isDisabled()&&await get('inspect').getByRole('alert').count()===1)
   if(kind==='inspections')await shot('floor-inspect-interrupted')
   await click('write-retry')
   await get('write-uncertain').waitFor({state:'hidden'})
   if(kind==='receipts')await get('examine').waitFor()
   else await get('revision').waitFor()
   check('floor-'+kind+'-same-request',attempts.length===2&&!!attempts[0][0]&&JSON.stringify(attempts[0])===JSON.stringify(attempts[1]))
 }
 await retry('receipts','receive')
 await page.getByLabel('检查说明').fill('验货中断后原样重试，封签和重量已复核')
 await page.getByLabel('实见退件号').fill('IN-9016')
 await page.getByLabel('退回范围').selectOption('FULL')
 await retry('inspections','examine')
 check('floor-inspection-once',await get('revision').count()===1&&(await get('revision').innerText()).includes('检查版本 1'))
}
