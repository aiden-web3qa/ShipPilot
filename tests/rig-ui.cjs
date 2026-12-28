const { chromium } = require('playwright')
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')

;(async () => {
  const root = path.join(process.env.RIG_REPORT || 'artifacts/rig', 'browser')
  fs.mkdirSync(root, { recursive: true })
  const chrome = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe'
  const browser = await chromium.launch({ headless: true, ...(fs.existsSync(chrome) ? { executablePath: chrome } : {}) })
  const [lead, work] = await Promise.all([1360, 360].map(width => browser.newPage({
    locale: 'zh-CN', viewport: { width, height: 880 }, acceptDownloads: true,
  })))
  const result = { passed: false, simulated: true, notes: [], events: [], layouts: [], errors: [] }
  const id = name => lead.getByTestId('rig-' + name)
  const visible = (name, hasText) => id(name).filter({ hasText }).waitFor()
  const enabled = name => id(name).and(lead.locator(':enabled')).waitFor()
  const btn = (p, name, disabled) => p.getByRole('button', { name, disabled, exact: true })
  const shot = (page, name) => page.screenshot({ path: path.join(root, name + '.png'), fullPage: true, animations: 'disabled' })
  function pass(event, info = {}) {
    result.notes.push({ event, ok: true, info })
    console.log('PASS', event)
  }
  for (const page of [lead, work]) {
    page.setDefaultTimeout(40000)
    page.on('pageerror', error => result.errors.push(error.name))
    page.on('response', r => {
      const endpoint = new URL(r.url()).pathname
      if (endpoint === '/rig/actions' || r.status() >= 400) result.events.push({ endpoint, status: r.status() })
    })
  }

  async function act(name) {
    const [response] = await Promise.all([
      lead.waitForResponse(r => new URL(r.url()).pathname === '/rig/actions'),
      id(name).click(),
    ])
    assert.ok(response.ok(), name + ' returned HTTP ' + response.status())
    const record = await response.json()
    await enabled('refresh')
    assert.equal(await lead.getByRole('alert').count(), 0)
    assert.equal(record.simulated, true)
    assert.equal(record.production_open, false)
    assert.equal(record.field_signed, false)
    return record
  }
  async function ready() {
    await work.getByText('设备就绪，可以扫码', { exact: false }).waitFor()
    await btn(work, '扫码开录', false).waitFor()
    assert.equal(await work.getByTestId('pilot-block').count(), 0)
  }
  async function blocked() {
    await work.getByTestId('pilot-block').filter({ hasText: '设备联调' }).waitFor()
    await btn(work, '扫码开录', true).waitFor()
    assert.equal(await work.getByText('可以扫码', { exact: false }).count(), 0)
  }
  async function switchSite(site) {
    await id('site-' + site).click()
    await enabled('refresh')
    await id('mode').waitFor()
    assert.equal(await id('site-' + site).getAttribute('aria-pressed'), 'true')
  }
  async function arm(n) {
    await id('channels').selectOption(String(n))
    const started = await act('arm')
    assert.equal(started.channels, n)
    assert.ok(started.blocked && started.batch && started.remaining_s > 0 && started.remaining_s <= 900)
    assert.equal(started.io, null)
    assert.equal(started.video, null)
    await visible('mode', '等待校验')
    assert.equal(await id('request').isEnabled(), false)
    return started.batch
  }
  async function trial(group, scenario, passed) {
    await id(group + '-scenario').selectOption(scenario)
    const record = await act(group + '-check')
    const data = record[group]
    assert.equal(data.scenario, scenario)
    assert.equal(data.passed, passed, group + ' ' + scenario + ' ' + data.issues.join(' '))
    await visible(group + '-result', passed ? '通过' : '未通过')
    if (!passed || scenario !== 'NORMAL') assert.equal(await id('request').isEnabled(), false)
    return data.metrics
  }
  async function layouts() {
    await id('io-details').locator('summary').click()
    await id('video-details').locator('summary').click()
    for (const width of [320, 360, 768, 1360]) {
      await lead.setViewportSize({ width, height: 860 })
      const metrics = await lead.evaluate(async () => {
        await document.fonts.ready
        await new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))
        const outside = [...document.querySelectorAll('section.rig button,section.rig select,section.rig summary')]
          .filter(el => el.getBoundingClientRect().right > innerWidth + 1 || el.getBoundingClientRect().left < -1)
          .map(el => el.dataset.testid || el.tagName)
        return { overflow: document.documentElement.scrollWidth - innerWidth, outside,
          open: document.querySelectorAll('section.rig details[open]').length }
      })
      result.layouts.push({ width, ...metrics })
      await shot(lead, 'proof-' + width)
      assert.equal(metrics.open, 2)
      assert.ok(metrics.overflow <= 1)
      assert.deepEqual(metrics.outside, [])
    }
    await id('io-details').locator('summary').click()
    await id('video-details').locator('summary').click()
    pass('expanded-evidence-four-widths')
  }

  try {
    await Promise.all([lead, work].map(p => p.goto(process.env.P1_URL)))
    await id('tab').click()
    await visible('mode', '未启用')
    await btn(work, '工位作业').click()
    await btn(work, '领取班次许可').click()
    await ready()
    const first = await arm(4)
    await blocked()
    await shot(work, 'station-paused')
    await btn(work, '收货台').click()
    await btn(work, '领取班次许可').click()
    await ready()
    await btn(work, '打包台').click()
    await blocked()
    pass('equipment-hold-on-one-station-only')

    await id('video-scenario').selectOption('FRAME_GAP')
    const drift = await trial('io', 'SCALE_DRIFT', false)
    assert.equal(drift.scale_ok, false)
    assert.equal(await id('video-scenario').inputValue(), 'FRAME_GAP')
    const gap = await trial('video', 'FRAME_GAP', false)
    assert.ok(gap.gap_count > 0)
    await visible('count', '0 / 2')
    await shot(lead, 'faults')
    pass('scale-drift-and-frame-gap-prevent-review')

    const successful = await trial('video', 'NORMAL', true)
    assert.equal(successful.streams.length, 4)
    assert.ok(successful.upload_verified && successful.streams.every(s => s.passed))
    const pieces = await trial('io', 'SCAN_SPLIT', true)
    assert.equal(pieces.scanner_ok, true)
    await visible('count', '1 / 2')
    pass('valid-fragment-reassembly-cannot-replace-normal-test')

    const serial = await trial('io', 'NORMAL', true)
    assert.ok(serial.binding_ok && serial.scale_ok && serial.scanner_ok)
    assert.equal(serial.calibration.length, 6)
    await visible('count', '2 / 2')
    await enabled('request')
    await id('io-scenario').selectOption('SCAN_DISCONNECT')
    assert.equal(await id('request').isEnabled(), false)
    await id('io-scenario').selectOption('NORMAL')
    await enabled('request')
    pass('normal-checks-and-unsaved-scenario-guard')
    await layouts()

    const pending = await act('request')
    assert.equal(pending.requester, 'lead')
    await visible('mode', '待另一位主管复核')
    assert.equal(await id('approve').isEnabled(), false)
    await blocked()
    await id('actor').selectOption('both')
    await enabled('approve')
    await shot(lead, 'review')
    const approved = await act('approve')
    assert.equal(approved.approver, 'both')
    assert.equal(approved.batch, first)
    assert.equal(approved.blocked, false)
    await visible('mode', '模拟批准')
    await ready()
    pass('independent-approval-and-live-station-release')

    await switchSite('RC-02')
    await visible('mode', '未启用')
    await arm(2)
    const two = await trial('video', 'NORMAL', true)
    assert.equal(two.streams.length, 2)
    await ready()
    await switchSite('ST-03')
    await visible('mode', '模拟批准')
    await visible('people', '主管甲')
    await visible('people', '主管乙')
    pass('two-channel-return-trial-keeps-outbound-approval')

    const stopped = await act('stop')
    assert.equal(stopped.batch, first)
    assert.ok(stopped.blocked)
    await blocked()
    await visible('mode', '已停用')
    await shot(lead, 'revoked')
    pass('stop-revokes-old-station-access')

    const next = await arm(3)
    assert.notEqual(next, first)
    const three = await trial('video', 'NORMAL', true)
    assert.equal(three.streams.length, 3)
    await visible('count', '1 / 2')
    await blocked()
    await act('stop')
    pass('three-channel-retest-does-not-reuse-prior-results')

    const [download] = await Promise.all([lead.waitForEvent('download'), id('export').click()])
    const target = path.join(root, 'export.json')
    await download.saveAs(target)
    const envelope = JSON.parse(fs.readFileSync(target, 'utf8'))
    const { report } = envelope
    result.fingerprint = (await id('pin').innerText()).trim()
    assert.match(result.fingerprint, /^[0-9a-f]{64}$/)
    assert.equal(envelope.fingerprint, result.fingerprint)
    assert.equal(report.state.station, 'ST-03')
    assert.equal(report.state.batch, next)
    assert.equal(report.state.mode, 'STOPPED')
    assert.equal(report.production_open, false)
    assert.equal(report.field_signed, false)
    assert.equal(report.simulated, true)
    assert.equal(report.events.length, report.state.revision)
    assert.ok(report.events.every(e => e.station === 'ST-03'))
    assert.equal(report.events.filter(e => e.action === 'APPROVE').length, 1)
    assert.equal(Object.values(report.results).filter(r => !r.passed).length, 2)
    assert.ok(envelope.signature && envelope.sha256)
    pass('signed-export-keeps-failed-trials', { revision: report.state.revision })
    await switchSite('RC-02')
    assert.equal(await id('pin').count(), 0)
    assert.deepEqual(result.errors, [])
    assert.deepEqual(result.events.filter(e => e.status >= 400), [])
    pass('no-client-or-http-errors')
    result.passed = true
  } catch (error) {
    await shot(lead, 'failed-rig').catch(() => {})
    await shot(work, 'failed-station').catch(() => {})
    throw error
  } finally {
    fs.writeFileSync(path.join(root, 'result.json'), JSON.stringify(result, null, 2))
    await browser.close()
  }
})().catch(error => { console.error(error); process.exitCode = 1 })
