// H01/H02. Exercise supervisor review on the isolated launcher, never a production work area.
const { chromium } = require('playwright')
const fs = require('node:fs')
const path = require('node:path')
const { createHash } = require('node:crypto')
const assert = require('node:assert/strict')

const base = process.env.P1_URL, code = process.env.IAM_SETUP
const home = process.env.FIELD_REPORT || 'artifacts/field'
const root = path.join(home, 'browser')
const result = { group: 'field', simulated: true, passed: false, notes: [], layouts: [], http: [], errors: [] }
const password = 'Field-Admin-Test-921!', initial = 'Field-Temp-785!', changed = 'Field-Test-407!'
const clean = v => [code, password, initial, changed].filter(Boolean)
  .reduce((s, t) => s.replaceAll(t, '***'), String(v))
const sha = bytes => createHash('sha256').update(bytes).digest('hex')
function sample(name, passed) {
  const bytes = fs.readFileSync(path.join(home, name, 'report.json'))
  const packet = JSON.parse(bytes)
  assert.equal(packet.report.passed, passed, 'wrong report fixture')
  assert.equal(packet.report.simulated, true)
  assert.equal(packet.report.camera_simulated, true)
  assert.equal(packet.report.serial_simulated, true)
  return { bytes, hash: sha(bytes), report: packet.report }
}
function check(name, ok) {
  assert.ok(ok, name)
  assert.ok(!result.notes.includes(name), 'duplicate ' + name)
  result.notes.push(name)
  console.log('PASS', name)
}

async function run() {
  assert.ok(code && base && new URL(base).hostname === '127.0.0.1', 'temporary store required')
  const ok = sample('ok', true), failed = sample('failed', false)
  fs.mkdirSync(root, { recursive: true })
  const exe = process.env.CHROME_PATH || 'C:/Program Files/Google/Chrome/Application/chrome.exe'
  const browser = await chromium.launch({ headless: true, ...(fs.existsSync(exe) ? { executablePath: exe } : {}) })
  try {
    const page = await browser.newPage({ locale: 'zh-CN', viewport: { width: 1360, height: 900 } })
    page.setDefaultTimeout(30000)
    page.on('pageerror', e => result.errors.push(clean(e.message).slice(0, 150)))
    page.on('response', r => {
      if (r.status() >= 400) result.http.push([r.status(), new URL(r.url()).pathname])
    })
    const id = key => page.getByTestId(key)
    const iam = key => id('iam-' + key)
    const field = key => id('field-' + key)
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
    await page.goto(base, { waitUntil: 'domcontentloaded' })
    const admin = 'field_admin'
    for (const [name, value] of Object.entries({
      bootstrap: code, username: admin, display: '模拟管理员', password, confirm: password
    })) await iam(name).fill(value)
    await iam('submit').click()
    await iam('self').waitFor()
    for (const [username, role, display] of [
      ['field_lead', 'SUPERVISOR', '一号仓主管'], ['field_pack', 'PACKER', '发货员']
    ]) {
      const created = await page.context().request.post(new URL('/identity/create', base).href, {
        headers: { 'X-Workbench': '1', 'X-User': admin },
        data: { username, display, roles: [role], password: initial, expires_at: null, reason: '单工位模拟报告检查' }
      })
      assert.ok(created.ok(), 'setup ' + username)
    }
    await logout()
    await signIn('field_pack')
    check('field-packer-no-access', !await page.locator('[data-desk=manage]').count() && !await field('reader').count())
    await logout()
    await signIn('field_lead')
    await page.locator('[data-desk=manage]').click()
    await page.locator('[data-panel=stations]').click()
    await field('reader').waitFor()
    check('field-supervisor-access', await field('reader').isVisible())
    const banner = await field('banner').innerText()
    check('field-site-warning', banner.includes('业务演练始终使用模拟数据') && banner.includes('未现场签认'))
    check('field-blank-locked', await field('check').isDisabled() && !await field('result').count())

    // Only periodic session/desk refreshes may go to the local server while reviewing reports.
    let unexpected = 0
    await page.route('**/*', async route => {
      const r = route.request(), u = new URL(r.url())
      const poll = r.method() === 'POST' && u.pathname === '/identity/me' && !u.search && r.postData() === '{}'
      const refresh = r.method() === 'GET' && ['/workbench/handoffs?desk=manage', '/lab/state'].includes(u.pathname + u.search)
      if (u.origin === new URL(base).origin && (poll || refresh)) return route.continue()
      unexpected++
      return route.abort('blockedbyclient')
    })
    const pick = buffer => field('file').setInputFiles({ name: 'report.json', mimeType: 'application/json', buffer })
    const verify = async hash => {
      await field('hash').fill(hash)
      await field('check').click()
    }
    const reject = async () => {
      await field('error').waitFor()
      assert.ok(!await field('result').count())
      return await field('error').innerText()
    }
    const layout = async p => {
      for (const width of [1360, 768, 360, 320]) {
        await page.setViewportSize({ width, height: 900 })
        const overflow = await field('reader').evaluate(el => Math.max(
          document.documentElement.scrollWidth - innerWidth, el.scrollWidth - el.clientWidth,
          ...[...el.querySelectorAll('input,button')].map(node => Math.ceil(node.getBoundingClientRect().right - innerWidth))
        ))
        result.layouts.push({ p, width, overflow })
        check('field-' + p + '-' + width, overflow <= 1)
        if (width === 1360 || width === 360) {
          assert.equal(await page.locator('input[type=password]').count(), 0)
          await field('reader').screenshot({ path: path.join(root, p + '-' + width + '.png'), animations: 'disabled' })
        }
      }
      await page.setViewportSize({ width: 1360, height: 900 })
    }

    await pick(ok.bytes)
    check('field-file-alone-locked', await field('check').isDisabled())
    await verify(ok.hash)
    await field('result').waitFor()
    check('field-ok-verdict', (await field('verdict').innerText()).includes('本次演练通过'))
    const serial = await field('serial').innerText()
    check('field-measured-parcel', serial.includes('OUT-0081') && /2,?280\s*g/.test(serial))
    const camera = await field('camera').innerText()
    check('field-both-first-writes', ok.report.camera.streams.every(row => camera.includes(String(row.first_ms))))
    check('field-receipt', (await field('lane').innerText()).includes(ok.report.lane.evidence.receipt_id))
    await layout('ok')

    await field('hash').fill(failed.hash)
    check('field-pin-edit-hides-result', !await field('result').count())
    await field('check').click()
    check('field-substituted-pin', (await reject()).includes('文件摘要不一致'))
    await verify(ok.hash)
    await field('result').waitFor()
    check('field-correct-pin-recovers', !await field('error').count())
    await pick(failed.bytes)
    check('field-file-change-hides-result', !await field('result').count())
    await verify(failed.hash)
    await field('result').waitFor()
    check('field-failed-verdict', (await field('verdict').innerText()).includes('本次演练未通过'))
    check('field-actionable-issues', (await field('issues').innerText()).trim().length > 4)
    await layout('failed')

    const changedReport = JSON.parse(ok.bytes)
    changedReport.report.passed = false
    const altered = Buffer.from(JSON.stringify(changedReport))
    await pick(altered)
    await verify(ok.hash)
    check('field-changed-file-original-pin', (await reject()).includes('文件摘要不一致'))
    await verify(sha(altered))
    check('field-changed-file-replaced-pin', (await reject()).length > 0)
    const broken = Buffer.from('{"report":')
    await pick(broken)
    await verify(sha(broken))
    check('field-broken-json', (await reject()).length > 0)
    await field('clear').click()
    check('field-clear', !await field('error').count() && !await field('result').count()
      && !await field('file').inputValue() && !await field('hash').inputValue() && await field('check').isDisabled())
    const markers = [ok.hash, failed.hash, ok.report.attempt, failed.report.attempt]
    check('field-no-storage', await page.evaluate(keys => {
      const retained = location.href + JSON.stringify(localStorage) + JSON.stringify(sessionStorage)
      return keys.every(k => !retained.includes(k))
    }, markers))
    check('field-no-upload', unexpected === 0)
    check('field-no-http-errors', result.http.length === 0)
    check('field-no-script-errors', result.errors.length === 0)
    result.passed = true
  } finally {
    fs.writeFileSync(path.join(root, 'result.json'), JSON.stringify(result, null, 2))
    await browser.close()
  }
}
run().catch(e => { console.error(clean(e.stack)); process.exitCode = 1 })
