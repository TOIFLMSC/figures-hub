const assert = require('node:assert/strict')
const {chromium} = require('playwright')
;(async()=>{
  const url = process.env.FH_REPOST_TEST_URL
  assert.match(url,/^http:\/\/127\.0\.0\.1:\d+\/$/)
  const browser=await chromium.launch({channel:'chrome'})
  try {
    const p=await browser.newPage()
    p.setDefaultTimeout(8000)
    const errors=[]
    p.on('pageerror',e=>errors.push(e.message))
    await p.goto(url+'#favorites')
    await p.locator('.choose-repost').waitFor()
    for(const width of [375,1280]){
      await p.setViewportSize({width,height:850})
      assert.equal(await p.locator('.repost').count(),2)
      assert.equal(await p.locator('#count').textContent(),'2')
      assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
    }
    await p.locator('.choose-repost').click()
    await p.locator('[data-choice]').filter({hasText:'Deluxe'}).click()
    await p.locator('.item').waitFor()
    await p.locator('.repost .heart').press('Space')
    await p.locator('.repost').waitFor({state:'detached'})
    await p.reload()
    await p.locator('.item').waitFor()
    assert.equal(await p.locator('#count').textContent(),'1')
    assert.equal(await p.locator('.heart').getAttribute('aria-pressed'),'true')
    await p.locator('nav [href="#interests"]').click()
    await p.locator('.interest-row').filter({hasText:'Hero'}).waitFor()
    assert.deepEqual(errors,[])
    console.log('Repost favorites OK')
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
