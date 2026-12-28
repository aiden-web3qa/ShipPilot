// WH1 order center: fresh authenticated server, no intercepted business responses.
const { chromium } = require('playwright')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')

async function run(){
  const url = process.env.TRADE_URL, output = process.env.TRADE_REPORT
  assert.equal(new URL(url).hostname,'127.0.0.1')
  const team = JSON.parse(process.env.TRADE_USERS)
  const chrome = process.env.CHROME_PATH||'C:/Program Files/Google/Chrome/Application/chrome.exe'
  const browser = await chromium.launch({headless:true,...(fs.existsSync(chrome)?{executablePath:chrome}:{})})
  const page=await browser.newPage({locale:'zh-CN',viewport:{width:1360,height:920}})
  const notes=[],layouts=[],errors=[],http=[]
  const id=n=>page.getByTestId('trade-'+n)
  const idle=()=>page.locator('[data-testid=orders][aria-busy=false]').waitFor()
  const check=(key,value)=>{
    assert.ok(value,key)
    assert.ok(!notes.includes(key))
    notes.push(key)
    console.log('PASS',key)
  }
  const layout=async name=>{
    for(const width of [1360,1024,768,360,320]){
      await page.setViewportSize({width,height:920})
      assert.ok(await page.getByTestId('dossier').isVisible(),'dossier must be visible at '+width)
      const overflow=await page.evaluate(()=>Math.max(document.documentElement.scrollWidth-innerWidth,
        ...[...document.querySelectorAll('.trade .entries,.trade .document,.trade .trade-split,.trade .dossier,.trade .attached .record')].filter(e=>e.clientWidth).map(e=>e.scrollWidth-e.clientWidth)))
      layouts.push({name,width,overflow})
      if(width===1360||width===360)await shot(name+'-'+width)
      check(name+'-'+width,overflow<=1)
    }
    await page.setViewportSize({width:1360,height:920})
  }
  const shot=name=>page.screenshot({path:path.join(output,name+'.png'),fullPage:true,animations:'disabled',
    mask:[page.locator('input[type=password]')]})
  page.setDefaultTimeout(45000)
  page.on('pageerror',err=>errors.push(err.name))
  page.on('response',r=>{if(r.status()>=400)http.push([new URL(r.url()).pathname,r.status()])})
  async function login(desk,visit=desk){
    const user=team[desk]
    await page.goto(url+'/?desk='+desk+'&panel=orders',{waitUntil:'domcontentloaded'})
    await page.getByTestId('iam-username').fill(user.username)
    await page.getByTestId('iam-password').fill(user.password)
    await page.getByTestId('iam-submit').click()
    await idle()
    check('orders-'+visit,await page.locator('[data-panel=orders][aria-current=page]').isVisible())
  }
  async function logout(){
    await page.getByTestId('iam-logout').click()
    await page.getByTestId('iam-login').waitFor()
  }
  async function search(text){
    await id('q').fill(text)
    await id('find').click()
    await idle()
  }
  async function action(name){
    const response=page.waitForResponse(r=>new URL(r.url()).pathname==='/orders/actions')
    await id(name).click()
    const res=await response
    check(name+'-http',res.status()===200)
    await idle()
    check(name+'-feedback',await id('ok').isVisible())
  }
  try{
    const test=n=>page.getByTestId(n),proof=n=>test('proof-'+n),chain=n=>test('chain-'+n)
    const ready=async()=>{await page.locator('[data-testid=dossier][aria-busy=false]').waitFor();await idle()}
    const stage=async name=>{
      const state=await page.waitForFunction(expected=>{
        const value=document.querySelector('[data-testid=chain-state]')?.dataset.state
        return [expected,'BLOCKED','INTERRUPTED'].includes(value)?value:null
      },name,{timeout:260000})
      assert.equal(await state.jsonValue(),name,'采集未进入预期状态 '+name)
    }
    async function save(name,mark=name){
      const response=page.waitForResponse(r=>new URL(r.url()).pathname==='/dossier/actions',{timeout:150000})
      await proof(name).click()
      check('http-'+mark,(await response).status()===200)
      await ready()
      check('feedback-'+mark,await proof('ok').isVisible())
    }
    async function open(){
      await test('order-evidence').click()
      await ready()
    }
    const note='核对商品、外包装和分项净重，使用模拟数据。'
    await login('service')
    await id('new').click()
    await action('create')
    const code=await id('code').innerText()
    check('new-order',code==='MO-00001001')
    await logout()
    await login('shipping')
    await search(code);await open()
    check('no-approval',!await proof('approve').count())
    await save('prepare','outbound')
    const parcel=await proof('parcel').innerText()
    check('order-parcel',parcel.startsWith('SHP-'))
    check('no-free-input',!await chain('parcel').count())
    await chain('capture').click();await stage('REVIEW')
    await layout('shipping')
    check('same-outbound',await chain('current').innerText()===parcel)
    await chain('approve').click();await stage('SYNCED')
    await save('seal','seal-outbound')
    check('stored-outbound',await proof('leg-ST-03').isVisible())
    await test('order-info').click()
    await action('sign')
    await logout()
    await login('service','open-claim')
    await search(code)
    await id('after').click();await id('reason').selectOption('SHORT')
    await id('amount').fill('8.25');await action('claim')
    await open()
    check('missing-return',(await test('dossier').innerText()).includes('退货原片'))
    await logout();await login('returns')
    await search(code);await open()
    await save('prepare','inbound')
    check('distinct-tickets',(await proof('parcel').innerText()).startsWith('RET-'))
    await chain('capture').click();await stage('CAPTURED')
    await chain('condition').selectOption('SHORT');await chain('note').fill(note)
    await chain('inspect').click();await stage('REVIEW')
    check('intake-weights',(await chain('weights').innerText()).includes('1800'))
    await layout('intake')
    await chain('approve').click();await stage('SYNCED')
    await save('seal','seal-inbound')
    await test('order-info').click()
    check('return-weight',(await id('weight').innerText()).includes('1800'))
    await logout()
    await login('service','supplement')
    await search(code);await open()
    check('two-legs',await proof('leg-ST-03').isVisible()&&await proof('leg-RC-02').isVisible())
    check('no-download',await page.locator('[data-download]').count()===0)
    await proof('note').fill(note)
    const picture=await page.locator('[data-testid=proof-leg-ST-03] summary').first().screenshot()
    await proof('image').setInputFiles({name:'sample.png',mimeType:'image/png',buffer:picture})
    await ready()
    await save('submit')
    check('ready-for-review',await proof('stage').innerText()==='待复核')
    await logout();await login('risk');await search(code);await open()
    check('risk-role',!await proof('submit').count()&&!await proof('approve').count())
    await proof('note').fill(note)
    await proof('decision').selectOption('DISPUTE')
    check('difference-guard',await proof('judge').isDisabled())
    await proof('confirm').check()
    await layout('decision')
    await save('judge')
    check('judged',await proof('stage').innerText()==='已完成复核')
    await logout();await login('service','apply');await search(code);await open()
    await proof('note').fill(note);await save('request')
    check('sent',await proof('stage').innerText()==='待主管审批')
    await logout();await login('manage');await search(code);await open()
    await proof('leg-RC-02').locator('summary').first().click()
    check('intake-result',(await proof('leg-RC-02').innerText()).includes('商品实称'))
    await proof('leg-RC-02').locator('[data-preview="intake/inspection.png"]').click()
    await proof('leg-RC-02').locator('img').waitFor()
    check('image-loaded',await proof('leg-RC-02').locator('img').evaluate(async img=>{await img.decode();return img.naturalWidth>0}))
    await proof('leg-RC-02').locator('[data-preview="previews/intake-top.mp4"]').click()
    await chain('video').waitFor()
    await page.waitForFunction(()=>document.querySelector('[data-testid=chain-video]')?.readyState>=1)
    check('replay',await chain('video').isVisible())
    await proof('leg-RC-02').locator('summary').first().click()
    await proof('note').fill(note);await save('approve')
    await save('export')
    await layout('package')
    const [file]=await Promise.all([page.waitForEvent('download'),proof('download').click()])
    check('attachment',/^WH1-SIM-[a-f0-9]{16}\.zip$/.test(file.suggestedFilename()))
    const bytes=fs.readFileSync(await file.path())
    check('zip-header',bytes.subarray(0,2).toString()==='PK')
    check('zip-hash',file.suggestedFilename().includes(require('node:crypto').createHash('sha256').update(bytes).digest('hex').slice(0,16)))
    await ready()
    await proof('note').fill(note);await save('withdraw')
    check('withdrawn',!await proof('download').count())
    await page.reload();await idle();await search(code);await open()
    check('persistent',await proof('stage').innerText()==='待重核')
    check('no-http',!http.length);check('no-browser-errors',!errors.length)
    fs.writeFileSync(path.join(output,'checks.json'),JSON.stringify({passed:true,simulated:true,notes,layouts,http,errors},null,2))
  }catch(error){
    await shot('failure').catch(()=>{})
    console.error({http,errors,issue:(await page.locator('[role=alert]').allInnerTexts()).slice(0,3)})
    const state=await page.getByTestId('chain-state').getAttribute('data-state',{timeout:1000}).catch(()=>null)
    const code=['BLOCKED','INTERRUPTED','CAPTURED','REVIEW','SYNCED'].includes(state)?state:'UNKNOWN'
    console.error('DossierError: last='+(notes.at(-1)||'start')+' state='+code+' kind='+error.name)
    throw error
  }finally{await browser.close()}
}
run().catch(e=>{console.error(e.message);process.exitCode=1})
