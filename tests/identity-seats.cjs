// Use real sign-ins in separate browser contexts. Only initial account creation uses the admin API.
const {capture}=require('./workbench-floor.cjs')
const fs=require('node:fs'),path=require('node:path')
module.exports=async(admin,check,_shot,credentials)=>{
 const root=path.join(process.env.IDENTITY_REPORT||'artifacts/iam','browser','identity')
 const api=admin.context().request
 const accounts=[
   ['packer1',['PACKER'],['shipping']],
   ['support1',['SERVICE'],['service']],
   ['intake1',['RECEIVER'],['returns']],
   ['review1',['RISK','ORIGINALS'],['risk']],
   ['manager1',['SUPERVISOR'],['service','risk','manage']],
   ['tech1',['OPS'],['manage']],
   ['auditor1',['AUDITOR'],['manage']],
   ['claims1',['APPEAL'],['service']]
 ]
 const temporary='Seat-Local-Temporary-49!'
 const names=['发货一班','售后一班','退货一班','风控复核','仓库主管','运维人员','业务审计','申诉专员']
 const contexts=[],errors=[]
 let page
 const id=k=>page.getByTestId(k)
 const shot=async k=>page.screenshot({path:path.join(root,'seat-'+k+'.png'),fullPage:true,animations:'disabled'})
 const panel=p=>page.locator('[data-panel="'+p+'"]').click()
 const post=async(op,data)=>{
   const r=await api.post(new URL('identity/'+op,process.env.P1_URL).href,{headers:{'X-Workbench':'1','X-User':credentials.username},data})
   if(!r.ok())throw Error(op+' '+r.status()+' '+(await r.json()).code)
   return r.json()
 }
 const open=async n=>{
   const [username,roles,permitted]=accounts[n]
   await post('create',{username,display:names[n],roles,password:temporary,expires_at:null,reason:'模拟多人交接班'})
   const ctx=await admin.context().browser().newContext({viewport:{width:1360,height:900},acceptDownloads:true,locale:'zh-CN'})
   contexts.push(ctx)
   page=await ctx.newPage()
   page.setDefaultTimeout(25000)
   page.on('pageerror',e=>errors.push(e.message.slice(0,150)))
   page.on('response',r=>{if(r.status()>=400)errors.push([username,r.status(),new URL(r.url()).pathname])})
   await page.goto(process.env.P1_URL+'?desk=manage&panel=overview')
   await id('iam-username').fill(username)
   await id('iam-password').fill(temporary)
   await id('iam-submit').click()
   await id('iam-new').waitFor()
   await id('iam-password').fill(temporary)
   const secret='Local-seat-'+n+'-person-38!'
   await id('iam-new').fill(secret);await id('iam-confirm').fill(secret)
   await id('iam-submit').click()
   await id('workbench').waitFor()
   const visible=await page.locator('[data-desk]').evaluateAll(nodes=>nodes.map(el=>el.dataset.desk))
   check('seats-permitted-'+username,JSON.stringify(visible)===JSON.stringify(permitted)&&!await id('wb-engineer').count())
   for(const width of [1360,360,320]){
     await page.setViewportSize({width,height:900})
     check('seats-'+username+'-'+width,await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1))
   }
   await page.setViewportSize({width:1360,height:900})
 }
 const send=async (ref,to)=>{
   await id('wb-inbox').click()
   await page.locator('[data-subject="'+ref+'"]').click()
   await page.locator('[data-to="'+to+'"]').click()
   await page.locator('[data-slip="'+ref+'"]').filter({hasText:'待接收'}).waitFor()
   await id('wb-close').click()
   await id('iam-logout').click()
   await id('iam-username').waitFor()
 }
 const take=async (ref,n)=>{
   await open(n)
   await id('wb-count').waitFor();await id('wb-inbox').click()
   await id('wb-receive').click()
   const row=page.locator('[data-slip="'+ref+'"]')
   await row.getByTestId('wb-visit').waitFor()
   check('seats-handoff-'+n,(await row.innerText()).includes('已接收'))
   await row.getByTestId('wb-visit').click()
 }
 try{
   await open(4)
   await id('manage-overview').waitFor()
   const manager=page
   await open(0)
   await capture(page,false,check,shot)
   await send('O-2601','service')
   await take('O-2601',1)
   await id('case-open').click()
   const rid=(await id('case-created').locator('b').innerText()).split(' · ')[1]
   check('seats-same-order',!!rid)
   await page.getByRole('button',{name:'查看此案'}).click()
   await id('case-materials').filter({hasText:'发货'}).waitFor()
   check('seats-service-no-original',!await id('case-file').count()&&!await id('case-export').count())
   await send(rid,'returns')
   await take(rid,2)
   await id('floor-inspect').filter({hasText:rid}).waitFor()
   await capture(page,true,check,shot)
   await send(rid,'risk')
   await take(rid,3)
   await id('case-rules').waitFor()
   await id('case-materials').filter({hasText:'退货'}).waitFor()
   check('seats-same-evidence',(await id('case-materials').innerText()).includes('发货'))
   const download=page.waitForEvent('download')
   await id('case-file').and(page.locator(':enabled')).first().click()
   check('seats-read-original',fs.statSync(await (await download).path()).size>0)
   await shot('risk')
   await panel('assist')
   await id('ocr').waitFor()
   check('seats-review-no-control',!await page.getByText('关闭分析',{exact:true}).count())
   page=manager
   await page.reload()
   await id('manage-overview').waitFor()
   await panel('control')
   await id('iam-handover').waitFor()
   check('seats-manager-no-impersonation',!await page.getByLabel('模拟主管身份').count())
   await shot('manager')
   await page.locator('[data-desk="risk"]').click()
   await id('case-materials').filter({hasText:'退货'}).waitFor()
   check('seats-manager-no-original',!await id('case-file').count()&&!!await id('case-export').count())
   await panel('binding')
   await page.getByText('主管甲 · A 店',{exact:true}).waitFor({state:'hidden'})
   await open(5)
   await id('iam-health').filter({hasText:'ST-03'}).waitFor()
   check('seats-ops-health-only',await page.locator('[data-panel]').count()===1)
   await open(6)
   await id('management').waitFor()
   check('seats-audit-only',await page.locator('[data-panel="audit"]').count()===1&&await page.locator('[data-panel]').count()===1)
   await open(7)
   await id('appeal-status').waitFor()
   check('seats-appeal-no-impersonation',!await id('appeal-actor').count())
   await shot('appeal')
   check('seats-no-http-or-page-errors',!errors.length)
 }catch(e){
    console.error(errors)
    if(page){console.error((await page.locator('body').innerText()).slice(0,530));if(await id('workbench').count())await shot('failed')}
    throw e
 }finally{for(const c of contexts)await c.close()}
}
