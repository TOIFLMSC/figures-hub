const { chromium } = require('playwright')
const assert = require('node:assert/strict')

;(async () => {
  const browser = await chromium.launch({ channel: 'chrome' })
  try {
    for (const width of [375, 1280]) {
      const page = await browser.newPage({ viewport: { width, height: 850 } })
      const errors = []
      page.on('pageerror', error => errors.push(error.message))
      await page.route('**/api/state*', async route => {
        const response = await route.fetch()
        const data = await response.json()
        data.config.forum = {
          title: 'Figures Hub', url: 'https://t.me/c/123/1', pending: 3,
          topics: [
            { route: 'favorites', title: '⭐ Избранное', state: 'ready', sent: 2, total: 3, url: 'https://t.me/c/123/99' },
            { route: 'title:1', title: 'Тайтл', state: 'ready', sent: 1, total: 3, url: 'https://t.me/c/123/100' },
          ],
          events: [{ title: 'Фигурка', source: 'Тайтл', status: 'Отправлено', at: '2026-12-22T10:00:00Z', telegram: 'https://t.me/c/123/100/101' }],
          inbox: [{ state: 'Нужна проверка', count: 1 }],
          reviews: [{ url: 'https://t.me/shop/1', error: 'Нет однозначного персонажа', state: 'Нужна проверка' }],
          bindings: {},
        }
        await route.fulfill({ response, json: data })
      })
      await page.goto('http://127.0.0.1:8787/?demo=1#jobs')
      await page.locator('#forumTopics').waitFor({ state: 'attached' })
      if (width === 375) await page.locator('#jrRail > summary').click()
      await page.locator('#forumTopics summary').click()
      assert.match(await page.locator('#forumTopics').innerText(), /Избранное/)
      assert.match(await page.locator('#forumTopics').innerText(), /2 \/ 3/)
      await page.locator('#forumInbox summary').click()
      assert.match(await page.locator('#forumInbox').innerText(), /Нет однозначного персонажа/)
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true)
      assert.deepEqual(errors, [])
      await page.unrouteAll({ behavior: 'wait' })
      await page.close()
      console.log(width, 'forum journal OK')
    }
  } finally {
    await browser.close()
  }
})().catch(error => { console.error(error); process.exitCode = 1 })
