// Local supervisor exercise. Create a fresh identity store only via --fleet-test.
const { chromium } = require('playwright')
const fs = require('node:fs')
const path = require('node:path')
const { randomUUID } = require('node:crypto')
const assert = require('node:assert/strict')

const base = process.env.P1_URL, code = process.env.IAM_SETUP
const root = path.join(process.env.FLEET_REPORT || 'artifacts/fleet', 'browser')
const result = { group:'fleet', simulated:true, passed:false, notes:[], layouts:[], http:[], expected:[], errors:[] }
const password = 'Fleet-Manager-920!', initial = 'Fleet-Temp-916!', changed = 'Fleet-Person-327!'
const clean = value => [code, password, initial, changed].filter(Boolean)
  .reduce((s,t) => s.replaceAll(t,'***'), String(value))
function check(name,ok) {
  assert.ok(ok, name)
  assert.ok(!result.notes.includes(name), 'duplicate '+name)
  result.notes.push(name)
  console.log('PASS',name)
}

async function run() {
  assert.ok(code && base && new URL(base).hostname === '127.0.0.1', 'temporary store required')
  fs.mkdirSync(root, { recursive:true })
  const exe = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe'
  const browser = await chromium.launch({ headless:true, ...(fs.existsSync(exe) ? { executablePath:exe } : {}) })
  try {
    const page = await browser.newPage({ locale:'zh-CN', viewport:{width:1360,height:900} })
    page.setDefaultTimeout(45000)
    let expectConflict = false
    const calls = []
    page.on('pageerror', e => result.errors.push(clean(e.message).slice(0,150)))
    page.on('response', r => {
      if (r.status() < 400) return
      const pair = [r.status(),new URL(r.url()).pathname]
      if (expectConflict && pair[0]===409 && pair[1]==='/fleet/actions') result.expected.push(pair)
      else result.http.push(pair)
    })
    page.on('request', r => {
      if (new URL(r.url()).pathname.startsWith('/fleet/')) calls.push(r)
    })
    const id = key => page.getByTestId(key)
    const iam = key => id('iam-'+key)
    const desk = key => id('fleet-'+key)
    const site = key => desk('site-'+key)
    const task = key => desk('job-'+key)
    const issue = key => desk('alert-'+key)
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
    await page.goto(base,{waitUntil:'domcontentloaded'})
    const admin = 'fleet_admin'
    for (const [name,value] of Object.entries({
      bootstrap:code, username:admin, display:'模拟管理员', password, confirm:password
    })) await iam(name).fill(value)
    await iam('submit').click()
    await iam('self').waitFor()
    for (const [username,role,display] of [
      ['fleet_lead','SUPERVISOR','仓库主管'], ['fleet_pack','PACKER','发货员']
    ]) {
      const created = await page.context().request.post(new URL('/identity/create',base).href, {
        headers:{'X-Workbench':'1','X-User':admin},
        data:{username, display, roles:[role], password:initial, expires_at:null, reason:'多工位协同调度试验'}
      })
      assert.ok(created.ok(),'setup '+username)
    }
    await logout()
    // Hold the first device response until the server has revoked the packer's session.
    // The previous screen must not start the next request while logout is in flight.
    let releaseDevice, captured, checked = 0
    const waiting = new Promise(resolve => { releaseDevice=resolve })
    const ready = new Promise(resolve => { captured=resolve })
    const duringLogout = req => {
      if (['/edge/v1/station','/trial/state'].includes(new URL(req.url()).pathname)) checked++
    }
    const delayedDevice = async route => {
      const response=await route.fetch()
      captured()
      await waiting
      await route.fulfill({response})
    }
    const delayLogout = async route => {
      const response=await route.fetch()
      releaseDevice()
      await page.waitForTimeout(400)
      await route.fulfill({response})
    }
    await page.route('**/lab/device?station=ST-03',delayedDevice)
    await page.route('**/identity/logout',delayLogout)
    await signIn('fleet_pack')
    await Promise.race([ready, page.waitForTimeout(12000).then(()=>{throw Error('device did not start')})])
    page.on('request',duringLogout)
    check('fleet-packer-hidden', !await page.locator('[data-desk=manage]').count() && !await id('fleet').count())
    await logout()
    page.off('request',duringLogout)
    await page.unroute('**/lab/device?station=ST-03',delayedDevice)
    await page.unroute('**/identity/logout',delayLogout)
    check('fleet-logout-in-flight',checked===0)
    await signIn('fleet_lead')
    await page.locator('[data-desk=manage]').click()
    await page.locator('[data-panel=stations]').click()
    await desk('toggle').waitFor()
    check('fleet-opt-in', calls.length===0 && !await desk('sites').count())
    check('fleet-retained', await id('field-reader').isVisible() && await id('live-reader').isVisible())
    await desk('toggle').click()
    await desk('summary').waitFor()
    check('fleet-boundary', await text(desk('source'),'未现场签认') && await text(desk('source'),'WH1'))
    check('fleet-4-stations', await desk('sites').locator('button').count()===4 && await site('ST-04').isVisible() && await site('RC-03').isVisible())
    check('fleet-initial-ready', await text(site('ST-03'),'可派单') && await text(site('RC-02'),'可派单'))
    check('fleet-available-standbys', await text(desk('summary'),'ST-04') && await text(desk('summary'),'RC-03'))
    check('fleet-device-view', await text(desk('focus'),'心跳') && await text(desk('focus'),'俯拍 正常') && await text(desk('focus'),'扫码枪 正常'))
    const settled = () => page.locator('[data-testid=fleet][aria-busy=false]').waitFor()
    async function post(button,expected=200) {
      expectConflict = expected===409
      const [resp] = await Promise.all([
        page.waitForResponse(r => new URL(r.url()).pathname==='/fleet/actions'),
        button.click()
      ])
      assert.equal(resp.status(), expected, 'command status '+resp.status()+' '+clean((await resp.text()).slice(0,180)))
      await settled()
      expectConflict = false
      return resp.json()
    }
    async function signal(value) {
      await desk('scenario').selectOption(value)
      return post(desk('apply'))
    }
    async function because(note) {
      await desk('reason').fill(note)
      await desk('confirm').check()
      return post(desk('submit'))
    }
    const layouts = async p => {
      for (const width of [1360,768,360,320]) {
        await page.setViewportSize({ width, height:900 })
        const overflow = await id('fleet').evaluate(el => Math.max(
          document.documentElement.scrollWidth-innerWidth, el.scrollWidth-el.clientWidth,
          ...Array.from(el.querySelectorAll('input,button,select'), node =>
            Math.max(Math.ceil(node.getBoundingClientRect().right-innerWidth),node.scrollWidth-node.clientWidth))
        ))
        result.layouts.push({p,width,overflow})
        check('fleet-'+p+'-'+width,overflow<=1)
        if (width===1360 || width===360) {
          assert.equal(await page.locator('input[type=password]').count(),0)
          await id('fleet').screenshot({path:path.join(root,p+'-'+width+'.png'),animations:'disabled'})
        }
      }
      await page.setViewportSize({width:1360,height:900})
    }

    const ship = 'BOX-031', returned = 'BACK-021'
    await desk('parcel').fill('!!')
    check('fleet-bad-label', await desk('assign').isDisabled())
    await desk('parcel').fill(ship)
    const first = await post(desk('assign'))
    check('fleet-created',first.jobs.length===1 && await text(task(ship),'待开录'))
    await desk('parcel').fill('BOX-032')
    check('fleet-occupied', await desk('assign').isDisabled())
    await site('RC-02').click()
    check('fleet-selection-reset', await desk('parcel').inputValue()==='' && await text(desk('focus'),'退货主台'))
    await desk('parcel').fill(ship)
    check('fleet-cross-role-duplicate', await desk('assign').isDisabled() && await text(desk('guidance'),'已有任务'))
    await desk('parcel').fill(returned)
    const drop = async route => {
      const result = await route.fetch()
      assert.equal(result.status(),200)
      await route.abort('failed')
    }
    await page.route('**/fleet/actions',drop)
    await desk('assign').click()
    await desk('uncertain').waitFor()
    check('fleet-retry-lock', await desk('assign').isDisabled() && await desk('apply').isDisabled())
    await page.unroute('**/fleet/actions',drop)
    const replay = await post(desk('retry'))
    const sent = calls.filter(r=>r.method()==='POST')
    check('fleet-retry-identical', sent.at(-2).postData()===sent.at(-1).postData() && replay.replayed===true)
    check('fleet-retry-single', replay.jobs.length===2 && await text(desk('notice'),'没有重复办理'))
    check('fleet-parallel-types', await text(task(ship),'ST-03') && await text(task(returned),'RC-02'))
    check('fleet-same-kind-standby', await text(task(ship),'转派至 ST-04') && await text(task(returned),'转派至 RC-03'))
    await layouts('board')
    await post(task(ship).getByTestId('fleet-start'))
    check('fleet-capturing', await text(task(ship),'模拟录制中') && !await task(ship).getByTestId('fleet-transfer').count())
    await post(task(returned).getByTestId('fleet-start'))
    await site('ST-03').click()
    await signal('CAMERA')
    check('fleet-isolated-interruption', await text(task(ship),'中断待核对') && await text(task(returned),'模拟录制中'))
    check('fleet-hold-no-move', !await task(ship).getByTestId('fleet-transfer').count() && !await task(ship).getByTestId('fleet-start').count())
    check('fleet-camera-stop', await text(site('ST-03'),'摄像头故障') && await text(desk('focus'),'俯拍 异常'))
    check('fleet-incident-summary', await text(desk('summary'),'ST-03') && !await text(desk('summary'),'暂无异常'))
    await desk('hold').click()
    await desk('reason').fill('太短')
    check('fleet-review-locked', await desk('submit').isDisabled() && await desk('confirm').isDisabled())
    await desk('reason').fill('已核对原记录')
    await desk('confirm').check()
    await desk('reason').fill('改动后须重新核对')
    check('fleet-review-reconfirm', !await desk('confirm').isChecked() && await desk('submit').isDisabled())
    await because('实物和原记录已核对，无重复办理')
    check('fleet-reviewed', await text(task(ship),'待开录') && await task(ship).getByTestId('fleet-start').isDisabled())
    await task(ship).getByTestId('fleet-transfer').click()
    check('fleet-confirm-destination', await text(desk('review'),'ST-03 → ST-04'))
    const moved = await because('主台画面异常，已核实备用台空闲')
    check('fleet-moved', await text(task(ship),'ST-04') && await text(desk('focus'),'ST-04') &&
      moved.jobs.find(j=>j.parcel===ship).id===first.jobs[0].id)
    check('fleet-no-bounce', await task(ship).getByTestId('fleet-transfer').isDisabled())
    await post(task(ship).getByTestId('fleet-start'))
    await post(task(ship).getByTestId('fleet-finish'))
    check('fleet-resumed-on-spare', !await task(ship).count() && await text(task(returned),'模拟录制中'))
    await site('RC-02').click()
    await signal('BACKLOG')
    check('fleet-warning-not-interruption', await text(task(returned),'模拟录制中') && await text(site('RC-02'),'待核验积压'))
    const finished = await post(task(returned).getByTestId('fleet-finish'))
    check('fleet-warning-finish', finished.jobs.every(j=>j.stage==='DONE') && !await task(returned).count())
    await desk('tab-alerts').click()
    const camera = issue('ST-03-CAMERA'), backlog = issue('RC-02-BACKLOG')
    check('fleet-alerts-visible', await text(camera,'停机') && await text(backlog,'预警'))
    await post(camera.getByTestId('fleet-claim'))
    check('fleet-owner',await text(camera,'fleet_lead'))
    check('fleet-live-no-close', await camera.getByTestId('fleet-close').isDisabled())
    await layouts('alerts')
    await camera.getByTestId('fleet-find').click()
    await signal('NORMAL')
    check('fleet-recovery-pending', await text(camera,'待复核') && await text(site('ST-03'),'暂停接单'))
    await camera.getByTestId('fleet-close').click()
    await because('已复测俯拍和侧拍画面，工位正常')
    check('fleet-stop-resolved', !await camera.count() && await text(site('ST-03'),'可派单'))
    await backlog.getByTestId('fleet-find').click()
    await post(backlog.getByTestId('fleet-claim'))
    await signal('NORMAL')
    await backlog.getByTestId('fleet-close').click()
    await because('待核验清单已逐一核实')
    check('fleet-no-active-alerts', await desk('empty').isVisible() && await text(desk('closed'),'2'))
    await desk('tab-history').click()
    check('fleet-audit', await id('fleet-event').count()>=2 && await text(id('fleet'),'待核验清单已逐一核实'))

    await desk('tab-alerts').click()
    await site('ST-04').click()
    const paused = await signal('OFFLINE')
    const pausedHeartbeat = paused.stations.find(s=>s.station==='ST-04').heartbeat
    const offline = issue('ST-04-OFFLINE')
    await offline.waitFor()
    check('fleet-heartbeat-timeout', await text(site('ST-04'),'离线') && await text(offline,'心跳超时'))
    const poll = await page.waitForResponse(r => new URL(r.url()).pathname==='/fleet/state')
    const repeated = await poll.json()
    check('fleet-frozen-heartbeat', repeated.stations.find(s=>s.station==='ST-04').heartbeat===pausedHeartbeat)
    check('fleet-merged-alert', repeated.alerts.filter(a=>!a.closed && a.station==='ST-04').length===1 &&
      repeated.alerts.find(a=>a.code==='OFFLINE' && !a.closed).count>=2)
    await post(offline.getByTestId('fleet-claim'))
    await signal('NORMAL')
    await offline.getByTestId('fleet-close').click()
    await because('连接已恢复，复验心跳与设备正常')
    check('fleet-reconnected',await text(site('ST-04'),'可派单') && await desk('empty').isVisible())

    // A concurrent manager command dispatches a job just before this command reaches the repository.
    await desk('tab-jobs').click()
    const compete = async route => {
      const cmd = route.request().postDataJSON()
      const other = await page.context().request.post(new URL('/fleet/actions',base).href,{
        headers:{'X-Workbench':'1','X-User':'fleet_lead'},
        data:{...cmd,id:randomUUID().replaceAll('-',''),station:'RC-03',parcel:'BACK-099'}
      })
      assert.equal(other.status(),200)
      await route.continue()
    }
    await page.route('**/fleet/actions',compete)
    await desk('parcel').fill('BOX-099')
    const refused = await post(desk('assign'),409)
    await page.unroute('**/fleet/actions',compete)
    check('fleet-stale-no-overwrite', refused.code==='FLEET_STALE' && !await task('BOX-099').count())
    await desk('refresh').click()
    await task('BACK-099').waitFor()
    check('fleet-refresh-reconciles', !await task('BOX-099').count() && await text(task('BACK-099'),'RC-03'))
    await desk('toggle').click()
    check('fleet-collapsed', !await desk('sites').count())
    await desk('toggle').click()
    await task('BACK-099').waitFor()
    check('fleet-reopen',await text(task('BACK-099'),'RC-03'))
    await post(task('BACK-099').getByTestId('fleet-start'))
    await post(task('BACK-099').getByTestId('fleet-finish'))
    // Substitute only the optional feed in the browser. Neither physical device group is connected.
    let state = 'READY'
    const monitor = async route => {
      const response = await route.fetch()
      const board = await response.json()
      board.feed = {at:board.at,state,boot:1,epoch:7,seq:16,busy:false,hold:true,free_mb:4096,
        serial_simulated:true,camera_simulated:false}
      await route.fulfill({response,json:board})
    }
    await page.route('**/fleet/state',monitor)
    await desk('refresh').click()
    await desk('feed').waitFor()
    check('fleet-mixed-feed', await text(desk('feed'),'双路相机真机') && await text(desk('feed'),'扫码称重模拟') &&
      await text(desk('feed'),'中断待核对') && await text(desk('feed'),'连接代次 7'))
    state='UNAVAILABLE'
    await desk('refresh').click()
    await desk('feed').getByText(/状态不可用/).waitFor()
    check('fleet-unknown-feed', !await text(desk('feed'),'真机') && await text(desk('feed'),'无法确认设备来源'))
    await page.unroute('**/fleet/state',monitor)
    await desk('toggle').click()
    const n = calls.length
    await page.waitForTimeout(4600)
    check('fleet-no-background-requests',calls.length===n)
    check('fleet-no-storage', await page.evaluate(ids => {
      const retained = location.href + JSON.stringify(localStorage) + JSON.stringify(sessionStorage)
      return ids.every(id => !retained.includes(id))
    },[ship,returned,first.jobs[0].id]))
    check('fleet-scope',calls.every(r=>new URL(r.url()).origin===new URL(base).origin && ['/fleet/actions','/fleet/state'].includes(new URL(r.url()).pathname)))
    check('fleet-http',result.expected.length===1 && !result.http.length)
    check('fleet-script', !result.errors.length)
    result.passed=true
  } finally {
    fs.writeFileSync(path.join(root,'result.json'), JSON.stringify(result,null,2))
    await browser.close()
  }
}
run().catch(error=>{console.error(clean(error.stack));process.exitCode=1})
