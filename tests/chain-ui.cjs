// Run against a fresh isolated deployment with P1_URL and CHAIN_USERS (JSON array).
// Roles in order: shipping, returns, manage. The last two can share an account.
// CHAIN_MOCK_VIDEO enables a separate browser-only contract test with synthetic faults.
const {chromium}=require('playwright')
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict')
const {createHash,randomUUID}=require('node:crypto')

async function installFixture(page,clip,users){
 const inventory={},rows=[],commands=new Map(),bytes=fs.statSync(clip).size
 const checksum=createHash('sha256').update(fs.readFileSync(clip)).digest('hex')
 const file=name=>({name,bytes,sha256:checksum})
 const footage=key=>['top.ts','side.ts'].map(f=>file(key+'/'+f))
 let user=null
 const state=station=>({station,inventory:inventory[station],configured:true,destination:'HUB',busy:false,rows:rows.filter(r=>station==='central'?r.state==='SYNCED':r.station===station)})
 const data={chain:true,storage:true,auth:{'ST-03':{},'RC-02':{},lead:{}}}
 await page.route('**/*',async route=>{
  const req=route.request(),url=new URL(req.url()),p=url.pathname
  const reply=json=>route.fulfill({json})
  if(p==='/'||/^\/assets\/[a-z0-9-_.]+\.(css|js)$/i.test(p)||p==='/box.svg'){
   return route.fulfill({path:path.join(__dirname,'../public',p==='/'?'index.html':p)})
  }
  if(p==='/identity/status')return reply({secure:true,setup:false,user})
  if(p==='/identity/login'){
   const {username}=req.postDataJSON()
   user={username,display:username,permissions:username===users[0].username?['shipping']:['returns','manage'],must_change:false}
   return reply(user)
  }
  if(p==='/identity/logout'){user=null;return reply({})}
  if(p==='/identity/me')return reply({user})
  if(p==='/lab/state')return reply(data)
  if(p==='/workbench/handoffs')return reply({pending:0})
  if(p==='/chain/file')return route.fulfill({path:clip,contentType:'video/mp4'})
  if(p==='/chain/state'){
   const data=state(url.searchParams.get('station')),parcel=url.searchParams.get('parcel')
   if(parcel)data.rows=data.rows.filter(r=>r.parcel===parcel)
   return reply(data)
  }
  if(p==='/chain/actions'){
   const body=req.postDataJSON(),{station,action,command_id,mode,parcel,attempt,condition,note}=body
   if(commands.has(command_id))return reply(state(station))
   commands.set(command_id,body)
   let r=rows.find(x=>x.attempt===attempt)
   switch(action){
    case 'inventory':inventory[station]={at:new Date().toISOString(),serial:0,cameras:1,matched:false,issues:['MISSING_SERIAL','MISSING_CAMERAS']};break
    case 'capture':
     r={attempt:randomUUID(),station,parcel,mode,state:'CAPTURING',at:new Date().toISOString(),actor:user.username,
       receipt:'',net_g:null,issue:'',prompt:'',prompt_id:'',condition:'',note:'',weights:null,files:[],digest:checksum}
     rows.unshift(r)
     if(mode==='HARDWARE')Object.assign(r,{state:'WAITING',prompt_id:'weigh',prompt:'请清空秤台'})
     else setTimeout(()=>Object.assign(r,{state:station==='ST-03'?'REVIEW':'CAPTURED',files:footage('clips')}),350)
     break
    case 'confirm':Object.assign(r,{prompt_id:'place',prompt:'请放上包裹'});break
    case 'cancel':Object.assign(r,{state:'INTERRUPTED',issue:'采集已中止'});break
    case 'reject':case 'archive':r.state='ARCHIVED';break
    case 'inspect':
     Object.assign(r,{state:'REVIEW',condition,note,net_g:600,weights:{goods_g:600,packaging_g:30,ice_g:body.ice_present?80:0,other_g:body.other_present?20:0},files:[...r.files,...footage('intake')]})
     break
    case 'approve':
     Object.assign(r,{state:'PENDING',condition,note,issue:'中央服务暂时离线'})
     break
    case 'retry':Object.assign(r,{state:'SYNCED',issue:'',receipt:'HUB-'+randomUUID()});break
    case 'verify':r.verified_at=new Date().toISOString();break
    default:return route.fulfill({status:400,json:{code:'CHAIN_INPUT'}})
   }
   if(action==='capture'&&rows.length===1)return route.abort('failed')
   return reply(state(station))
  }
  return route.fulfill({status:404,json:{code:'NOT_FOUND'}})
 })
}

;(async()=>{
 const fixture=process.env.CHAIN_MOCK_VIDEO
 const url=fixture?'http://127.0.0.1:8129/':process.env.P1_URL
 const users=fixture?[{username:'demo_a',password:randomUUID()},{username:'demo_b',password:randomUUID()}]:JSON.parse(process.env.CHAIN_USERS||'[]')
 assert.ok(url&&users.length>=2,'Use a local test server with P1_URL and CHAIN_USERS')
 assert.ok(['localhost','127.0.0.1','[::1]'].includes(new URL(url).hostname),'Use an isolated loopback deployment')
 const group=fixture?'chain-ui-fixture':'chain-ui'
 const root=path.join(process.env.CHAIN_REPORT||'artifacts/chain','browser',group)
 fs.mkdirSync(root,{recursive:true})
 const chrome=process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
 const browser=await chromium.launch({headless:true,...(fs.existsSync(chrome)?{executablePath:chrome}:{})})
 const page=await browser.newPage({viewport:{width:1360,height:900},locale:'zh-CN',acceptDownloads:true})
 page.setDefaultTimeout(45000)
 const result={group,passed:false,simulated:true,backend:fixture?'browser-fixture':'local-server',notes:[],layouts:[],errors:[],http:[]}
 const requests=[],files=new Map()
 const id=name=>page.getByTestId('chain-'+name)
 const iam=name=>page.getByTestId('iam-'+name)
 const shot=name=>page.screenshot({path:path.join(root,name+'.png'),fullPage:true,animations:'disabled',mask:[page.locator('input[type=password]')]})
 const check=(event,ok)=>{
   assert.ok(ok,event)
   assert.ok(!result.notes.includes(event),event)
   result.notes.push(event)
   console.log('PASS',event)
 }
 const stage=async state=>page.locator('[data-testid="chain-state"][data-state="'+state+'"]').waitFor({timeout:180000})
 const flow=async (desk,user)=>{
  const address=new URL('/?desk='+desk+'&panel=chain',url)
  await page.goto(address.href,{waitUntil:'domcontentloaded'})
  if(user){
   await iam('username').fill(user.username)
   await iam('password').fill(user.password)
   await iam('submit').click()
  }
  await page.locator('[data-panel=chain][aria-current=page]').waitFor()
  await id('filter').waitFor()
  const station=desk==='manage'?'central':desk==='shipping'?'ST-03':'RC-02'
  check(desk+'-station',await page.getByTestId('chain').getAttribute('data-station')===station)
  check(desk+'-capture-visibility',await id('capture').isVisible()===(desk!=='manage'))
 }
 const logout=async()=>{
  await iam('logout').click()
  await iam('login').waitFor()
 }
 const layout=async name=>{
  for(const width of [1360,1024,768,360,320]){
   await page.setViewportSize({width,height:880})
   const overflow=await page.evaluate(()=>document.documentElement.scrollWidth-innerWidth)
   result.layouts.push({name,width,overflow})
   check(name+'-layout-'+width,overflow<=1)
   if(width===1360||width===360)await shot(name+'-'+width)
  }
  await page.setViewportSize({width:1360,height:900})
 }
 const preview=async (name,key)=>{
  await page.locator('[data-preview="previews/'+key+'.mp4"]').click()
  await id('video').waitFor()
  await page.waitForFunction(()=>document.querySelector('video')?.readyState>=1)
  check(name+'-preview',await id('video').evaluate(el=>el.videoWidth>0&&el.videoHeight>0&&el.duration>0))
  await page.getByRole('button',{name:'关闭预览'}).click()
  check(name+'-close-preview',!await id('video').count())
 }
 const download=async name=>{
  const top=page.locator('[data-download$="top.ts"]').first()
  const attempt=await page.locator('[data-attempt][aria-current=true]').getAttribute('data-attempt')
  const filename=attempt+':'+await top.getAttribute('data-download')
  const [download]=await Promise.all([page.waitForEvent('download'),top.click()])
  const actual=fs.readFileSync(await download.path())
  const sha256=createHash('sha256').update(actual).digest('hex')
  check(name+'-download-bytes',actual.length>0&&files.get(filename)?.bytes===actual.length)
  check(name+'-download-checksum',sha256===files.get(filename)?.sha256)
 }
 const submit=async name=>{
  await id('approve').click()
  if(fixture){
   await stage('PENDING')
   check(name+'-no-receipt-before-sync',!await id('receipt').count())
   await id('retry').click()
  }
  await stage('SYNCED')
  check(name+'-receipt',(await id('receipt').textContent()).trim().length>5)
 }
 const nonce=randomUUID().slice(0,8).toUpperCase()
 const ship='SH-'+nonce,ret='RT-'+nonce
 page.on('pageerror',e=>result.errors.push(e.message.slice(0,120)))
 page.on('request',req=>{
  if(new URL(req.url()).pathname==='/chain/actions')requests.push({body:req.postDataJSON(),key:req.headers()['idempotency-key']})
 })
 page.on('response',async r=>{
  const p=new URL(r.url()).pathname
  if(r.status()>=400)result.http.push([r.status(),p])
  if(['/chain/actions','/chain/state'].includes(p)){
   const data=await r.json().catch(()=>({}))
   for(const row of data.rows||[])for(const f of row.files)files.set(row.attempt+':'+f.name,f)
  }
 })
 try{
  if(fixture)await installFixture(page,fixture,users)
  await flow('shipping',users[0])
  check('ship-no-admin',!await page.locator('[data-desk=manage]').count())
  if(fixture){
   await id('inventory').click()
   await id('inventory-summary').waitFor()
   check('inventory-missing',(await id('inventory-summary').textContent()).includes('尚未匹配'))
   check('inventory-no-device-id',(await id('inventory-summary').textContent()).includes('视频候选 1'))
  }
  await id('parcel').fill('无效编号')
  check('ship-invalid-code',await id('capture').isDisabled())
  await id('parcel').fill(ship)
  check('ship-default-simulation',await id('mode').inputValue()==='SIMULATED')
  await id('capture').click()
  if(fixture){
   await id('unknown').waitFor()
   check('lost-ack-locked',await id('capture').isDisabled())
   await id('replay').click()
   await id('unknown').waitFor({state:'hidden'})
   check('same-command-replay',requests.filter(r=>r.body.action==='capture')[0].key===requests.filter(r=>r.body.action==='capture')[1].key)
  }
  await stage('REVIEW')
  check('ship-selected',await id('current').textContent()===ship)
  await preview('ship','top')
  await download('ship')
  await layout('ship-review')
  await submit('ship')
  await page.reload()
  await id('filter').waitFor()
  await id('search').fill(ship)
  await id('lookup').click()
  await id('recent').waitFor()
  await stage('SYNCED')
  check('history-restore',await id('current').textContent()===ship)
  await id('recent').click()
  await id('capture').waitFor()
  if(fixture){
   await id('mode').selectOption('HARDWARE')
   await id('parcel').fill('TEST-'+nonce)
   await id('capture').click()
   await stage('WAITING')
   check('hardware-prompt',await id('prompt').textContent()==='请清空秤台')
   await id('confirm').click()
   await page.getByText('请放上包裹',{exact:true}).waitFor()
   check('hardware-step',requests.at(-1).body.prompt_id==='weigh')
   await id('cancel').click()
   check('confirm-interruption',await id('execute').isVisible())
   await id('execute').click()
   await stage('INTERRUPTED')
   await id('archive').click()
   await id('execute').click()
   await stage('ARCHIVED')
   check('no-invalid-approval',!await id('approve').count())
   await id('parcel').fill('QA-'+nonce)
   await id('capture').click()
   await stage('REVIEW')
   await id('reject').click()
   check('reject-blocks-approval',await id('approve').isDisabled())
   await id('execute').click()
   await stage('ARCHIVED')
   check('reject-terminal',!await id('approve').count())
  }
  await logout()
  await flow('returns',users[1])
  await id('parcel').fill(ret)
  await id('capture').click()
  await stage('CAPTURED')
  check('return-before-inspection',await id('current').textContent()===ret&&!await id('approve').count())
  await preview('return-intake','top')
  check('return-default-materials',await id('ice').isChecked()&&!await id('other').isChecked())
  await id('ice').uncheck()
  await id('other').check()
  await id('condition').selectOption('DAMAGED')
  await id('note').fill('   ')
  check('return-missing-reason',await id('inspect').isDisabled())
  await id('note').fill('外箱一角破损，待拆包检查')
  await id('inspect').click()
  await stage('REVIEW')
  const inspect=requests.find(r=>r.body.action==='inspect').body
  check('return-inspection-materials',inspect.other_present===true&&inspect.ice_present===false)
  check('return-itemized-weights',await id('weights').locator('dd').count()>=4)
  check('return-follows-preliminary-inspection',await id('condition').inputValue()==='DAMAGED')
  if(!fixture){
    check('return-reconciled',(await id('balance').textContent()).includes('相差 0 g'))
    check('return-absent-explicit',(await id('weights').textContent()).includes('确认未放'))
    check('return-gross-and-measured',await id('weights').evaluate(el=>['2280 g','2040 g','180 g','60 g'].every(g=>el.textContent.includes(g))))
    await page.locator('[data-preview="intake/inspection.png"]').click()
    await page.waitForFunction(()=>document.querySelector('.proof img')?.naturalWidth>0)
    check('inspection-keyframe',await page.locator('.proof img').isVisible())
    await page.getByRole('button',{name:'关闭预览'}).click()
  }
  await preview('return-inspection','intake-side')
  await id('condition').selectOption('SHORT')
  await id('note').fill('核对清单后发现少一件')
  await layout('return-review')
  await submit('return')
  check('return-decision',(await id('result').textContent()).includes('少一件'))
  if(users[2])await logout()
  await flow('manage',users[2])
  await id('filter').selectOption('SYNCED')
  for(const [i,parcel] of [ship,ret].entries()){
   await id('search').fill(parcel)
   const row=page.locator('[data-attempt]').filter({hasText:parcel})
   await row.click()
   check('central-parcel-'+i,await id('current').textContent()===parcel)
   check('central-read-only-'+i,!await id('approve').count()&&!await id('inspect').count())
   if(!fixture&&i===1){
    check('central-first-verdict',(await id('initial').textContent()).includes('外箱一角破损'))
    check('central-final-verdict',(await id('result').textContent()).includes('少一件'))
    await preview('central-inspection','intake-top')
    await page.getByRole('button',{name:'清单与技术文件'}).click()
    check('central-manifest',await page.locator('[data-download="chain.json"]').isVisible())
    await page.getByRole('button',{name:'原片与照片'}).click()
   }
   await id('verify').click()
   await id('verified').waitFor()
   check('central-verified-'+i,await id('verified').isVisible())
  }
  await download('central')
  await layout('central')
  check('command-key-matches',requests.length>0&&requests.every(r=>r.body.command_id===r.key&&/^[a-f0-9-]{36}$/.test(r.key)))
  check('no-uncaught-errors',!result.errors.length)
  check('no-http-errors',!result.http.length)
  await logout()
  result.passed=true
 }catch(e){
  await shot('failed').catch(()=>{})
  console.error(JSON.stringify({errors:result.errors,http:result.http,current:await id('state').textContent({timeout:500}).catch(()=>''),issue:await id('issue').textContent({timeout:500}).catch(()=>'')}))
  throw e
 }finally{
  fs.writeFileSync(path.join(root,'checks.json'),JSON.stringify(result,null,2))
  await browser.close()
 }
})().catch(e=>{console.error(e);process.exitCode=1})
