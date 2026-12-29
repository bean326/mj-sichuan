const assert = require('node:assert/strict')
const { spawnSync } = require('node:child_process')
const { readFile } = require('node:fs/promises')
const { setTimeout: delay } = require('node:timers/promises')
const { chromium, webkit, devices } = require(process.env.MJJF_PLAYWRIGHT || 'playwright')

const origin = process.env.MJJF_E2E_ORIGIN
const expectedPlayerOrigin = process.env.MJJF_E2E_EXPECTED_PLAYER_ORIGIN
const password = process.env.MJJF_E2E_PASSWORD
const refereePassword = process.env.MJJF_E2E_REVIEWER_PASSWORD
const specimen = process.env.MJJF_E2E_IMAGE
const cameraSpecimen = process.env.MJJF_E2E_CAMERA_IMAGE
const desktopAlert = process.env.MJJF_E2E_DESKTOP_ALERT
const lanOnly = process.env.MJJF_E2E_LAN_ONLY === '1'
const roster = Array.from({ length: 8 }, (_unused, index) => `${String(index + 1).padStart(3, '0')},选手${index + 1}`).join('\n')
const seats = '1,001,002,003,004\n2,005,006,007,008'
const expectedScans = [
  {hands: [[12, -4, -8, 0], [-2, 6, 0, -4]], cumulative: [[12, -4, -8, 0], [10, 2, -8, -4]], totals: [10, 2, -8, -4]},
  {hands: [[-6, 0, 9, -3], [4, -5, -2, 3]], cumulative: [[-6, 0, 9, -3], [-2, -5, 7, 0]], totals: [-2, -5, 7, 0]},
]

function button(page, text) { return page.getByRole('button', { name: text, exact: true }) }

async function nav(page, name) {
  await page.getByRole('navigation', {name: '后台导航'}).getByRole('button', {name}).click()
}

async function createTournament(admin, name, format, hands, start = '2026-12-06T09:00') {
  await nav(admin, '创建赛事')
  await admin.getByLabel('赛事名称').fill(name)
  await admin.getByLabel('比赛类型').selectOption(format)
  await admin.getByLabel('每局计划副数').fill(hands)
  await admin.getByLabel('计划开赛时间（北京时间）').fill(start)
  await button(admin, '保存赛事').click()
  await admin.getByRole('heading', {name, exact: true}).waitFor()
}

async function countDesktopAlerts() {
  const log = await readFile(desktopAlert, 'utf-8').catch(error => {
    if (error.code !== 'ENOENT') throw error
    return ''
  })
  return log.split(/\r?\n/).filter(line => line === 'popup').length
}

async function waitForDesktopAlert() {
  for (let attempt = 0; attempt < 50; attempt += 1) {
    if (await countDesktopAlerts()) return
    await delay(100)
  }
  assert.fail('Windows launcher did not open a native popup for the pending submission')
}

async function decodePlayerQr(admin) {
  const link = await admin.getByRole('link', {name: '打开选手交分页'}).getAttribute('href')
  const png = await admin.getByAltText('选手交分二维码').getAttribute('src')
  assert.match(png, /^data:image\/png;base64,/)
  const decoded = spawnSync(process.env.MJJF_E2E_OCR_PYTHON, ['-c', [
    'import sys, cv2, numpy as np, zxingcpp',
    'image = cv2.imdecode(np.frombuffer(sys.stdin.buffer.read(), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)',
    'decoded = zxingcpp.read_barcode(image, formats=zxingcpp.BarcodeFormat.QRCode)',
    'print(decoded.text if decoded else "")',
  ].join('\n')], {input: Buffer.from(png.split(',')[1], 'base64'), encoding: 'utf-8', timeout: 10000})
  assert.equal(decoded.status, 0, decoded.error?.message || decoded.stderr)
  assert.equal(decoded.stdout.trim(), link, 'The QR image must decode to the exact current bearer URL')
  assert.match(link, /\/submit\/#[-_\w]+$/)
  if (expectedPlayerOrigin) assert.equal(new URL(link).origin, expectedPlayerOrigin)
  return link
}

async function exerciseManualTournament(admin, player, format) {
  const doubles = format === 'sichuan_doubles_2v2_v1'
  const name = doubles ? '双打两轮测试' : '国标两轮测试'
  const formattedRoster = doubles ? roster.split('\n').map((line, index) => `${line},T${Math.floor(index / 2) + 1},队伍 ${Math.floor(index / 2) + 1}`).join('\n') : roster
  await createTournament(admin, name, format, doubles ? '2' : '16')
  await nav(admin, '选手与排座')
  await admin.getByLabel('粘贴名单', {exact: false}).fill(formattedRoster)
  await button(admin, '预览名单').click()
  await button(admin, '确认保存 8 人').click()
  await admin.getByText('名单已保存。').waitFor()
  for (const round of [1, 2]) {
    if (round > 1) await nav(admin, '选手与排座')
    await admin.getByLabel('当前轮次').selectOption(String(round))
    if (doubles && round === 1) {
      await button(admin, '按种子抽签').click()
    } else {
      const manualSeats = doubles ? '1,001,005,002,006\n2,003,007,004,008' : seats
      await admin.getByLabel('手工排座', {exact: false}).fill(manualSeats)
      await button(admin, '保存手工排座').click()
    }
    await nav(admin, '轮次与扫码')
    await button(admin, round === 1 ? '正式开赛并生成二维码' : '开放本轮并生成二维码').click()
    await player.goto(await decodePlayerQr(admin))
    await player.locator('#competition-name').getByText(name, {exact: true}).waitFor()
    await player.locator('#competition-plan').getByText(`本局计划 ${doubles ? 2 : 16} 副，请按实际成绩交分。`).waitFor()
    await player.locator('#competition-status').getByText(new RegExp(`^第 ${round} 轮 · .+ · 请选择桌号，再手动录分。$`)).waitFor()
    for (const table of [1, 2]) {
      await player.getByLabel('选择桌号').selectOption(String(table))
      const form = player.locator('#manual-form')
      await form.waitFor()
      assert.equal(await button(player, '开启摄像头').isVisible(), false)
      if (doubles) {
        await form.getByLabel('第 1 副 东西队').fill(String(-round))
        await form.getByLabel('第 1 副 南北队').fill(String(round))
        await button(form, '增加一副').click()
        await form.getByLabel('第 2 副 东西队').fill(String(round))
        await form.getByLabel('第 2 副 南北队').fill(String(-round))
        assert.equal(await button(form, '增加一副').isDisabled(), true)
        await form.getByLabel('盘分扣罚 东西队').fill('0.25')
      } else {
        for (const [seat, value] of [['东', '6'], ['南', '6'], ['西', '6'], ['北', '-18']]) {
          await form.getByLabel(`原始比赛分 ${seat}`).fill(value)
        }
      }
      await form.getByLabel('已核对桌号、座位、成绩和裁判扣罚').check()
      const resultUrl = new URL('/api/submit/results', player.url()).href
      let missingReceipt
      if (round === 1 && table === 1) {
        await player.evaluate(({resultUrl, doubles}) => {
          const fetch = window.fetch
          window.fetch = async (url, options) => {
            if (new URL(url, location.href).href !== resultUrl) return fetch(url, options)
            window.fetch = fetch
            const saved = await fetch(url, options)
            window.mjjfMissingReceipt = {status: saved.status, body: await saved.json(), requestId: JSON.parse(options.body).request_id}
            if (doubles) return new Response('{}', {status: 201})
            return {ok: true, json: () => new Promise((_resolve, reject) => {
              if (options.signal?.aborted) reject(options.signal.reason)
              else options.signal?.addEventListener('abort', () => reject(options.signal.reason), {once: true})
            })}
          }
        }, {resultUrl, doubles})
        await button(form, '提交给管理员').click()
        await form.locator('#manual-status.error').getByText('未收到回执，成绩可能已送达。', {exact: false})
          .waitFor({timeout: 15000})
        assert.equal(await button(form, '提交给管理员').isEnabled(), true)
        assert.equal(await player.locator('#competition-receipt').isVisible(), false)
        missingReceipt = await player.evaluate(() => window.mjjfMissingReceipt)
        assert.equal(missingReceipt.status, 201)
        await player.reload({waitUntil: 'domcontentloaded', timeout: 16000})
        await player.getByText('已恢复此轮此桌的草稿。', {exact: false}).waitFor()
        assert.equal(await player.getByLabel('选择桌号').inputValue(), '1')
        const alternate = await player.context().newPage()
        try {
          const wrong = new URL(player.url())
          wrong.hash = 'a'.repeat(43)
          await alternate.goto(wrong.href)
          await alternate.getByText('交分链接已停用或本轮已结束。').waitFor()
          assert.equal(await alternate.locator('#competition-draft').isVisible(), false)
        } finally { await alternate.close() }
        assert.equal(await form.getByLabel(doubles ? '第 2 副 东西队' : '原始比赛分 西').inputValue(), doubles ? '1' : '6')
        if (doubles) assert.equal(await form.getByLabel('盘分扣罚 东西队').inputValue(), '0.25')
        assert.equal(await form.getByLabel('已核对桌号、座位、成绩和裁判扣罚').isChecked(), false)
        assert.equal(await player.locator('#competition-receipt').isVisible(), false)
        await form.getByLabel('已核对桌号、座位、成绩和裁判扣罚').check()
      }
      const sent = player.waitForResponse(response => response.url() === resultUrl && response.request().method() === 'POST')
      await button(form, '提交给管理员').click()
      const response = await sent
      assert.equal(response.status(), missingReceipt ? 200 : 201, await response.text())
      const receipt = await response.json()
      if (missingReceipt) {
        assert.equal(receipt.receipt, missingReceipt.body.receipt)
        assert.equal(response.request().postDataJSON().request_id, missingReceipt.requestId)
      }
      await player.locator('#competition-receipt').getByText(`回执 ${receipt.receipt}`, {exact: false}).waitFor()
      assert.equal(await player.locator('#competition-draft').isVisible(), false)
      const toast = admin.locator('.toast').filter({hasText: `${name} · 第 ${round} 轮 · ${table} 桌`})
      await toast.waitFor({timeout: 5000})
      await button(toast, '打开审核').click()
      const review = admin.locator('#review-panel')
      await review.getByRole('heading', {name: new RegExp(`#${receipt.receipt}`)}).waitFor()
      await review.getByRole('columnheader', {name: doubles ? '盘分' : '标准分', exact: true}).waitFor()
      await button(admin, '采纳为正式成绩').click()
      await admin.getByText('已采纳为正式成绩 v1。').waitFor()
    }
    await nav(admin, '轮次与扫码')
    await button(admin, '确认排名并锁榜').click()
    await admin.getByText(`第 ${round} 轮榜单 v1 已确认。`).waitFor()
  }
  await nav(admin, '排名与导出')
  const link = admin.getByRole('link', {name: '下载榜单 CSV'})
  const response = await admin.request.get(new URL(await link.getAttribute('href'), admin.url()).href)
  assert.equal(response.status(), 200)
  assert.match(await response.text(), doubles ? /队伍编号,队名,场次,盘分/ : /标准分,扣后比赛分/)
  await exerciseHistoricalCorrection(admin, player, doubles ? 'doubles' : 'mcr')
}

async function exerciseHistoricalCorrection(admin, player, mode, originalQr) {
  await nav(admin, '轮次与扫码')
  await admin.getByLabel('当前轮次').selectOption('1')
  await admin.getByText('已锁榜成绩有误？', {exact: true}).click()
  const memo = `核对签字纸表：${mode}`
  await admin.getByLabel('重开原因').fill(memo)
  await button(admin, '重开本轮（仅后台补录）').click()
  await admin.getByText('已重开本轮供后台补录；未开放扫码。').waitFor()
  assert.equal(await admin.getByRole('link', {name: '打开选手交分页'}).count(), 0)
  if (originalQr) {
    await player.goto(originalQr)
    await player.getByText('交分链接已停用或本轮已结束。').waitFor()
  }
  await nav(admin, '排名与导出')
  await admin.getByLabel('查看榜单版本').selectOption('1')
  await admin.getByText('版本 v1 · 已失效，只读存档').waitFor()
  const csv = admin.getByRole('link', {name: '下载所选版本 CSV'})
  const old = await admin.request.get(new URL(await csv.getAttribute('href'), admin.url()).href)
  assert.equal(old.status(), 200)
  assert.match(await old.text(), /,1,本轮,/)
  await nav(admin, '轮次与扫码')
  await button(admin, '更正 1 桌成绩').click()
  const form = admin.getByRole('form', {name: '后台补录成绩'})
  await form.getByRole('heading', {name: /以正式 v1 为底稿更正/}).waitFor()
  if (mode === 'sichuan') {
    assert.equal(await form.getByLabel('第 1 行 东', {exact: true}).inputValue(), '12')
    assert.equal(await form.getByLabel('第 2 行副号', {exact: true}).inputValue(), '3')
    await form.getByLabel('扣罚 1 东', {exact: true}).fill('0.5')
  } else if (mode === 'doubles') {
    assert.equal(await form.getByLabel('第 1 行 东西队', {exact: true}).inputValue(), '-1')
    await form.getByLabel('盘分扣罚 东西队').fill('0.5')
  } else {
    assert.equal(await form.getByLabel('原始比赛分 东').inputValue(), '6')
    await form.getByLabel('裁判扣分 东').fill('7')
  }
  await form.getByLabel('补录或更正原因').fill(memo)
  await form.getByText('已核对桌号、座位、成绩和裁判扣罚').check()
  await button(form, '提交补录待审核').click()
  await admin.getByText('补录已提交，尚未入账。').waitFor()
  const review = admin.locator('#review-panel')
  await review.getByText(`后台补录原因：${memo}`).waitFor()
  await review.getByRole('columnheader', {name: /已有正式原始分/}).waitFor()
  await nav(admin, '轮次与扫码')
  await button(admin, '确认排名并锁榜').click()
  await admin.getByText('本轮仍有待审核的提交或更正申请。').waitFor()
  await nav(admin, /^成绩审核/)
  await review.getByLabel('审核原因（退回和替换必填）').fill('确认以签字表为准。')
  await button(review, '采纳并替换正式成绩').click()
  await admin.getByText('已采纳为正式成绩 v2。').waitFor()
  await nav(admin, '轮次与扫码')
  await button(admin, '确认排名并锁榜').click()
  await admin.getByText('第 1 轮榜单 v2 已确认。').waitFor()
  await admin.getByLabel('当前轮次').selectOption('2')
  await button(admin, '重新确认本轮榜单').click()
  await admin.getByText('第 2 轮榜单 v2 已确认。').waitFor()
  await nav(admin, '排名与导出')
  const official = await admin.request.get(new URL(await admin.getByRole('link', {name: '下载榜单 CSV'}).getAttribute('href'), admin.url()).href)
  assert.equal(official.status(), 200)
  assert.match(official.headers()['content-disposition'], /ranking-round-2-v2\.csv/)
}

async function fillManualScore(page, magnitude) {
  await page.locator('#page-review').waitFor()
  await page.locator('#result-form').evaluate((_form, score) => {
    for (const checkbox of document.querySelectorAll('#hand-options input')) checkbox.checked = true
    for (let hand = 0; hand < 8; hand++) {
      for (const [seat, value] of [score, 0, -score, 0].entries()) {
        for (const [field, amount] of [[`hand-${hand}-${seat}`, value], [`cumulative-${hand}-${seat}`, value * (hand + 1)]]) {
          const input = document.getElementById(field)
          input.value = String(amount)
          input.dispatchEvent(new Event('input', { bubbles: true }))
        }
      }
    }
    for (const [seat, value] of [score * 8, 0, -score * 8, 0].entries()) {
      const input = document.getElementById(`paper-${seat}`)
      input.value = String(value)
      input.dispatchEvent(new Event('input', { bubbles: true }))
    }
    for (const input of document.querySelectorAll('input[id^="penalty-"]')) {
      input.value = ''
      input.dispatchEvent(new Event('input', { bubbles: true }))
    }
  }, magnitude)
}

async function assertRecognized(page, expected) {
  const observed = await page.locator('#result-form').evaluate(form => {
    const value = id => form.querySelector(`#${id}`).value
    const numbers = [...form.querySelectorAll('#hand-options input')].flatMap((input, index) => input.checked ? [index + 1] : [])
    const scores = prefix => numbers.map(number => Array.from({length: 4}, (_unused, seat) => value(`${prefix}-${number - 1}-${seat}`)))
    return {numbers, hands: scores('hand'), cumulative: scores('cumulative'),
      totals: Array.from({length: 4}, (_unused, seat) => value(`paper-${seat}`))}
  })
  const signed = value => value > 0 ? `+${value}` : String(value)
  assert.deepEqual(observed, {numbers: [1, 3], hands: expected.hands.map(row => row.map(signed)),
    cumulative: expected.cumulative.map(row => row.map(signed)), totals: expected.totals.map(signed)})
}

async function confirmScore(page, expectedScan, retryOffline, checkDesktopRetry = false) {
  await page.locator('#penalties-reviewed').check()
  await page.locator('#confirmed').check()
  let offlineRequestId
  if (retryOffline) {
    await page.context().setOffline(true)
    try {
      const attempted = page.waitForRequest(request => new URL(request.url()).pathname === '/api/submit/results')
      await button(page, '提交给管理员').click()
      offlineRequestId = (await attempted).postDataJSON().request_id
      await page.locator('#save-status.error').waitFor()
      await assertRecognized(page, expectedScan)
      assert.equal(await page.locator('#confirmed').isChecked(), true)
    } finally { await page.context().setOffline(false) }
    await page.reload()
    await page.getByText('已恢复此轮此桌的草稿。', {exact: false}).waitFor()
    assert.equal(await page.getByLabel('选择桌号').inputValue(), '1')
    assert.equal(await page.locator('#source-card').isVisible(), false)
    assert.equal(await page.locator('#penalties-reviewed').isChecked(), false)
    assert.equal(await page.locator('#confirmed').isChecked(), false)
    await assertRecognized(page, expectedScan)
    await page.locator('#penalties-reviewed').check()
    await page.locator('#confirmed').check()
  }
  const endpoint = new URL('/api/submit/results', page.url()).href
  const responsePromise = page.waitForResponse(response => response.url() === endpoint)
  await button(page, '提交给管理员').click()
  let response
  try {
    response = await responsePromise
    assert.equal(response.status(), 201)
    if (offlineRequestId) assert.equal(response.request().postDataJSON().request_id, offlineRequestId)
    if (expectedScan) {
      const posted = response.request().postDataJSON()
      assert.deepEqual(posted.handNumbers, [1, 3])
      assert.deepEqual(posted.hands, expectedScan.hands)
      assert.deepEqual(posted.cumulative, expectedScan.cumulative)
      assert.deepEqual(posted.paperTotals, expectedScan.totals)
    }
  } catch (error) {
    const diagnostics = await page.locator('#result-form').evaluate(form =>
      ['#save-status', '#check-status', '#error-list'].map(selector => form.querySelector(selector).textContent).join(' / '))
    throw new Error(`Could not submit score: ${diagnostics}`, {cause: error})
  }
  await page.locator('#competition-receipt').waitFor()
  const receipt = (await page.locator('#competition-receipt').innerText()).match(/第 (\d+) 轮 .* (\d+) 桌：已收到，回执 (\d+)/)
  assert.ok(receipt, 'The page did not display a submission receipt')
  assert.equal(await page.locator('#competition-draft').isVisible(), false)
  if (checkDesktopRetry) {
    await waitForDesktopAlert()
    assert.equal(await countDesktopAlerts(), 1)
    const request = response.request()
    assert.ok(request.headers().authorization)
    const duplicate = await page.evaluate(async ({url, authorization, payload}) => {
      const replay = await fetch(url, {method: 'POST', headers: {Authorization: authorization, 'Content-Type': 'application/json'},
        body: JSON.stringify({...payload, request_id: crypto.randomUUID()})})
      return {status: replay.status, body: await replay.json()}
    }, {url: endpoint, authorization: request.headers().authorization, payload: request.postDataJSON()})
    assert.equal(duplicate.status, 200)
    assert.equal(duplicate.body.receipt, Number(receipt[3]))
    await delay(2400)
    assert.equal(await countDesktopAlerts(), 1, 'The same score opened a second native popup.')
  }
  return {round: Number(receipt[1]), table: Number(receipt[2]), receipt: Number(receipt[3])}
}

async function checkOcrContention(phone, link) {
  const entry = new URL(link)
  const endpoint = new URL('/api/submit/scan', entry).href
  const results = new Set()
  const photo = await readFile(specimen)
  for (let attempt = 0; attempt < 3 && !(results.has(200) && results.has(429)); attempt += 1) {
    await Promise.all(Array.from({length: 12}, async () => {
      const result = await phone.request.post(endpoint, {data: photo, headers: {
        'Authorization': `Bearer ${entry.hash.slice(1)}`, 'Content-Type': 'image/jpeg',
      }})
      const status = result.status()
      assert.ok(status === 200 || status === 429, `Unexpected scan status ${status}`)
      if (status === 429) assert.equal(result.headers()['retry-after'], '2')
      else assert.deepEqual((await result.json()).handNumbers, [1, 3])
      results.add(status)
      await result.dispose()
    }))
  }
  assert.ok(results.has(200) && results.has(429), 'Actual simultaneous OCR must exercise both draft and bounded backpressure')
}

async function checkTableConfirmation(phone, link) {
  const endpoint = new URL('/api/submit/scan', link).href
  const response = await phone.request.post(endpoint, {data: await readFile(specimen), headers: {
    'Authorization': `Bearer ${new URL(link).hash.slice(1)}`, 'Content-Type': 'image/jpeg',
  }})
  assert.equal(response.status(), 200)
  const scan = await response.json()
  await response.dispose()
  const player = await phone.newPage()
  let recognizedTable = 3
  const submissions = []
  try {
    await player.route(endpoint, route => route.fulfill({json: {...scan,
      header: {...scan.header, table: {value: recognizedTable, confidence: 0.75}}}}))
    await player.route(new URL('/api/submit/results', link).href, async route => {
      const payload = route.request().postDataJSON()
      submissions.push(payload)
      await route.fulfill({status: 201, json: {receipt: 999, round: payload.round, table: payload.table}})
    })
    await player.goto(link)
    const dialog = player.getByRole('dialog', {name: '桌号不一致，请确认'})
    const selectedTable = player.getByLabel('选择桌号')
    const confirmed = player.locator('#confirmed')
    const submit = player.locator('#save-result')
    await selectedTable.selectOption('1')
    await player.locator('#image-file').setInputFiles(specimen)
    await dialog.getByText('3 号桌不在本轮可交分名单中', {exact: false}).waitFor()
    assert.equal(await button(dialog, '改用 3 号桌（纸表识别）').count(), 0)
    await button(dialog, '暂不确认').click()
    assert.equal(await confirmed.isDisabled(), true)
    assert.equal(await submit.isDisabled(), true)
    await player.locator('#result-form').dispatchEvent('submit', {cancelable: true})
    await dialog.waitFor()
    assert.equal(submissions.length, 0)

    await player.reload()
    await dialog.waitFor()
    await button(dialog, '确认 1 号桌（当前选择）').click()
    assert.equal(await confirmed.isEnabled(), true)
    assert.equal(await confirmed.isChecked(), false)
    assert.equal(await selectedTable.inputValue(), '1')
    assert.equal(submissions.length, 0)

    recognizedTable = 2
    await selectedTable.selectOption('2')
    await selectedTable.selectOption('1')
    await player.locator('#image-file').setInputFiles(specimen)
    await button(dialog, '改用 2 号桌（纸表识别）').click()
    assert.equal(await selectedTable.inputValue(), '2')
    assert.equal(await player.locator('#table').inputValue(), '2')
    assert.equal(await player.locator('#code-0').inputValue(), '005')
    assert.equal(await confirmed.isChecked(), false)
    assert.equal(await player.locator('#penalties-reviewed').isChecked(), false)
    assert.equal(submissions.length, 0)
    await assertRecognized(player, expectedScans[0])
    await player.locator('#penalties-reviewed').check()
    await confirmed.check()
    await button(player, '提交给管理员').click()
    await player.locator('#competition-receipt').getByText('2 桌：已收到', {exact: false}).waitFor()
    assert.equal(submissions.length, 1)
    assert.equal(submissions[0].table, 2)
  } finally {
    await player.close()
  }
}

async function scanWithPhotoRetry(player, {camera = false, photo = specimen, busy = false, stall = false} = {}) {
  const endpoint = new URL('/api/submit/scan', player.url()).href
  let scans = 0
  await player.evaluate(stall => {
    const fetch = window.fetch
    const schedule = window.setTimeout
    window.mjjfScans = []
    if (stall) window.setTimeout = (callback, ms, ...args) => {
      if (ms !== 30000) return schedule(callback, ms, ...args)
      window.setTimeout = schedule
      return schedule(callback, 250, ...args)
    }
    window.fetch = (url, options) => {
      if (url === '/api/submit/scan') {
        window.mjjfScans.push(options.body)
        if (stall && window.mjjfScans.length === 1) return Promise.resolve({ok: true,
          json: () => new Promise((_resolve, reject) => {
            options.signal.addEventListener('abort', () => reject(options.signal.reason), {once: true})
          })})
      }
      return fetch(url, options)
    }
    window.mjjfRestoreFetch = () => {
      window.fetch = fetch; window.setTimeout = schedule; delete window.mjjfScans; delete window.mjjfRestoreFetch
    }
  }, stall)
  const interrupt = async route => {
    scans += 1
    if (scans === 1 && !stall) {
      await route.fulfill({status: busy ? 429 : 503, json: {error: busy ? '识别繁忙。' : '识别暂时不可用。'},
        headers: busy ? {'Retry-After': '2'} : {}})
    } else await route.continue()
  }
  await player.route(endpoint, interrupt)
  try {
    if (camera) await button(player, '开启摄像头').click()
    else await player.locator('#image-file').setInputFiles(photo)
    const retry = button(player, '重试这张照片')
    await retry.waitFor()
    await player.locator('#scan-status').getByText('照片已暂存在当前页面', {exact: false}).waitFor()
    if (stall) await player.locator('#scan-status').getByText('识别等待超时。', {exact: false}).waitFor()
    assert.equal(await button(player, '手动录分').isEnabled(), true)
    if (busy) assert.equal(await retry.isDisabled(), true)
    if (camera) assert.equal(await player.locator('#camera').evaluate(video => video.srcObject), null)
    const recognized = player.waitForResponse(response => response.url() === endpoint && response.status() === 200)
    await retry.click()
    await recognized
    await player.getByText('扫描完成 · 待复核').waitFor()
    await retry.waitFor({state: 'hidden'})
    const uploads = await player.evaluate(() => ({count: window.mjjfScans.length,
      same: window.mjjfScans[0] === window.mjjfScans[1], size: window.mjjfScans[0]?.size, type: window.mjjfScans[0]?.type}))
    assert.ok(uploads.count === 2 && uploads.same && uploads.size > 0, 'Retry must send the same immutable photo Blob')
    assert.equal(uploads.type, 'image/jpeg')
    assert.ok(uploads.size <= 5 * 1024 * 1024, 'Upload must fit the OCR request limit')
  } finally {
    await player.unroute(endpoint, interrupt)
    await player.evaluate(() => window.mjjfRestoreFetch?.())
  }
}

async function restrictToVenue(context, allowedOrigin, denied, label) {
  const probeUrl = 'https://mjjf-wan-probe.invalid/'
  let probeWasBlocked = false
  await context.route('**/*', async route => {
    const url = new URL(route.request().url())
    if (url.origin === allowedOrigin) return route.fallback()
    if (url.href === probeUrl) probeWasBlocked = true
    else denied.push(`${label}: ${url.origin}${url.pathname}`)
    return route.abort('internetdisconnected')
  })
  if (typeof context.routeWebSocket === 'function') {
    await context.routeWebSocket('**/*', socket => {
      const url = new URL(socket.url())
      const scheme = url.protocol === 'wss:' ? 'https:' : 'http:'
      if (`${scheme}//${url.host}` === allowedOrigin) socket.connectToServer()
      else {
        denied.push(`${label}: ${url.origin}${url.pathname}`)
        return socket.close({code: 1008, reason: 'Only the venue is reachable'})
      }
    })
  }
  const probe = await context.newPage()
  try {
    await assert.rejects(probe.goto(probeUrl, {timeout: 3000}))
    assert.ok(probeWasBlocked, `WAN URL must be blocked by the ${label} test context`)
  } finally {
    await probe.close()
  }
}

async function checkPhonePreview(player) {
  const calls = []
  function record(request) { calls.push(`${request.method()} ${new URL(request.url()).pathname}`) }
  player.on('request', record)
  try {
    await player.goto(`${expectedPlayerOrigin}/connect`)
    await player.getByText(/此设备已连通现场 HTTPS/).waitFor()
    const start = button(player, '检查相机')
    if (!(await start.isEnabled())) {
      await player.getByRole('status').getByText(/当前浏览器无法访问相机/).waitFor()
      assert.ok(calls.every(value => /^GET \/connect(?:\.js|\.css)?$/.test(value)), calls)
      return
    }
    await player.evaluate(() => {
      window.mediaProbe = {calls: 0, mode: 'denied', tracks: []}
      navigator.mediaDevices.getUserMedia = async options => {
        window.mediaProbe.calls += 1
        window.mediaProbe.options = options
        if (window.mediaProbe.mode === 'denied') throw new DOMException('test', 'NotAllowedError')
        if (window.mediaProbe.mode === 'missing') throw new DOMException('test', 'NotFoundError')
        if (window.mediaProbe.mode === 'busy') throw new DOMException('test', 'NotReadableError')
        const canvas = document.createElement('canvas')
        const context = canvas.getContext('2d')
        const draw = () => context.fillRect(0, 0, 40, 40)
        const stream = canvas.captureStream(10)
        window.mediaProbe.tracks = stream.getTracks()
        const timer = setInterval(() => stream.active ? draw() : clearInterval(timer), 60)
        if (window.mediaProbe.mode === 'deferred') await new Promise(resolve => { window.mediaProbe.release = resolve })
        return stream
      }
    })
    assert.equal(await player.evaluate(() => window.mediaProbe.calls), 0)
    for (const [mode, message] of [['denied', /未获相机权限/], ['missing', /未找到可用相机/], ['busy', /无法打开相机/]]) {
      await player.evaluate(mode => { window.mediaProbe.mode = mode }, mode)
      await start.click()
      await player.getByRole('status').getByText(message).waitFor()
    }
    assert.equal(await player.evaluate(() => window.mediaProbe.options.audio), false)
    if (await player.evaluate(() => typeof HTMLCanvasElement.prototype.captureStream === 'function')) {
      await player.evaluate(() => { window.mediaProbe.mode = 'live' })
      await start.click()
      await player.getByRole('status').getByText(/相机预览正常/).waitFor()
      await button(player, '关闭相机').click()
      assert.equal(await player.locator('#preview').evaluate(video => video.srcObject), null)
      assert.ok(await player.evaluate(() => window.mediaProbe.tracks.every(track => track.readyState === 'ended')))
      await player.evaluate(() => { window.mediaProbe.mode = 'deferred' })
      await start.click()
      await player.waitForFunction(() => typeof window.mediaProbe.release === 'function')
      await button(player, '关闭相机').click()
      await player.evaluate(() => window.mediaProbe.release())
      await player.waitForFunction(() => window.mediaProbe.tracks.every(track => track.readyState === 'ended'))
      await player.evaluate(() => { window.mediaProbe.mode = 'live' })
      await start.click()
      await player.getByRole('status').getByText(/相机预览正常/).waitFor()
      await player.evaluate(() => dispatchEvent(new Event('pagehide')))
      assert.ok(await player.evaluate(() => window.mediaProbe.tracks.every(track => track.readyState === 'ended')))
    }
    assert.ok(calls.every(value => /^GET \/connect(?:\.js|\.css)?$/.test(value)), calls)
  } finally {
    player.off('request', record)
  }
}

async function test() {
  const channel = process.env.MJJF_BROWSER_CHANNEL
  const playerEngine = process.env.MJJF_E2E_PLAYER_ENGINE || 'chromium'
  assert.ok(['chromium', 'webkit'].includes(playerEngine), 'Expected MJJF_E2E_PLAYER_ENGINE=chromium or webkit')
  const browser = await chromium.launch({headless: true, ...(channel ? {channel} : {})})
  let phoneBrowser = browser
  const exposedErrors = []
  const denied = []
  const contextOptions = {ignoreHTTPSErrors: process.env.MJJF_E2E_INTERNAL_CERT === '1',
    ...(lanOnly ? {serviceWorkers: 'block'} : {})}
  try {
    const owner = await browser.newContext({...contextOptions, acceptDownloads: true})
    if (lanOnly) await restrictToVenue(owner, origin, denied, 'manager')
    if (!desktopAlert) await owner.addInitScript(() => {
      window.mjjfNativeNotices = []
      window.Notification = new Proxy(window.Notification, {
        get(target, key) {
          return key === 'permission' ? 'granted' : Reflect.get(target, key)
        },
        construct(target, args) {
          const notice = Reflect.construct(target, args)
          window.mjjfNativeNotices.push(args[1]?.body)
          return notice
        },
      })
    })
    if (playerEngine === 'webkit') phoneBrowser = await webkit.launch({headless: true})
    const phoneProfile = playerEngine === 'webkit' ? devices['iPhone 13'] : devices['Pixel 7']
    const phone = await phoneBrowser.newContext({...phoneProfile, ...contextOptions})
    if (lanOnly) await restrictToVenue(phone, expectedPlayerOrigin, denied, 'player')
    await phone.addInitScript(source => {
      if (!navigator.mediaDevices || typeof HTMLCanvasElement.prototype.captureStream !== 'function') return
      navigator.mediaDevices.getUserMedia = async () => {
        const image = new Image()
        image.src = source
        await image.decode()
        const canvas = document.createElement('canvas')
        canvas.width = image.naturalWidth
        canvas.height = image.naturalHeight
        const painter = canvas.getContext('2d')
        const draw = () => painter.drawImage(image, 0, 0)
        draw()
        const stream = canvas.captureStream(10)
        const frames = setInterval(() => {
          if (stream.active) draw()
          else clearInterval(frames)
        }, 100)
        return stream
      }
    }, `data:image/jpeg;base64,${await readFile(cameraSpecimen, 'base64')}`)
    let admin = await owner.newPage()
    const player = await phone.newPage()
    const reviewerContext = await browser.newContext(contextOptions)
    if (lanOnly) await restrictToVenue(reviewerContext, origin, denied, 'reviewer')
    const reviewer = await reviewerContext.newPage()
    function watch(page) {
      page.on('pageerror', error => exposedErrors.push(error.message))
      page.on('dialog', dialog => dialog.accept())
      page.setDefaultTimeout(9000)
    }
    watch(admin)
    watch(player)
    watch(reviewer)
    if (lanOnly) await checkPhonePreview(player)
    await admin.goto(`${origin}/manage/`)
    await admin.getByLabel('账号').fill('organizer')
    await admin.getByLabel('密码').fill(password)
    await button(admin, '登录').click()
    await button(admin, desktopAlert ? '启用系统通知' : '系统通知已启用').waitFor()
    await admin.locator('.account').getByText('organizer', {exact: true}).waitFor()
    await nav(admin, '账号管理')
    await admin.getByLabel('新账号', {exact: true}).fill('referee')
    await admin.getByLabel('初始密码（6–12 个字符）').fill(`${refereePassword.slice(0, 11)}!`)
    await button(admin, '创建工作人员账号').click()
    await admin.getByText(/已创建工作人员账号 referee/).waitFor()
    await button(admin, '重置 referee 密码').click()
    await admin.getByLabel('新密码（6–12 个字符）').fill(refereePassword)
    await admin.getByLabel('确认新密码', {exact: true}).fill(refereePassword)
    await button(admin, '确认重置密码').click()
    await admin.getByText('已重置 referee 的密码，旧登录已失效。').waitFor()
    await reviewer.goto(`${origin}/manage/`)
    await reviewer.getByLabel('账号').fill('referee')
    await reviewer.getByLabel('密码').fill(refereePassword)
    await button(reviewer, '登录').click()
    await reviewer.getByRole('heading', {name: '工作台'}).waitFor()
    await reviewer.locator('.account').getByText('referee', {exact: true}).waitFor()
    assert.equal(await button(reviewer, '账号管理').count(), 0)
    await nav(reviewer, '我的赛事')
    await nav(admin, '历史赛事')
    await admin.getByRole('region', {name: '历史赛事'}).getByRole('button', {name: /历史榜回归/}).click()
    await admin.getByText('旧版历史档案', {exact: false}).waitFor()
    await admin.getByText('第 1 轮 · 2 桌 · 2 个版本', {exact: true}).click()
    await admin.getByText('v2 · 原录入时间', {exact: false}).waitFor()
    await createTournament(admin, '浏览器两轮测试', 'sichuan_singles_v1', '8')
    await admin.getByText('2026-12-06 09:00', {exact: true}).waitFor()
    await admin.getByText('修改计划时间', {exact: true}).click()
    await admin.getByLabel('计划结束时间（可选）').fill('2026-12-06T18:30')
    await button(admin, '保存计划时间').click()
    await admin.getByText('2026-12-06 18:30', {exact: true}).waitFor()
    await nav(admin, '我的赛事')
    await admin.getByLabel('搜索赛事').fill('不存在赛事')
    await admin.getByText('没有符合条件的赛事。').waitFor()
    await admin.getByLabel('搜索赛事').fill('两轮测试')
    await admin.getByLabel('赛事状态').selectOption('running')
    await admin.getByText('没有符合条件的赛事。').waitFor()
    await admin.getByLabel('赛事状态').selectOption('draft')
    await admin.getByLabel('计划开赛日期').fill('2026-12-07')
    await admin.getByText('没有符合条件的赛事。').waitFor()
    await admin.getByLabel('计划开赛日期').fill('2026-12-06')
    await button(admin, '浏览器两轮测试').click()
    await admin.getByRole('heading', {name: /开赛检查/}).waitFor()
    await nav(admin, '轮次与扫码')
    const start = button(admin, '正式开赛并生成二维码')
    await admin.getByText('请先录入或导入选手名单并保存。').waitFor()
    assert.equal(await start.isDisabled(), true)
    await nav(admin, '选手与排座')
    await admin.getByLabel('粘贴名单', { exact: false }).fill(roster)
    await button(admin, '预览名单').click()
    await button(admin, '确认保存 8 人').click()
    await admin.getByText('名单已保存。').waitFor()
    await nav(admin, '轮次与扫码')
    await admin.getByText('请先生成或手工录入并保存排座。').waitFor()
    assert.equal(await start.isDisabled(), true)
    assert.equal(await reviewer.getByRole('button', {name: /浏览器两轮测试/}).count(), 0)
    await nav(admin, '协管授权')
    await admin.getByLabel('协管账号').fill('referee')
    await button(admin, '授权协管').click()
    await admin.getByText('已授予协管审核权限。').waitFor()
    await button(reviewer, '浏览器两轮测试').click()
    await reviewer.getByRole('heading', {name: '浏览器两轮测试', exact: true}).waitFor()
    await reviewer.getByText(/本赛事：协管/).waitFor()
    assert.equal(await button(reviewer, '轮次与扫码').count(), 0)
    assert.equal(await button(reviewer, '协管授权').count(), 0)
    await nav(reviewer, '选手与排座')
    assert.equal(await reviewer.getByLabel('手工排座', {exact: false}).count(), 0)
    const ownerSession = await (await admin.request.get(`${origin}/api/session`)).json()
    const ownerWrite = {headers: {'X-CSRF-Token': ownerSession.csrf_token}}
    const extraEvent = await admin.request.post(`${origin}/api/admin/events`, {...ownerWrite, data: {
      name: '临时授权赛事', ruleset: 'sichuan_singles_v1', round_count: 1, hands_per_round: 8}})
    assert.equal(extraEvent.status(), 201)
    const extraGrant = `${origin}/api/admin/events/${(await extraEvent.json()).id}/reviewers/referee`
    assert.equal((await admin.request.put(extraGrant, ownerWrite)).status(), 204)
    await nav(reviewer, '我的赛事')
    await button(reviewer, '临时授权赛事').waitFor()

    let firstLink
    let cameraSimulation = false
    for (const round of [1, 2]) {
      await nav(admin, '选手与排座')
      await admin.getByLabel('当前轮次').selectOption(String(round))
      await admin.getByLabel('手工排座', { exact: false }).fill(seats)
      await button(admin, '保存手工排座').click()
      await nav(admin, '轮次与扫码')
      await button(admin, round === 1 ? '正式开赛并生成二维码' : '开放本轮并生成二维码').click()
      let submitLink = await decodePlayerQr(admin)
      if (round === 1) firstLink = submitLink
      await player.goto(submitLink)
      await player.locator('#competition-status').getByText(`第 ${round} 轮 · 请先选择桌号，再拍照或手填。`).waitFor()
      if (round === 1) {
        const secondTable = admin.getByRole('row').filter({hasText: /005.*006.*007.*008/})
        const dialogReason = '演练：核对裁判登记。'
        const supplyReason = dialog => dialog.type() === 'prompt' ? dialog.accept(dialogReason) : dialog.accept()
        admin.removeAllListeners('dialog')
        admin.on('dialog', supplyReason)
        try {
          await button(secondTable, '无成绩裁决').click()
          await secondTable.getByText(dialogReason).waitFor()
          await player.reload()
          await player.locator('#competition-status').getByText('第 1 轮 · 请先选择桌号，再拍照或手填。').waitFor()
          assert.equal(await player.getByLabel('选择桌号').locator('option[value="2"]').count(), 0)
          await button(secondTable, '撤销 2 桌无成绩裁决').click()
          await admin.getByText(/第 2 桌已恢复为应交桌次/).waitFor()
          await player.reload()
          await player.getByLabel('选择桌号').locator('option[value="2"]').waitFor({state: 'attached'})
        } finally {
          admin.off('dialog', supplyReason)
          admin.on('dialog', dialog => dialog.accept())
        }
        await admin.reload()
        await button(admin, '继续处理：浏览器两轮测试').click()
        await nav(admin, '轮次与扫码')
        await button(admin, '显示当前二维码').click()
        await admin.getByAltText('选手交分二维码').waitFor()
        assert.equal(await decodePlayerQr(admin), submitLink, 'Restoring the QR must not invalidate the link already scanned')
        assert.equal(await button(reviewer, '显示当前二维码').count(), 0)
        assert.equal(await button(reviewer, '暂停扫码交分').count(), 0)
        await button(admin, '暂停扫码交分').click()
        await admin.getByText('已暂停扫码交分，后台审核和补录不受影响。').waitFor()
        await admin.getByAltText('选手交分二维码').waitFor({state: 'hidden'})
        assert.equal((await player.request.get(new URL('/api/submit/session', submitLink).href,
          {headers: {Authorization: `Bearer ${new URL(submitLink).hash.slice(1)}`}})).status(), 401)
        await button(admin, '另行开放扫码并生成二维码').click()
        await admin.getByAltText('选手交分二维码').waitFor()
        const resumedLink = await decodePlayerQr(admin)
        assert.notEqual(resumedLink, submitLink)
        submitLink = resumedLink
        firstLink = resumedLink
        await player.goto(submitLink)
        await player.locator('#competition-status').getByText('第 1 轮 · 请先选择桌号，再拍照或手填。').waitFor()
        cameraSimulation = await player.evaluate(() => window.isSecureContext && Boolean(navigator.mediaDevices?.getUserMedia)
          && typeof HTMLCanvasElement.prototype.captureStream === 'function')
        if (playerEngine === 'chromium') assert.ok(cameraSimulation, 'Chromium must exercise camera capture')
        await checkOcrContention(phone, submitLink)
        await checkTableConfirmation(phone, submitLink)
      }
      for (const table of [1, 2]) {
        await player.getByLabel('选择桌号').selectOption(String(table))
        const expectedScan = round === 1 ? expectedScans[table - 1] : null
        if (round === 1) {
          let photo = cameraSpecimen
          if (table === 1) {
            const invalidHeic = {name: 'broken.heic', mimeType: 'image/heic', buffer: Buffer.from('not a photo')}
            await player.locator('#image-file').setInputFiles(invalidHeic)
            await player.locator('#scan-status').getByText('此浏览器无法读取这张 HEIC/HEIF 照片。', {exact: false}).waitFor()
            assert.ok(await button(player, '手动录分').isEnabled())
            photo = {name: 'large-sheet.jpg', mimeType: 'image/jpeg',
              buffer: Buffer.concat([await readFile(specimen), Buffer.alloc(5 * 1024 * 1024)])}
          }
          await scanWithPhotoRetry(player, {camera: table === 2 && cameraSimulation,
            photo, busy: table === 2, stall: table === 1})
          await assertRecognized(player, expectedScan)
        } else {
          if (table === 1) {
            const endpoint = new URL('/api/submit/scan', player.url()).href
            await player.evaluate(endpoint => {
              const fetch = window.fetch
              window.fetch = async (url, options) => {
                if (url !== '/api/submit/scan') return fetch(url, options)
                window.fetch = fetch
                const response = await fetch(endpoint, {...options, signal: undefined})
                const result = await response.json()
                return {ok: true, json: () => new Promise(resolve => {
                  window.mjjfLateScan = () => { resolve(result); return options.signal.aborted && response.ok }
                })}
              }
            }, endpoint)
            await player.locator('#image-file').setInputFiles(specimen)
            await player.waitForFunction(() => typeof window.mjjfLateScan === 'function')
          }
          await button(player, '手动录分').click()
          await button(player, '重试这张照片').waitFor({state: 'hidden'})
          await fillManualScore(player, round)
          if (table === 1) {
            assert.equal(await player.evaluate(() => window.mjjfLateScan()), true)
            await player.waitForFunction(() => document.getElementById('hand-0-0').value === '2')
            assert.equal(await player.locator('#source-card').isVisible(), false)
          }
        }
        const testClosedManager = desktopAlert && round === 1 && table === 1
        const byReferee = round === 1 && table === 2
        const noticesUrl = url => url.pathname === '/api/admin/notices'
        const eventsUrl = url => url.pathname === '/api/admin/events'
        let failedScopeRefresh = false
        if (byReferee) {
          let releaseNotice
          const held = new Promise(resolve => { releaseNotice = resolve })
          await reviewer.getByText('交分提醒在线').waitFor()
          const stalled = reviewer.waitForRequest(request => noticesUrl(new URL(request.url())))
          await reviewer.route(noticesUrl, async route => {
            await held
            await route.abort('internetdisconnected').catch(() => {})
          }, {times: 1})
          await stalled
          await reviewer.route(noticesUrl, route => route.abort('internetdisconnected'))
          try { await reviewer.getByText('正在连接提醒').waitFor({timeout: 11000}) }
          finally { releaseNotice() }
          assert.equal((await admin.request.delete(extraGrant, ownerWrite)).status(), 204)
          await reviewer.route(eventsUrl, async route => {
            failedScopeRefresh = true
            await route.abort('internetdisconnected')
          }, {times: 1})
        }
        if (testClosedManager) await admin.close()
        const received = await confirmScore(player, expectedScan, round === 1 && table === 1, testClosedManager)
        assert.equal(received.round, round)
        assert.equal(received.table, table)
        if (byReferee) {
          await reviewer.unroute(noticesUrl)
          await reviewer.evaluate(() => window.dispatchEvent(new Event('online')))
        }
        if (testClosedManager) {
          admin = await owner.newPage()
          watch(admin)
          await admin.goto(`${origin}/manage/`)
        }
        const toast = admin.locator('.toast').filter({ hasText: `第 ${round} 轮 · ${table} 桌` })
        await toast.waitFor({ timeout: 5000 })
        if (!desktopAlert) {
          await admin.waitForFunction(label => window.mjjfNativeNotices.some(body => body?.includes(label)),
            `第 ${round} 轮 · ${table} 桌`, { timeout: 5000 })
        }
        const mirror = round === 1 && table === 1 ? await owner.newPage() : null
        const mirrorToast = mirror?.locator('.toast').filter({hasText: '第 1 轮 · 1 桌'})
        if (mirror) {
          watch(mirror)
          await mirror.goto(`${origin}/manage/`)
          await mirrorToast.waitFor()
        }
        const reviewing = byReferee ? reviewer : admin
        const actionable = byReferee ? reviewer.locator('.toast').filter({hasText: '第 1 轮 · 2 桌'}) : toast
        await actionable.waitFor()
        if (byReferee) {
          assert.equal(failedScopeRefresh, true)
          await button(reviewer, '临时授权赛事').waitFor({state: 'hidden'})
        }
        if (round === 1 && table === 1) {
          await nav(admin, /^工作台/)
          await admin.getByText('1 条待审核', {exact: true}).waitFor()
          await button(admin, '去审核').click()
          await admin.getByRole('heading', {name: '审核队列'}).waitFor()
        }
        await button(actionable, '打开审核').click()
        await reviewing.locator('#review-panel').getByRole('heading', { name: new RegExp(`#${received.receipt}`) }).waitFor()
        if (mirror) {
          await mirrorToast.waitFor({state: 'hidden'})
          await mirror.close()
        }
        if (byReferee) {
          await toast.waitFor()
          assert.equal(await button(reviewer, '重生成二维码').count(), 0)
          assert.equal(await button(reviewer, '确认排名并锁榜').count(), 0)
        }
        await button(reviewing, '采纳为正式成绩').click()
        await reviewing.getByText('已采纳为正式成绩 v1。').waitFor()
        if (byReferee) {
          await nav(admin, '协管授权')
          const revoke = button(admin, '撤销 referee 的协管权限')
          await revoke.click()
          await admin.getByText('已撤销协管审核权限。').waitFor()
          await reviewer.getByRole('heading', {name: '工作台'}).waitFor()
          await reviewer.getByText('你已无法访问这场赛事。').waitFor()
          assert.equal(await reviewer.locator('.toast').count(), 0)
        }
      }
      await nav(admin, '轮次与扫码')
      await admin.getByLabel('本轮交分进度').getByText(/已入账 2 桌/).waitFor()
      await button(admin, '确认排名并锁榜').click()
      await admin.getByText(`第 ${round} 轮榜单 v1 已确认。`).waitFor()
      await nav(admin, '排名与导出')
      if (round === 1) {
        const href = await admin.getByRole('link', {name: '下载榜单 CSV'}).getAttribute('href')
        const response = await admin.request.get(new URL(href, admin.url()).href)
        assert.equal(response.status(), 200)
        const rows = (await response.text()).split('\n').filter(row => row.includes(',本轮,')).map(row => row.trim().split(','))
        assert.deepEqual(rows.map(row => [row[5], row[6], row[9], row[10]]), [
          ['1', '001', '4.00', '10.00'], ['1', '007', '4.00', '7.00'], ['3', '002', '3.00', '2.00'], ['3', '008', '3.00', '0.00'],
          ['5', '004', '2.00', '-4.00'], ['5', '005', '2.00', '-2.00'], ['7', '003', '1.00', '-8.00'], ['7', '006', '1.00', '-5.00'],
        ])
      }
    }
    const download = admin.waitForEvent('download')
    await admin.getByRole('link', { name: '下载榜单 CSV' }).click()
    assert.equal((await download).suggestedFilename(), 'ranking-round-2-v1.csv')
    await admin.reload()
    await admin.locator('.account').getByText('organizer', {exact: true}).waitFor()
    await button(admin, '继续处理：浏览器两轮测试').waitFor()
    await nav(admin, '历史赛事')
    await admin.getByRole('region', {name: '历史赛事'}).getByRole('button', {name: /浏览器两轮测试/}).click()
    await nav(admin, '排名与导出')
    await admin.getByRole('link', {name: '下载榜单 CSV'}).waitFor()
    await player.goto(firstLink)
    await player.getByText('交分链接已停用或本轮已结束。').waitFor()
    await exerciseHistoricalCorrection(admin, player, 'sichuan', firstLink)
    await exerciseManualTournament(admin, player, 'sichuan_doubles_2v2_v1')
    await exerciseManualTournament(admin, player, 'mcr_singles_4210_v1')
    assert.deepEqual(exposedErrors, [])
    assert.deepEqual(denied, [], 'The venue workflow must not try to load external resources')
    if (lanOnly) console.log('Verified all browser sessions with non-venue network requests blocked.')
    const acquisition = cameraSimulation ? 'file upload and simulated camera' : 'two file uploads (no simulated camera stream available)'
    console.log(`Verified ${playerEngine} mobile profile (${acquisition}): OCR backpressure, photo retry, draft and receipt recovery, notice reconnection and tab sync, corrections and official CSV for all three formats.`)
  } finally {
    try {
      if (phoneBrowser !== browser) await phoneBrowser.close()
    } finally { await browser.close() }
  }
}

test().catch(error => { console.error(error); process.exitCode = 1 })
