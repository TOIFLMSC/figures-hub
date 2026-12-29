const {chromium}=require('playwright'),assert=require('node:assert/strict')
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 let p
 try{
  p=await browser.newPage({viewport:{width:1280,height:850}})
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
    payload.config.vkHistory={verified:true,mode:'visible',active:true,window:{state:'visible'},sources:{'https://vk.ru/store_one':{state:'scanning',posts:18,dated:17,verified_viewports:8,media_only:1,cutoff:'2026-06-22',date_hints:['2 дня назад'],early_release:{confirmed:0,past:30,advisory:true}},'https://vk.ru/store_two':{state:'stalled',posts:2,dated:2,verified_viewports:1,coverage_blocked:[{reason:'pending_media'}],cutoff:'2025-12-22'}}}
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
  await p.evaluate(()=>location.hash='#shops')
  await p.locator('#vkHistory').click()
  const history=await p.locator('#panel').innerText()
  assert.match(history,/Проверенных областей: 8/)
  assert.match(history,/Без подписи: 1/)
  assert.match(history,/Нераспознанные даты: 2 дня назад/)
  assert.match(history,/30 с истёкшим сроком/)
  assert.match(history,/загрузка ссылки на фото/)
  console.log('VK journal: live monitor status and verified coverage with blocked wall')
 }finally{if(p)await p.unrouteAll({behavior:'ignoreErrors'});await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)})
