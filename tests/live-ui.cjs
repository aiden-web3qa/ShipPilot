// Continuous station. Exercise supervisor review on the isolated launcher, never a production work area.
const { chromium } = require('playwright')
const fs = require('node:fs')
const path = require('node:path')
const { createHash } = require('node:crypto')
const assert = require('node:assert/strict')

const base = process.env.P1_URL, code = process.env.IAM_SETUP
const home = process.env.LIVE_REPORT || 'artifacts/live'
const root = path.join(home, 'browser')
const result = { group: 'live', simulated: true, passed: false, notes: [], layouts: [], http: [], errors: [] }
const password = 'Live-Admin-Test-921!', initial = 'Live-Temp-785!', changed = 'Live-Test-407!'
const clean = v => [code, password, initial, changed].filter(Boolean)
  .reduce((s, t) => s.replaceAll(t, '***'), String(v))
const sha = bytes => createHash('sha256').update(bytes).digest('hex')
function sample() {
  const bytes = fs.readFileSync(path.join(home, 'run', 'summary.json'))
  const { report } = JSON.parse(bytes)
  assert.equal(report.format, 'station-service/1')
  assert.equal(report.simulated && report.serial_simulated && report.camera_simulated, true)
  assert.equal(report.state, 'STOPPED')
  assert.deepEqual([report.verified, report.blocked, report.interrupted], [2, 2, 0])
  assert.ok(report.recoveries >= 2)
  return { bytes, hash: sha(bytes), report }
}
function check(name, ok) {
  assert.ok(ok, name)
  assert.ok(!result.notes.includes(name), 'duplicate ' + name)
  result.notes.push(name)
  console.log('PASS', name)
}

async function run() {
  assert.ok(code && base && new URL(base).hostname === '127.0.0.1', 'temporary store required')
  const { bytes, hash, report } = sample()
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
    const live = key => id('live-' + key)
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
    const admin = 'live_admin'
    for (const [name, value] of Object.entries({
      bootstrap: code, username: admin, display: '模拟管理员', password, confirm: password
    })) await iam(name).fill(value)
    await iam('submit').click()
    await iam('self').waitFor()
    for (const [username, role, display] of [
      ['live_lead', 'SUPERVISOR', '一号仓主管'], ['live_pack', 'PACKER', '发货员']
    ]) {
      const created = await page.context().request.post(new URL('/identity/create', base).href, {
        headers: { 'X-Workbench': '1', 'X-User': admin },
        data: { username, display, roles: [role], password: initial, expires_at: null, reason: '工位服务记录核验' }
      })
      assert.ok(created.ok(), 'setup ' + username)
    }
    await logout()
    await signIn('live_pack')
    check('live-packer-no-access', !await page.locator('[data-desk=manage]').count() && !await live('reader').count())
    await logout()
    await signIn('live_lead')
    await page.locator('[data-desk=manage]').click()
    await page.locator('[data-panel=stations]').click()
    await live('reader').waitFor()
    check('live-supervisor-access', await live('reader').isVisible())
    check('live-legacy-viewer-retained', await id('field-reader').isVisible())
    const banner = await live('banner').innerText()
    check('live-site-warning', banner.includes('模拟店铺') && banner.includes('未现场签认'))
    check('live-blank-locked', await live('check').isDisabled() && !await live('result').count())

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
    const pick = buffer => live('file').setInputFiles({ name: 'summary.json', mimeType: 'application/json', buffer })
    const verify = async hash => {
      await live('hash').fill(hash)
      await live('check').click()
    }
    const reject = async () => {
      await live('error').waitFor()
      assert.ok(!await live('result').count())
      return await live('error').innerText()
    }
    const layout = async p => {
      for (const width of [1360, 768, 360, 320]) {
        await page.setViewportSize({ width, height: 900 })
        const overflow = await live('reader').evaluate(el => Math.max(
          document.documentElement.scrollWidth - innerWidth, el.scrollWidth - el.clientWidth,
          ...[...el.querySelectorAll('input,button')].map(node => Math.ceil(node.getBoundingClientRect().right - innerWidth))
        ))
        result.layouts.push({ p, width, overflow })
        check('live-' + p + '-' + width, overflow <= 1)
        if (width === 1360 || width === 360) {
          assert.equal(await page.locator('input[type=password]').count(), 0)
          await live('reader').screenshot({ path: path.join(root, p + '-' + width + '.png'), animations: 'disabled' })
        }
      }
      await page.setViewportSize({ width: 1360, height: 900 })
    }

    await pick(bytes)
    check('live-file-alone-locked', await live('check').isDisabled())
    await verify('bad-pin')
    check('live-invalid-pin', (await reject()).includes('64 位'))
    await verify(hash)
    await live('result').waitFor()
    check('live-state-stopped', (await live('state').innerText()).includes('已停止'))
    const sources = await live('sources').innerText()
    check('live-source-labels', sources.includes('扫码与称重使用模拟输入') && sources.includes('双路录像使用模拟输入'))
    const stats = await live('stats').innerText()
    check('live-attempt-counts', [report.attempts, report.verified, report.blocked, report.interrupted]
      .every((n, i) => stats.replace(/\s+/g, '').includes(['试验总数', '已核验', '已拦截', '已中断'][i] + n)))
    const recovery = await live('recovery').innerText()
    check('live-monitoring', recovery.includes('监测 ' + report.polls + ' 轮') &&
      recovery.includes('重连成功 ' + report.recoveries + ' 次') && recovery.includes(report.events + ' 条事件'))
    check('live-history-length', await live('entry').count() === report.rows.length)
    const groups = await live('entry').evaluateAll(rows => rows.map(r => r.dataset.state))
    check('live-history-order', JSON.stringify(groups) === JSON.stringify(report.rows.map(row => row.state)))
    await layout('summary')
    const verified = report.rows.find(row => row.state === 'VERIFIED')
    const blocked = report.rows.find(row => row.state === 'BLOCKED')
    const proof = live('entry').nth(report.rows.indexOf(verified))
    const failure = live('entry').nth(report.rows.indexOf(blocked))
    await proof.locator('summary').click()
    const details = await proof.innerText()
    check('live-proof-identifiers', details.includes(verified.attempt) && details.includes(verified.receipt))
    check('live-proof-content', [verified.top, verified.side, verified.manifest].every(value => value.length === 64 && details.includes(value)))
    check('live-proof-net', verified.net_g === 1800 && details.includes('1800 g'))
    await failure.locator('summary').click()
    const issue = await failure.innerText()
    check('live-blocked-reason', issue.includes(blocked.reason) && issue.includes('未完成核验'))
    check('live-blocked-no-other-receipt', !issue.includes(verified.receipt))
    await layout('proof')
    const wrong = hash.replace(/^./, c => c === 'a' ? 'b' : 'a')
    await live('hash').fill(wrong)
    check('live-pin-edit-hides-result', !await live('result').count())
    await live('check').click()
    check('live-substituted-pin', (await reject()).includes('文件摘要不一致'))
    await verify(hash.toUpperCase())
    await live('result').waitFor()
    check('live-recheck-recovers', !await live('error').count() && !await page.locator('[data-testid=live-entry][open]').count())
    const altered = JSON.parse(bytes)
    altered.report.blocked++
    const alteredBytes = Buffer.from(JSON.stringify(altered))
    await pick(alteredBytes)
    check('live-file-change-hides-result', !await live('result').count())
    await verify(hash)
    check('live-tamper-original-pin', (await reject()).includes('文件摘要不一致'))
    await verify(sha(alteredBytes))
    check('live-tamper-replaced-pin', (await reject()).includes('摘要或签名'))
    const invalidPacket = JSON.parse(bytes)
    invalidPacket.signature = invalidPacket.signature.replace(/^./, c => c === '0' ? '1' : '0')
    const invalid = Buffer.from(JSON.stringify(invalidPacket))
    await pick(invalid)
    await verify(sha(invalid))
    check('live-signature-rejected', (await reject()).includes('摘要或签名'))
    const badJson = Buffer.from('{"report":')
    await pick(badJson)
    await verify(sha(badJson))
    check('live-invalid-json', (await reject()).includes('格式'))
    const oversized = Buffer.alloc(128 * 1024 + 1, 32)
    await pick(oversized)
    await verify(sha(oversized))
    check('live-large-file', (await reject()).includes('128 KiB'))
    await live('clear').click()
    check('live-clear', !await live('error').count() && !await live('result').count()
      && !await live('file').inputValue() && !await live('hash').inputValue() && await live('check').isDisabled())
    const markers = [hash, verified.receipt, verified.attempt, report.head]
    check('live-no-storage', await page.evaluate(keys => {
      const retained = location.href + JSON.stringify(localStorage) + JSON.stringify(sessionStorage)
      return keys.every(k => !retained.includes(k))
    }, markers))
    check('live-no-upload', unexpected === 0)
    check('live-no-http-errors', result.http.length === 0)
    check('live-no-script-errors', result.errors.length === 0)
    result.passed = true
  } finally {
    fs.writeFileSync(path.join(root, 'result.json'), JSON.stringify(result, null, 2))
    await browser.close()
  }
}
run().catch(e => { console.error(clean(e.stack)); process.exitCode = 1 })
