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
      assert.ok(await page.getByTestId('ai-body').isVisible(),'dossier must be visible at '+width)
      const overflow=await page.evaluate(()=>Math.max(document.documentElement.scrollWidth-innerWidth,
        ...[...document.querySelectorAll('.trade .entries,.trade .document,.trade .trade-split,.trade .dossier,.vision-box,.vision-row,.vision-check,.vision-images,.vision-record,.vision-frame')].filter(e=>e.clientWidth).map(e=>e.scrollWidth-e.clientWidth)))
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
  try{
    const ai=n=>page.getByTestId('ai-'+n)
    async function open(){
      await search('MO-00000001')
      await page.getByTestId('order-evidence').click()
      await page.locator('[data-testid=dossier][aria-busy=false]').waitFor()
    }
    async function expand(){
      await ai('open').click()
      await ai('body').waitFor()
    }
    async function submit(name,button='start',status=202){
      const [res]=await Promise.all([
        page.waitForResponse(r=>new URL(r.url()).pathname==='/advice/actions'),
        ai(button).click()
      ])
      check(name+'-http',res.status()===status)
      const req=res.request(),data=req.postDataJSON()
      check(name+'-idempotent',!!data.command_id&&req.headers()['idempotency-key']===data.command_id)
      return data
    }
    for(const role of ['service','shipping','returns']){
      await login(role);await open()
      check(role+'-no-advice',!(await ai('open').count()))
      await logout()
    }
    await login('risk');await open();await expand()
    check('local-first',await ai('mode').inputValue()==='DEMO'&&await ai('demo').isVisible())
    check('local-only',await ai('mode').locator('option').count()===1)
    check('no-uncalibrated-score',(await ai('body').innerText()).includes('仅显示登记差值，不计分'))
    check('weight-reason',(await ai('weight').innerText()).includes('1000'))
    check('no-photo-no-submit',await ai('start').isDisabled())
    await ai('add').click();await ai('image').waitFor()
    check('local-blob',(await ai('image').getAttribute('src')).startsWith('blob:'))
    await layout('preview')
    const local=await submit('local')
    check('local-request',!local.confirm&&local.mode==='DEMO'&&local.hashes.length===1)
    const reveal=ai('reveal')
    await ai('frame').or(reveal).first().waitFor()
    if(await reveal.isVisible())await reveal.click()
    check('local-barcode',(await ai('frame').innerText()).includes('服务端条码'))
    check('no-product-guess',!(await ai('frame').innerText()).includes('品类'))
    await logout()
    await login('manage');await open();await expand()
    check('shared-history',await ai('jobs').inputValue()===local.command_id)
    check('default-private',await ai('mode').inputValue()==='DEMO')
    await ai('mode').selectOption('CLOUD')
    await ai('photo').selectOption({index:1})
    await page.locator('.vision-crop summary').click()
    await ai('center').click()
    check('center-width',await ai('area-2').inputValue()==='60')
    await ai('add').click();await ai('image').waitFor()
    check('consent-required',await ai('start').isDisabled()&&!await ai('consent').isChecked())
    await ai('consent').check()
    await ai('remove').click()
    check('consent-reset',!await ai('consent').isChecked()&&await ai('start').isDisabled())
    await ai('photo').selectOption({index:1})
    await ai('center').click();await ai('add').click();await ai('image').waitFor()
    await ai('consent').check()
    await layout('consent')
    await page.locator('.vision-crop summary').click()
    const req=await submit('cloud')
    check('cropped',req.mode==='CLOUD'&&req.confirm&&req.selection.length===1&&req.selection[0].area.join(',')==='20,12,60,76')
    check('hash-only',/^[a-f0-9]{64}$/.test(req.hashes[0])&&!JSON.stringify(req).includes('base64'))
    await page.locator('[data-testid=ai-phase][data-phase=TIMEOUT]').waitFor()
    await reveal.waitFor()
    check('late-hidden',!await ai('frame').count())
    check('user-can-proceed',await page.locator('.judgement').isVisible())
    check('daily-limit',await ai('start').isDisabled()&&(await ai('body').innerText()).includes('1 / 1'))
    await layout('late')
    await reveal.click()
    check('surface',(await ai('frame').innerText()).includes('棕褐色斑块（中央）'))
    await ai('inspect').click();await ai('zoom').waitFor()
    check('same-region',await ai('zoom').evaluate(async e=>{await e.decode();return e.naturalWidth>0&&e.naturalWidth===document.querySelector('[data-testid=ai-panel] .vision-thumb img').naturalWidth}))
    check('review-cue',await ai('findings').isVisible())
    check('note-required',await ai('save').isDisabled())
    await ai('opinion').selectOption('CORRECT')
    await ai('note').fill('过短')
    check('short-note',await ai('save').isDisabled())
    await ai('note').fill('图一存在阴影，需补充侧面照片。')
    await layout('review')
    await submit('feedback','save',200)
    await ai('reviewed').or(reveal).first().waitFor()
    if(await reveal.isVisible())await reveal.click()
    check('feedback',(await ai('reviewed').innerText()).includes('需要纠正'))
    await page.reload();await idle();await open();await expand()
    check('no-auto-reveal',await reveal.isVisible()&&!await ai('frame').count())
    await reveal.click()
    check('history',await ai('jobs').locator('option').count()===2)
    await ai('inspect').click();await ai('zoom').waitFor()
    check('region-after-reload',(await ai('zoom').getAttribute('src')).startsWith('blob:'))
    check('persisted',(await ai('reviewed').innerText()).includes('补充侧面照片'))
    check('immutable',!await ai('save').count())
    check('no-automatic-decision',!await page.getByTestId('proof-download').count())
    check('no-http',!http.length);check('no-browser-errors',!errors.length)
    fs.writeFileSync(path.join(output,'checks.json'),JSON.stringify({passed:true,simulated:true,provider:"stub",notes,layouts,http,errors},null,2))
  }catch(error){
    await shot('failure').catch(()=>{})
    console.error({http,errors,issue:(await page.locator('[role=alert]').allInnerTexts()).slice(0,3)})
    throw error
  }finally{await browser.close()}
}
run().catch(e=>{console.error(e.message);process.exitCode=1})
