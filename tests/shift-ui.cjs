const { chromium } = require('playwright')
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')

;(async () => {
  const root = path.join(process.env.SHIFT_REPORT || 'artifacts/shift', 'browser')
  fs.mkdirSync(root, { recursive: true })
  const chrome = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe'
  const browser = await chromium.launch({ headless: true, ...(fs.existsSync(chrome) ? { executablePath: chrome } : {}) })
  const [lead, work] = await Promise.all([1360, 360].map(width =>
    browser.newPage({ locale: 'zh-CN', viewport: { width, height: 860 }, acceptDownloads: true })))
  const result = { passed: false, simulated: true, notes: [], events: [], layouts: [], errors: [] }
  const id = name => lead.getByTestId('shift-' + name)
  const button = (p, name, disabled) => p.getByRole('button', { name, exact: true, disabled })
  const text = (name, hasText) => id(name).filter({ hasText }).waitFor()
  const shot = (p, name) => p.screenshot({ path: path.join(root, name + '.png'), fullPage: true, animations: 'disabled' })
  const pass = (event, info = {}) => {
    result.notes.push({ event, ok: true, info })
    console.log('PASS', event)
  }
  for (const page of [lead, work]) {
    page.setDefaultTimeout(20000)
    page.on('pageerror', error => result.errors.push(error.name))
    page.on('response', response => {
      const endpoint = new URL(response.url()).pathname
      if (endpoint === '/shift/actions' || response.status() >= 400) {
        result.events.push({ endpoint, status: response.status() })
      }
    })
  }
  async function switchActor(user) {
    await id('actor').selectOption(user)
    await id('alert').waitFor()
    assert.equal(await id('actor').inputValue(), user)
  }
  async function act(name) {
    const [response] = await Promise.all([
      lead.waitForResponse(r => new URL(r.url()).pathname === '/shift/actions'),
      id(name).click(),
    ])
    assert.ok(response.ok(), name + ' HTTP ' + response.status())
    const data = await response.json()
    await id('refresh').and(lead.locator(':enabled')).waitFor()
    assert.equal(await lead.getByRole('alert').count(), 0)
    return data
  }
  async function stationBlocked() {
    await work.getByTestId('pilot-block').waitFor()
    await button(work, '扫码开录', true).waitFor()
    assert.equal(await work.getByText('可以扫码', { exact: false }).count(), 0)
  }
  async function stationReady() {
    await work.getByText('设备就绪，可以扫码', { exact: false }).waitFor()
    await button(work, '扫码开录', false).waitFor()
    assert.equal(await work.getByTestId('pilot-block').count(), 0)
  }
  async function layouts() {
    await id('result').locator('summary').click()
    await id('step-S01').locator('summary').click()
    await id('step-S07').locator('summary').click()
    for (const width of [320, 360, 768, 1360]) {
      await lead.setViewportSize({ width, height: 850 })
      const metrics = await lead.evaluate(async () => {
        await document.fonts.ready
        await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))
        const overflow = document.documentElement.scrollWidth - innerWidth
        const outside = [...document.querySelectorAll('section.shift button,section.shift select')]
          .filter(el => el.getBoundingClientRect().right > innerWidth + 1 || el.getBoundingClientRect().left < -1)
          .map(el => el.dataset.testid)
        return { overflow, outside, open: document.querySelectorAll('section.shift details[open]').length }
      })
      result.layouts.push({ width, ...metrics })
      await shot(lead, 'check-' + width)
      assert.equal(metrics.open, 3)
      assert.ok(metrics.overflow <= 1, 'document overflow ' + width)
      assert.deepEqual(metrics.outside, [])
    }
    pass('expanded-check-and-archive-at-four-widths')
  }
  try {
    await Promise.all([lead, work].map(p => p.goto(process.env.P1_URL)))
    await id('tab').click()
    await text('blocked', '值守未拦截')
    await text('owner', '主管甲')
    await text('chain', '模拟通过')
    for (let i = 1; i <= 7; i++) {
      await id('step-S0' + i).locator('summary strong').filter({ hasText: /^通过$/ }).waitFor()
    }
    assert.equal(await lead.locator('[data-testid^=shift-step-]').count(), 7)
    pass('archive-seven-steps')
    await button(work, '工位作业').click()
    await button(work, '领取班次许可').click()
    await stationReady()

    await id('kind').selectOption('CAMERA')
    const opened = await act('alert')
    await text('blocked', '告警中')
    await text('incident', '主路停写')
    await stationBlocked()
    await shot(work, 'station-stopped')
    await button(work, '收货台').click()
    await button(work, '领取班次许可').click()
    await stationReady()
    await button(work, '打包台').click()
    await stationBlocked()
    pass('alert-blocks-only-affected-station-in-other-window')

    await act('claim')
    await id('scenario').selectOption('MAIN_STOP')
    const failed = await act('check')
    await text('result', '复测未通过')
    assert.equal(failed.incident.check.passed, false)
    assert.equal(await id('resume').isEnabled(), false)
    await stationBlocked()
    pass('bad-main-stream-prevents-restart')
    await layouts()
    await id('scenario').selectOption('NORMAL')
    const first = await act('check')
    await text('result', '模拟复测通过')
    assert.ok(first.incident.check.metrics.boundary_ok && first.incident.check.metrics.binding_ok)
    assert.equal(await id('resume').isEnabled(), false)
    pass('owner-cannot-self-approve')
    const merged = await act('alert')
    assert.equal(merged.incident.id, opened.incident.id)
    assert.equal(merged.incident.at, opened.incident.at)
    assert.equal(merged.incident.times, 2)
    assert.equal(merged.incident.check, null)
    if (!merged.incident.claimed) await act('claim')
    await id('scenario').selectOption('NORMAL')
    await act('check')
    await text('result', '模拟复测通过')
    pass('same-incident-requires-new-check')
    await switchActor('both')
    assert.equal(await id('check').isEnabled(), false)
    await shot(lead, 'independent-review')
    await act('resume')
    await text('blocked', '值守未拦截')
    await stationReady()
    pass('independent-supervisor-restores-training')

    await switchActor('lead')
    await act('handover')
    await text('blocked', '交接中')
    assert.equal(await id('accept').isEnabled(), false)
    await stationBlocked()
    await act('cancel')
    await stationReady()
    pass('handover-pauses-until-withdrawn')
    await id('kind').selectOption('BINDING')
    await act('alert')
    await act('claim')
    await act('check')
    await text('result', '模拟复测通过')
    await act('handover')
    await switchActor('both')
    await shot(lead, 'handover')
    const taken = await act('accept')
    await text('owner', '主管乙')
    assert.equal(taken.incident.claimed, null)
    assert.equal(taken.incident.check, null)
    await stationBlocked()
    await act('claim')
    await act('check')
    await text('result', '模拟复测通过')
    assert.equal(await id('resume').isEnabled(), false)
    await switchActor('lead')
    await act('resume')
    await stationReady()
    pass('new-owner-must-claim-and-recheck')
    await id('site-RC-02').click()
    await text('owner', '主管甲')
    await text('history', '暂无值守记录')
    await id('kind').selectOption('BACKLOG')
    await act('alert')
    await act('claim')
    await id('scenario').selectOption('WRONG_RECEIPT')
    const mismatch = await act('check')
    await text('result', '复测未通过')
    assert.equal(mismatch.incident.check.passed, false)
    await stationReady()
    await id('scenario').selectOption('NORMAL')
    const drained = await act('check')
    await text('result', '模拟复测通过')
    await text('result', '首次清空')
    assert.ok(drained.incident.check.metrics.first_empty_s > 0)
    assert.equal(drained.incident.check.metrics.pending_bytes, 0)
    await switchActor('both')
    await shot(lead, 'backlog')
    await act('resume')
    await text('blocked', '值守未拦截')
    pass('return-backlog-receipt-mismatch-and-clean-replay')
    await id('site-ST-03').click()
    await text('owner', '主管乙')
    await text('history', '确认复工')
    pass('site-history-and-owner-isolation')

    const [download] = await Promise.all([lead.waitForEvent('download'), id('export').click()])
    const file = path.join(root, 'export.json')
    await download.saveAs(file)
    const envelope = JSON.parse(fs.readFileSync(file, 'utf8'))
    const { report } = envelope
    result.fingerprint = (await id('pin').innerText()).trim()
    assert.match(result.fingerprint, /^[0-9a-f]{64}$/)
    assert.equal(envelope.fingerprint, result.fingerprint)
    assert.equal(report.production_open, false)
    assert.equal(report.field_signed, false)
    assert.equal(report.simulated, true)
    assert.equal(report.state.station, 'ST-03')
    assert.equal(report.state.owner, 'both')
    assert.equal(report.state.incident, null)
    assert.equal(report.state.handover, null)
    assert.equal(report.events.filter(e => e.action === 'RESUME').length, 2)
    assert.equal(report.events.length, report.state.revision)
    assert.ok(envelope.signature && envelope.sha256)
    pass('signed-shift-export', { revision: report.state.revision })
    assert.deepEqual(result.errors, [])
    assert.deepEqual(result.events.filter(e => e.status >= 400), [])
    pass('no-client-or-http-errors')
    result.passed = true
  } catch (error) {
    await shot(lead, 'failed-shift').catch(() => {})
    await shot(work, 'failed-station').catch(() => {})
    throw error
  } finally {
    fs.writeFileSync(path.join(root, 'result.json'), JSON.stringify(result, null, 2))
    await browser.close()
  }
})().catch(error => { console.error(error); process.exitCode = 1 })
