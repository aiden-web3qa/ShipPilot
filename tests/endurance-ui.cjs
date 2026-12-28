const { chromium } = require('playwright')
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')

;(async () => {
  const root = path.join(process.env.ENDURANCE_REPORT || 'artifacts/endurance', 'browser')
  fs.mkdirSync(root, { recursive: true })
  const chrome = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe'
  const browser = await chromium.launch({ headless: true, ...(fs.existsSync(chrome) ? { executablePath: chrome } : {}) })
  const [lead, work] = await Promise.all([1360, 360].map(width => browser.newPage({
    locale: 'zh-CN', viewport: { width, height: 880 }, acceptDownloads: true,
  })))
  const result = { passed: false, simulated: true, notes: [], events: [], layouts: [], errors: [] }
  const id = name => lead.getByTestId('endurance-' + name)
  const shift = name => lead.getByTestId('shift-' + name)
  const visible = (name, hasText) => id(name).filter({ hasText }).waitFor()
  const btn = (name, disabled) => work.getByRole('button', { name, exact: true, disabled })
  const show = text => work.getByText(text, { exact: false }).first().waitFor()
  const shot = (page, name) => page.screenshot({ path: path.join(root, name + '.png'), fullPage: true, animations: 'disabled' })
  function pass(event, info = {}) {
    result.notes.push({ event, ok: true, info })
    console.log('PASS', event)
  }
  for (const page of [lead, work]) {
    page.setDefaultTimeout(30000)
    page.on('pageerror', error => result.errors.push(error.message.slice(0, 150)))
    page.on('response', response => {
      const endpoint = new URL(response.url()).pathname
      if (['/endurance/actions', '/shift/actions'].includes(endpoint) || response.status() >= 400)
        result.events.push({ endpoint, status: response.status() })
    })
  }
  async function act(name, control = id) {
    const endpoint = control === shift ? '/shift/actions' : '/endurance/actions'
    const [response] = await Promise.all([
      lead.waitForResponse(r => new URL(r.url()).pathname === endpoint),
      control(name).click(),
    ])
    assert.ok(response.ok(), name + ' returned HTTP ' + response.status())
    const record = await response.json()
    await control('refresh').and(lead.locator(':enabled')).waitFor()
    assert.equal(await lead.getByRole('alert').count(), 0)
    if (control === id) {
      assert.equal(record.simulated, true)
      assert.equal(record.production_open, false)
      assert.equal(record.field_signed, false)
    }
    return record
  }
  async function trial(group, scenario, passed) {
    await id(group + '-scenario').selectOption(scenario)
    const record = await act(group + '-run')
    const data = record[group]
    assert.equal(data.scenario, scenario)
    assert.equal(data.passed, passed, group + ' ' + scenario)
    assert.equal(data.metrics.network_verified, false)
    await visible(group + '-result', '· ' + (passed ? '通过' : '未通过'))
    assert.equal(await id('changed').count(), 0)
    return data.metrics
  }
  async function ready() {
    await show('设备就绪，可以扫码')
    await btn('扫码开录', false).waitFor()
    assert.equal(await work.getByTestId('pilot-block').count(), 0)
  }
  async function blocked() {
    await work.getByTestId('pilot-block').waitFor()
    await btn('扫码开录', true).waitFor()
    assert.equal(await work.getByText('可以扫码', { exact: false }).count(), 0)
  }
  async function switchSite(site) {
    await id('site-' + site).click()
    await visible('station', site)
    assert.equal(await id('site-' + site).getAttribute('aria-pressed'), 'true')
  }
  async function layout(group) {
    for (const width of [320, 360, 768, 1360]) {
      await lead.setViewportSize({ width, height: 860 })
      const metrics = await lead.evaluate(async () => {
        await document.fonts.ready
        await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))
        const outside = [...document.querySelectorAll('section.endurance :is(button,select,input,summary)')]
          .filter(el => el.getBoundingClientRect().right > innerWidth + 1 || el.getBoundingClientRect().left < -1)
          .map(el => el.dataset.testid || el.tagName)
        return { overflow: document.documentElement.scrollWidth - innerWidth, outside,
          open: document.querySelectorAll('section.endurance details[open]').length }
      })
      result.layouts.push({ group, width, ...metrics })
      assert.equal(metrics.open, 1)
      assert.ok(metrics.overflow <= 1, group + ' overflow at ' + width)
      assert.deepEqual(metrics.outside, [])
      if ([320, 1360].includes(width)) await shot(lead, group + '-' + width)
    }
    pass(group + '-expanded-at-four-widths')
  }
  try {
    await Promise.all([lead, work].map(p => p.goto(process.env.P1_URL)))
    await id('tab').click()
    await visible('station', 'ST-03')
    await visible('history', '尚无运行记录')
    await btn('订单联调').click()
    await btn('导入首单').click()
    await show('APPLIED')
    await btn('工位作业').click()
    await btn('领取班次许可').click()
    await ready()
    await id('tab-ledger').click()
    const empty = await act('ledger-run')
    assert.equal(empty.ledger.metrics.checked, 0)
    assert.equal(empty.can_alert, false)
    assert.equal(await id('alert').count(), 0)
    await visible('ledger-result', '暂无封存记录')
    pass('empty-station-is-not-verified-or-escalated')

    await id('tab-model').click()
    for (const [field, bad, good] of [['orders', '101', '50'], ['speed', '0', '24'], ['disk', '2.5', '160']]) {
      await id(field).fill(bad)
      await id('invalid').waitFor()
      assert.equal(await id('model-run').isEnabled(), false)
      await id(field).fill(good)
    }
    const model = await trial('model', 'NORMAL', true)
    assert.equal(model.offline_seconds, 86400)
    assert.equal(model.shifts.length, 3)
    assert.ok(model.recovery_new > 0 && model.first_empty_s > 0 && model.pending_bytes === 0)
    assert.equal(model.outage_bytes, model.windows.reduce((sum, win) => sum + win.net_bytes, 0))
    await id('model-details').locator('summary').click()
    await visible('windows', '净消化')
    await layout('model')
    await id('orders').fill('40')
    await id('changed').waitFor()
    await id('orders').fill('50')
    await id('changed').waitFor({ state: 'hidden' })
    pass('parameter-validation-and-24h-recovery-with-new-orders', { recovery: model.recovery_new })

    const slow = await trial('model', 'SLOW_UPLINK', false)
    assert.equal(slow.plan.uplink_mbps, 1)
    assert.ok(slow.pending_bytes > 0 && slow.first_empty_s === null)
    await id('alert').click()
    await visible('confirm', 'ST-03')
    await shot(lead, 'hold-confirmation')
    await id('cancel').click()
    assert.equal(await id('confirm').count(), 0)
    await ready()
    assert.equal(result.events.filter(row => row.endpoint === '/endurance/actions').length, 3)
    pass('simulation-and-cancel-never-hold-station')

    await id('tab-samples').click()
    const gap = await trial('samples', 'MISSING_LINK', false)
    assert.equal(gap.link_covered, false)
    const records = await trial('samples', 'NORMAL', true)
    assert.ok(records.continuous_24h && records.link_covered && records.conserved && records.net_drain_bytes > 0)
    assert.equal(records.recovery_verified_bytes - records.recovery_added_bytes, records.net_drain_bytes)
    await id('samples-details').locator('summary').click()
    await layout('samples')
    await visible('tab-model', '未通过')
    await ready()
    pass('independent-samples-do-not-overwrite-model-failure')

    await id('alert').click()
    const alert = await act('confirm')
    assert.equal(alert.incident.kind, 'BACKLOG')
    assert.equal(alert.can_alert, false)
    assert.equal(await id('alert').count(), 0)
    await visible('incident', '待传持续增长')
    await blocked()
    await shot(work, 'paused')
    await btn('收货台').click()
    await btn('领取班次许可').click()
    await ready()
    await switchSite('RC-02')
    await visible('history', '尚无运行记录')
    assert.equal(await id('incident').count(), 0)
    await id('tab-model').click()
    await id('actor').selectOption('both')
    await visible('station', 'RC-02')
    const other = await trial('model', 'NORMAL', true)
    assert.notEqual(other.outage_bytes, model.outage_bytes)
    await visible('history', '主管乙')
    await btn('打包台').click()
    await blocked()
    pass('manual-hold-only-affects-one-station')

    await shift('tab').click()
    await shift('incident').filter({ hasText: '待传持续增长' }).waitFor()
    const claimed = await act('claim', shift)
    assert.equal(claimed.incident.id, alert.incident.id)
    await shift('scenario').selectOption('NORMAL')
    const check = await act('check', shift)
    assert.equal(check.incident.check.passed, true)
    assert.equal(await shift('resume').isEnabled(), false)
    await shift('actor').selectOption('both')
    await act('resume', shift)
    await ready()
    await id('tab').click()
    await visible('station', 'ST-03')
    assert.equal(await id('incident').count(), 0)
    assert.equal(await id('alert').count(), 0)
    await visible('tab-model', '未通过')
    await id('model-scenario').selectOption('NORMAL')
    assert.equal(await id('speed').inputValue(), '24')
    await trial('model', 'NORMAL', true)
    pass('independent-supervisor-releases-without-replaying-alarm')

    await btn('扫码开录').click()
    await show('双路录制中')
    await btn('回放称量').click()
    await show('2,280 g')
    await btn('记录分项').click()
    await show('1,800 g')
    await btn('封箱').click()
    await show('本地封存完成')
    await id('tab-ledger').click()
    await id('refresh').click()
    await id('stale').waitFor()
    const pending = await act('ledger-run')
    assert.equal(pending.ledger.metrics.pending, 1)
    assert.equal(pending.ledger.metrics.checked, 1)
    assert.equal(pending.can_alert, true)
    await visible('ledger-details', '待核验')
    await id('alert').click()
    await visible('escalation', '重新对账通过')
    const pendingHold = await act('confirm')
    assert.equal(pendingHold.incident.kind, 'BACKLOG')
    await blocked()
    await btn('封存与签收').click()
    await btn('上传并核验').click()
    await work.getByText('验签通过', { exact: true }).first().waitFor({ timeout: 60000 })
    await id('refresh').click()
    await id('stale').waitFor()
    assert.equal(await id('alert').count(), 0)
    await shift('tab').click()
    const pendingClaim = await act('claim', shift)
    assert.equal(pendingClaim.incident.id, pendingHold.incident.id)
    await shift('scenario').selectOption('NORMAL')
    await act('check', shift)
    await shift('actor').selectOption('both')
    const [denied] = await Promise.all([
      lead.waitForResponse(r => new URL(r.url()).pathname === '/shift/actions'),
      shift('resume').click(),
    ])
    assert.equal(denied.status(), 409)
    assert.equal((await denied.json()).code, 'LEDGER_REQUIRED')
    result.events.findLast(e => e.endpoint === '/shift/actions').expected = 'LEDGER_REQUIRED'
    await lead.getByRole('alert').filter({ hasText: '重新对账' }).waitFor()
    await shot(lead, 'resume-needs-ledger')
    pass('supervisor-cannot-resume-without-reconciling-uploaded-order')

    await id('tab').click()
    await id('tab-ledger').click()
    await id('stale').waitFor()
    const verified = await act('ledger-run')
    assert.ok(verified.ledger.passed && !verified.ledger_stale)
    assert.equal(verified.ledger.metrics.verified, 1)
    assert.equal(verified.ledger.metrics.differences, 0)
    assert.equal(verified.ledger.metrics.rows[0].id, pending.ledger.metrics.rows[0].id)
    assert.ok(verified.ledger.metrics.bytes > 0)
    await visible('ledger-details', '已核验')
    await layout('ledger')
    pass('shared-ledger-rechecks-same-order-after-upload')
    await shift('tab').click()
    await shift('actor').selectOption('both')
    await act('resume', shift)
    await btn('工位作业').click()
    await ready()
    await id('tab').click()
    await visible('station', 'ST-03')
    assert.equal(await id('incident').count(), 0)
    pass('supervisor-releases-after-reconciliation')

    const [download] = await Promise.all([lead.waitForEvent('download'), id('export').click()])
    const target = path.join(root, 'export.json')
    await download.saveAs(target)
    const envelope = JSON.parse(fs.readFileSync(target, 'utf8'))
    const { report } = envelope
    result.fingerprint = (await id('pin').innerText()).trim()
    assert.match(result.fingerprint, /^[0-9a-f]{64}$/)
    assert.equal(envelope.fingerprint, result.fingerprint)
    assert.equal(report.state.station, 'ST-03')
    assert.equal(report.production_open, false)
    assert.equal(report.field_signed, false)
    assert.equal(report.simulated, true)
    assert.equal(report.events.length, report.state.revision)
    assert.ok(report.events.every(e => e.station === 'ST-03'))
    assert.equal(report.events.filter(e => e.action === 'ALERT').length, 2)
    assert.equal(Object.keys(report.results).length, report.events.length - 2)
    assert.ok(Object.values(report.results).some(r => !r.passed && r.scenario === 'SLOW_UPLINK'))
    assert.ok(envelope.signature && envelope.sha256)
    await switchSite('RC-02')
    assert.equal(await id('pin').count(), 0)
    pass('station-scoped-signed-export-includes-failures', { revision: report.state.revision })
    assert.deepEqual(result.errors, [])
    assert.deepEqual(result.events.filter(row => row.status >= 400 && !row.expected), [])
    pass('no-client-or-unexpected-http-errors')
    result.passed = true
  } catch (error) {
    await shot(lead, 'failed-endurance').catch(() => {})
    await shot(work, 'failed-station').catch(() => {})
    throw error
  } finally {
    fs.writeFileSync(path.join(root, 'result.json'), JSON.stringify(result, null, 2))
    await browser.close()
  }
})().catch(error => { console.error(error); process.exitCode = 1 })
