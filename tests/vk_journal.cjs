const {chromium}=require('playwright'),assert=require('node:assert/strict')
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try{
  const p=await browser.newPage({viewport:{width:1280,height:850}})
  // Inject only a synthetic monitor report in the read-only UI response.
  await p.route('**/api/state*',async route=>{
    const response=await route.fetch()
    const payload=await response.json()
    const now=Date.now()
    payload.config.vkBrowserMonitor={enabled:true,interval:15,heartbeat:new Date(now).toISOString(),error:'',sources:[
      {source:'https://vk.ru/store_one',state:'success',posts:6,jobs:2,skipped:1,last_attempt:now,last_success:now,due:now+900000,error:''},
      {source:'https://vk.ru/store_two',state:'error',posts:0,jobs:0,skipped:0,last_attempt:now,last_success:0,due:now+300000,error:'Проверка отложена'},
      {source:'https://vk.ru/store_three',state:'waiting',posts:0,jobs:0,skipped:0,last_attempt:0,last_success:0,due:now,error:''}
    ]}
    await route.fulfill({response,json:payload})
  })
  await p.goto('http://127.0.0.1:8787/#jobs')
  const summary=p.locator('summary').filter({hasText:'Автосбор VK'})
  await summary.waitFor()
  await summary.click()
  const details=summary.locator('..')
  const content=await details.innerText()
  assert.match(content,/Каждые 15 мин/)
  assert.match(content,/store_one.*[\s\S]*Записей 6/)
  assert.match(content,/Следующая проверка/)
  assert.match(content,/Проверка отложена/)
  assert.match(content,/store_three/)
  console.log('Live local journal UI with isolated sample monitoring status: success, error, queue and next time')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)})
