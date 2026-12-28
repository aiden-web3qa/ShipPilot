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
  const root=page.getByTestId('orders')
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
      const overflow=await page.evaluate(()=>Math.max(document.documentElement.scrollWidth-innerWidth,
        ...[...document.querySelectorAll('.trade .entries,.trade .document,.trade .trade-split')].filter(e=>e.clientWidth).map(e=>e.scrollWidth-e.clientWidth)))
      layouts.push({name,width,overflow})
      if(width===1360||width===360)await shot(name+'-'+width)
      check(name+'-'+width,overflow<=1)
    }
    await page.setViewportSize({width:1360,height:920})
  }
  const shot=name=>page.screenshot({path:path.join(output,name+'.png'),fullPage:true,animations:'disabled',
    mask:[page.locator('input[type=password]')]})
  page.setDefaultTimeout(180000)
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
    await login('manage')
    check('first-setup-protected',await id('generate').isDisabled())
    await layout('start')
    await id('accept').check()
    await action('generate')
    check('full-dataset',(await id('count').innerText()).includes('100,000'))
    check('bounded-page',await id('list').locator('button').count()===20)
    const first=await id('code').innerText()
    await id('next').click();await idle()
    check('next-page',first!==await id('code').innerText())
    await id('prev').click();await idle()
    check('previous-page',first===await id('code').innerText())
    await id('shop').selectOption('2')
    await id('scenario').selectOption('SHADOW')
    await search('')
    check('combined-filters',(await id('detail').innerText()).includes('山货集市')&&(await id('detail').innerText()).includes('阴影'))
    await id('reset').click();await idle()
    await search('SIM-R00000001')
    check('return-tracking',await id('code').innerText()==='MO-00000001')
    check('loss',(await id('weight').innerText()).includes('1,000 g'))
    await id('list').locator('button').first().click();await idle()
    await layout('short')
    await page.setViewportSize({width:360,height:920})
    await id('back').click()
    check('mobile-back',await id('list').isVisible())
    await id('list').locator('button').first().click();await idle()
    check('mobile-order',await id('weight').isVisible())
    await page.setViewportSize({width:1360,height:920})
    await search('MO-99999999')
    check('empty-no-previous',!await id('detail').isVisible()&&await id('total').innerText()==='0 笔')
    await id('desk').click();await idle()
    check('desk-readonly',!await id('new').isVisible())
    await logout()
    await login('service')
    await id('new').click();await id('add').click()
    await id('product-1').selectOption({index:50})
    await layout('basket')
    await action('create')
    const code=await id('code').innerText()
    check('new-id',code==='MO-00100001')
    check('no-service-dispatch',!await id('dispatch').isVisible())
    await logout()
    await login('shipping');await search(code)
    check('hidden-customer',!(await id('detail').innerText()).includes('虚拟客户'))
    await action('dispatch');await action('sign')
    check('carrier',await id('tracking').innerText()==='SIM-S00100001')
    await logout()
    await login('service','service-claim');await search(code)
    await id('after').click();await id('reason').selectOption('SHORT')
    await id('amount').fill('9.99');await action('claim')
    await logout()
    await login('returns');await search(code)
    await id('list').locator('button').first().click();await idle()
    await id('gross').fill('4200');await id('wrap').fill('200');await id('other').fill('10')
    await id('condition').selectOption({label:'缺件'})
    check('calculation',(await id('net').innerText()).includes('3990'))
    await layout('intake')
    await action('receive')
    check('receiver-no-review',!await id('review').isVisible())
    await logout()
    await login('risk');await search(code)
    check('linked-return',(await id('weight').innerText()).includes('3990')&&(await id('weight').innerText()).includes('1,010 g')&&(await id('case').innerText()).includes('缺件'))
    await action('review')
    check('review-final',(await id('case').innerText()).includes('已复核')&&!await id('review').isVisible())
    await page.reload();await idle()
    await search(code)
    check('reload-keeps-result',(await id('case').innerText()).includes('已复核'))
    check('clean-http',!http.length)
    check('clean-browser',!errors.length)
    fs.writeFileSync(path.join(output,'checks.json'),JSON.stringify({simulated:true,passed:true,notes,layouts,http,errors},null,2))
  }catch(error){
    await shot('failure').catch(()=>{})
    console.error({errors,http,message:(await page.locator('.trade .bad').first().innerText({timeout:1000}).catch(()=>''))})
    throw error
  }finally{await browser.close()}
}
run().catch(e=>{console.error(e.message);process.exitCode=1})
