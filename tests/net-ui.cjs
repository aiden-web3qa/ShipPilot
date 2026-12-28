// Exercise the authenticated central-workbench view. The four-node fixture never contacts a live station.
const { chromium } = require('playwright')
const fs = require('node:fs')
const path = require('node:path')
const { randomUUID } = require('node:crypto')
const assert = require('node:assert/strict')

const base = process.env.P1_URL, code = process.env.IAM_SETUP
const root = path.join(process.env.NETWORK_REPORT || 'artifacts/network','browser')
const result = { group:'network', simulated:true, passed:false, notes:[], layouts:[], http:[], expected:[], errors:[] }
const password = 'Net-Manager-920!', initial = 'Net-Temp-916!', changed = 'Net-Person-327!'
const clean = value => [code,password,initial,changed].filter(Boolean)
  .reduce((s,t) => s.replaceAll(t,'***'),String(value))
function check(name,ok) {
  assert.ok(ok,name)
  assert.ok(!result.notes.includes(name),'duplicate '+name)
  result.notes.push(name)
  console.log('PASS',name)
}

async function run() {
  assert.ok(code && base && new URL(base).hostname==='127.0.0.1','isolated identity store required')
  fs.mkdirSync(root,{recursive:true})
  const exe = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe'
  const browser = await chromium.launch({ headless:true, ...(fs.existsSync(exe) ? {executablePath:exe} : {}) })
  try {
    const page = await browser.newPage({ locale:'zh-CN', viewport:{width:1360,height:900} })
    page.setDefaultTimeout(45000)
    let expectConflict = false
    const calls = [], activity = []
    const isPulse = req => new URL(req.url()).pathname==='/lab/state' && req.headers()['x-active']==='1'
    page.on('pageerror', e => result.errors.push(clean(e.message).slice(0,150)))
    page.on('response', r => {
      if (r.status()<400) return
      const pair = [r.status(),new URL(r.url()).pathname]
      if (expectConflict && pair[0]===409 && pair[1]==='/network/actions') result.expected.push(pair)
      else result.http.push(pair)
    })
    page.on('request', r => {
      if (new URL(r.url()).pathname.startsWith('/network/')) calls.push(r)
      if (isPulse(r)) activity.push(r)
    })
    const id = k => page.getByTestId(k)
    const iam = k => id('iam-'+k)
    const desk = k => id('net-'+k)
    const site = k => desk('site-'+k)
    const task = k => desk('job-'+k)
    const text = async (locator, fragment) => (await locator.innerText()).includes(fragment)
    const logout = async () => {
      await iam('logout').click()
      await iam('username').waitFor()
    }
    const signIn = async username => {
      await iam('username').fill(username)
      await iam('password').fill(initial)
      await iam('submit').click()
      await iam('new').waitFor()
      await iam('password').fill(initial)
      await iam('new').fill(changed)
      await iam('confirm').fill(changed)
      await iam('submit').click()
      await id('workbench').waitFor()
    }
    const settled = () => page.locator('[data-testid=network][aria-busy=false]').waitFor()
    const refresh = async () => {
      const [response] = await Promise.all([
        page.waitForResponse(r=>new URL(r.url()).pathname==='/network/state'),
        desk('refresh').click(),
      ])
      await settled()
      return response.json()
    }
    const post = async (button,expected=200) => {
      expectConflict = expected===409
      const [resp] = await Promise.all([
        page.waitForResponse(r=>new URL(r.url()).pathname==='/network/actions'),
        button.click(),
      ])
      assert.equal(resp.status(),expected,'command status '+resp.status()+' '+clean((await resp.text()).slice(0,180)))
      await settled()
      expectConflict = false
      return resp.json()
    }
    const layouts = async p => {
      for (const width of [1360,768,360,320]) {
        await page.setViewportSize({ width, height:900 })
        const overflow = await id('network').evaluate(el => Math.max(
          document.documentElement.scrollWidth-innerWidth, el.scrollWidth-el.clientWidth,
          ...Array.from(el.querySelectorAll('input,button,select'), node =>
            Math.max(Math.ceil(node.getBoundingClientRect().right-innerWidth),node.scrollWidth-node.clientWidth))
        ))
        result.layouts.push({p,width,overflow})
        check('net-'+p+'-'+width,overflow<=1)
        if (width===1360 || width===360) {
          assert.equal(await page.locator('input[type=password]').count(),0)
          await id('network').screenshot({path:path.join(root,p+'-'+width+'.png'),animations:'disabled'})
        }
      }
      await page.setViewportSize({width:1360,height:900})
    }
    await page.goto(base,{waitUntil:'domcontentloaded'})
    const admin = 'net_admin', supervisor='net_lead'
    for (const [name,value] of Object.entries({
      bootstrap:code, username:admin, display:'模拟管理员', password, confirm:password,
    })) await iam(name).fill(value)
    await iam('submit').click()
    await iam('self').waitFor()
    const created=await page.context().request.post(new URL('/identity/create',base).href,{
      headers:{'X-Workbench':'1','X-User':admin},
      data:{username:supervisor,display:'仓库主管',roles:['SUPERVISOR'],password:initial,expires_at:null,reason:'跨机调度演练'},
    })
    assert.ok(created.ok(),'setup supervisor')
    const adminHidden=!await id('network').count() && !await page.locator('[data-desk=manage]').count()
    // The first interaction after setup used to issue a keepalive even on the exit control.
    await iam('logout').press('ArrowRight')
    await logout()
    check('net-admin-hidden',adminHidden && activity.length===0)
    await signIn(supervisor)
    await page.locator('[data-desk=manage]').click()
    await page.locator('[data-panel=stations]').click()
    await desk('toggle').waitFor()
    check('net-opt-in',calls.length===0 && !await desk('sites').count())
    check('net-retains-local',await id('fleet-toggle').isVisible() && await id('live-reader').isVisible())
    await desk('toggle').click()
    await desk('summary').waitFor()
    check('net-scope',await text(desk('source'),'未开放生产') && await text(desk('source'),'WH1'))
    check('net-online',await text(desk('source'),'在线 3/4') && await desk('sites').locator('button').count()===4)
    check('net-affected',await text(desk('summary'),'RC-03') && await text(desk('summary'),'未结告警'))
    check('net-bound',await text(desk('focus'),'设备标识') && await text(desk('focus'),'最近心跳'))
    check('net-empty',await desk('empty').isVisible())
    if (process.env.DR_BROWSER==='1') {
      const notes=[], widths=[]
      const verify=(key,ok)=>{assert.ok(ok,key);notes.push(key)}
      let phase='RUNNING'
      const extra = async route => {
        const response=await route.fetch()
        const data=await response.json()
        data.runtime={at:data.at, state:phase, ready:phase==='RUNNING', failures:phase==='DEGRADED'?1:0,
          expires:data.at+(phase==='DEGRADED'?7200:7776000),last_success:data.at-210,next_due:data.at+690}
        await route.fulfill({response,json:data})
      }
      await page.route('**/network/state',extra)
      await site('ST-03').click()
      await desk('parcel').fill('DR-CHECK')
      const panel=desk('runtime')
      for (const [state,label] of Object.entries({
        RUNNING:'服务正常',STARTING:'等待首份备份',STALE:'服务心跳超时',STOPPED:'已停服',
        FAILED:'服务异常',UNKNOWN:'状态待核实',DEGRADED:'备份或巡检异常'
      })) {
        phase=state
        await refresh()
        verify(state,await text(panel,label) && await desk('assign').isDisabled()===(state!=='RUNNING'))
        if (state==='RUNNING' || state==='DEGRADED') {
          verify(state+'-dates',await text(panel,'上次备份') && await text(panel,'证书到期') &&
            await text(panel,'请安排停机轮换')===(state==='DEGRADED'))
          for (const width of [1360,768,360,320]) {
            await page.setViewportSize({width,height:950})
            const overflow=await panel.evaluate(el=>Math.max(el.scrollWidth-el.clientWidth,document.documentElement.scrollWidth-window.innerWidth))
            verify(state+'-'+width,overflow<=1)
            widths.push({state,width,overflow})
            if ([1360,360].includes(width)) await id('network').screenshot({
              path:path.join(root,'service-'+state+'-'+width+'.png'),animations:'disabled'})
          }
          await page.setViewportSize({width:1360,height:900})
        }
      }
      phase='INVALID'
      await refresh()
      verify('invalid',await desk('error').isVisible() && await desk('assign').isDisabled())
      await page.unroute('**/network/state',extra)
      await refresh()
      verify('original',!await panel.count() && await desk('assign').isEnabled())
      fs.writeFileSync(path.join(root,'managed.json'),JSON.stringify({simulated:true,notes,widths},null,2))
    }
    await site('RC-03').click()
    await desk('parcel').fill('OFFLINE-01')
    check('net-offline-block',await text(site('RC-03'),'离线') && await desk('assign').isDisabled() &&
      await text(desk('guidance'),'离线'))
    await site('ST-03').click()
    check('net-change-clears-input',await desk('parcel').inputValue()==='' && await text(desk('focus'),'发货工位'))
    await desk('parcel').fill('!123')
    check('net-invalid-label',await desk('assign').isDisabled() && await text(desk('guidance'),'3 至 40'))
    const ship='NET-031', returned='RC-021'
    await desk('parcel').fill(ship.toLowerCase())
    const first = await post(desk('assign'))
    check('net-assign',first.jobs.length===1 && first.jobs[0].parcel===ship && await text(task(ship),'待领取'))
    await desk('parcel').fill('NET-032')
    check('net-busy',await desk('assign').isDisabled() && await text(desk('guidance'),'在途'))
    await site('RC-02').click()
    await desk('parcel').fill(ship)
    check('net-no-cross-role-repeat',await desk('assign').isDisabled() && await text(desk('guidance'),'已有记录'))
    // The request commits but the browser never receives its acknowledgement.
    const drop = async route => {
      const response = await route.fetch()
      assert.equal(response.status(),200)
      await route.abort('failed')
    }
    await page.route('**/network/actions',drop)
    await desk('parcel').fill(returned)
    await desk('assign').click()
    await desk('uncertain').waitFor()
    check('net-uncertain-lock',await desk('assign').isDisabled() && await task(ship).getByTestId('net-transfer').isDisabled())
    await page.unroute('**/network/actions',drop)
    const replay = await post(desk('retry'))
    const sent = calls.filter(r=>r.method()==='POST')
    check('net-retry-identical',sent.at(-2).postData()===sent.at(-1).postData() && replay.replayed===true)
    check('net-retry-single',replay.jobs.length===2 && await text(desk('notice'),'没有重复办理'))
    const shipMove = task(ship).getByTestId('net-transfer')
    check('net-transfer-target',await text(shipMove,'转派至 ST-04') && await task(returned).getByTestId('net-transfer').isDisabled())
    await layouts('board')
    await shipMove.click()
    check('net-explicit-move',await text(desk('review'),'ST-03 → ST-04'))
    await desk('reason').fill('简短')
    check('net-reason-required',await desk('submit').isDisabled() && await desk('confirm').isDisabled())
    await desk('reason').fill('核对两个发货工位')
    await desk('confirm').check()
    await desk('reason').fill('待领包裹已核对，备用台空闲')
    check('net-reconfirm',!await desk('confirm').isChecked() && await desk('submit').isDisabled())
    await desk('confirm').check()
    const moved = await post(desk('submit'))
    check('net-move',moved.jobs.find(j=>j.parcel===ship).id===first.jobs[0].id &&
      await text(task(ship),'ST-04') && await text(desk('focus'),'ST-04'))
    check('net-independent-return',await text(task(returned),'RC-02') && await text(task(returned),'待领取'))
    await desk('tab-alerts').click()
    const issue=desk('alert-RC-03-OFFLINE')
    check('net-offline-incident',await text(issue,'心跳超时') && await text(issue,'待认领'))
    await issue.getByTestId('net-find').click()
    check('net-inspect-station',await text(desk('focus'),'RC-03') && await text(desk('focus'),'无法反映'))
    await post(issue.getByTestId('net-claim'))
    check('net-claim',await text(issue,supervisor))
    check('net-no-early-close',await issue.getByTestId('net-close').isDisabled())
    await layouts('alerts')
    await desk('tab-events').click()
    check('net-audit',await text(id('network'),'ST-03 → ST-04') && await text(id('network'),'认领告警'))
    await desk('tab-done').click()
    check('net-no-false-receipt',await desk('no-receipts').isVisible())
    await desk('tab-tasks').click()
    await site('ST-03').click()
    // Commit a competing instruction in the same supervisor session just before the original write.
    const compete = async route => {
      const command=route.request().postDataJSON()
      const other=await page.context().request.post(new URL('/network/actions',base).href,{
        headers:{'X-Workbench':'1','X-User':supervisor},
        data:{...command,id:randomUUID().replaceAll('-',''),parcel:'NET-101'},
      })
      assert.equal(other.status(),200)
      await route.continue()
    }
    await page.route('**/network/actions',compete)
    await desk('parcel').fill('NET-100')
    const refused=await post(desk('assign'),409)
    await page.unroute('**/network/actions',compete)
    check('net-stale-revision',refused.code==='NET_STALE' && !await task('NET-100').count())
    await refresh()
    check('net-concurrent-result',await text(task('NET-101'),'ST-03') && !await task('NET-100').count())
    await desk('toggle').click()
    check('net-collapsed',!await desk('sites').count())
    const n=calls.length
    await page.waitForTimeout(3600)
    check('net-no-poll-when-closed',calls.length===n)
    await desk('toggle').click()
    await task(ship).waitFor()
    check('net-reopen',await text(task(ship),'ST-04') && await text(task(returned),'RC-02'))
    // Display-only fixtures for station events that the fixed browser profile cannot emit.
    // The supervisor writes above use the real gateway. Never submit commands for these views.
    let mode='LEASED'
    const fixture = async route => {
      const response=await route.fetch()
      const data=await response.json()
      const job=data.jobs.find(j=>j.parcel===ship)
      const node=data.stations.find(s=>s.station===job.station)
      if (mode==='READ_ONLY') data.writable=false
      else if (mode==='DISABLED') return route.fulfill({response,json:{enabled:false}})
      else if (mode==='BAD_SCOPE') data.warehouse='OTHER'
      else if (mode==='RECOVERED') data.alerts.find(a=>a.station==='RC-03').cleared=true
      else if (mode==='UNBOUND') Object.assign(node,{device:'',last:0,health:'UNBOUND',online:false,ready:false})
      else if (mode==='PENDING') Object.assign(node,{pending:4,job:'',ready:false})
      else {
        job.stage=mode
        if (mode==='DONE') job.receipt='45'.repeat(16)
        if (['RELEASED','DONE'].includes(mode)) Object.assign(node,{job:'',ready:true})
      }
      await route.fulfill({response,json:data})
    }
    await page.route('**/network/state',fixture)
    await refresh()
    check('net-view-leased',await text(task(ship),'工位已领取') && !await shipMove.count())
    mode='CAPTURING'
    await refresh()
    check('net-view-recording',await text(task(ship),'模拟录制中') && !await shipMove.count())
    mode='HOLD'
    await refresh()
    await task(ship).getByTestId('net-hold').click()
    check('net-view-hold',!await shipMove.count() && await text(desk('review'),'核对中断'))
    await desk('cancel').click()
    mode='RELEASED'
    await refresh()
    await task(ship).getByTestId('net-resume').click()
    check('net-view-release',await text(desk('review'),'重新派单') && await text(desk('review'),'ST-04'))
    mode='READ_ONLY'
    await refresh()
    check('net-view-protection',await desk('protected').isVisible() && !await desk('review').count() && await desk('parcel').isDisabled())
    mode='DONE'
    await refresh()
    await desk('tab-done').click()
    check('net-view-receipt',await text(desk('receipt-'+ship),'45'.repeat(16)) && !await task(ship).count())
    await site('ST-04').click()
    mode='UNBOUND'
    await refresh()
    check('net-view-unbound',await text(site('ST-04'),'尚未绑定') && await text(desk('guidance'),'登记工位'))
    mode='PENDING'
    await refresh()
    check('net-view-pending',await text(desk('summary'),'4 条事件') && await text(site('ST-04'),'待补传'))
    mode='RECOVERED'
    await refresh()
    await desk('tab-alerts').click()
    await issue.getByTestId('net-close').click()
    check('net-view-recovered',await text(desk('review'),'复核关闭') && await desk('submit').isDisabled())
    mode='BAD_SCOPE'
    await refresh()
    check('net-view-invalid',await desk('error').isVisible() && await desk('parcel').isDisabled())
    mode='DISABLED'
    await refresh()
    check('net-view-disabled',await desk('disabled').isVisible() && !await desk('sites').count())
    await page.unroute('**/network/state',fixture)
    await refresh()
    check('net-view-restored',await desk('sites').isVisible() && !await desk('disabled').count())
    await desk('toggle').click()
    const privateView=await page.evaluate(ids=>{
      const retained=location.href+JSON.stringify(localStorage)+JSON.stringify(sessionStorage)
      return ids.every(id=>!retained.includes(id))
    },[ship,returned,first.jobs[0].id])
    // A fresh page has no previous activity. Hold an ordinary activity snapshot across
    // logout. It must be cancelled without reviving the old session or touching the new one.
    await page.reload({waitUntil:'domcontentloaded'})
    await desk('toggle').waitFor()
    let captured, release
    const started=new Promise(resolve=>{captured=resolve})
    const held=new Promise(resolve=>{release=resolve})
    const blockPulse=async route=>{
      if (!isPulse(route.request())) return route.continue()
      const response=await route.fetch()
      assert.equal(response.status(),200)
      captured()
      await held
      await route.fulfill({response})
    }
    await page.route('**/lab/state',blockPulse)
    const beforePulse=activity.length
    const aborted=page.waitForEvent('requestfailed',{predicate:isPulse})
    await desk('toggle').press('ArrowRight')
    await Promise.race([started,page.waitForTimeout(12000).then(()=>{throw Error('No authenticated activity')})])
    await logout()
    release()
    await aborted
    await page.unroute('**/lab/state',blockPulse)
    check('net-private',privateView && activity.length===beforePulse+1 && await iam('username').isVisible())
    check('net-gateway-only',calls.every(r=>new URL(r.url()).origin===new URL(base).origin &&
      ['/network/actions','/network/state'].includes(new URL(r.url()).pathname)))
    check('net-http',result.expected.length===1 && !result.http.length)
    check('net-script',!result.errors.length)
    result.passed=true
  } finally {
    fs.writeFileSync(path.join(root,'result.json'),JSON.stringify(result,null,2))
    await browser.close()
  }
}
run().catch(error=>{console.error(clean(error.stack));process.exitCode=1})
