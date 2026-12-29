const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const url='http://127.0.0.1:8787/'
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try{
 const p=await browser.newPage()
 p.setDefaultTimeout(6500)
 if(process.env.PROBE)await p.addInitScript({path:process.env.PROBE})
 const errors=[]
 p.on('pageerror',e=>errors.push(e.message))
 const click=sel=>p.locator(sel).first().click()
 const shot=async name=>p.screenshot({path:'data/'+name+'.png'})
 await p.goto(url+'#shops')
 await p.waitForSelector('#bot')
 const probe=process.env.PROBE

 for(const [width,dark,zoom] of [[375,false,1],[768,false,1],[1280,false,1],[1920,false,1],[375,true,1],[1280,true,1],[1280,false,2]]){
    await p.setViewportSize({width:width/zoom,height:Math.ceil(900/zoom)})
    await p.emulateMedia({colorScheme:dark?'dark':'light'})
    await shot('shops'+width+(dark?'dark':'')+(zoom>1?'zoom':''))
    if(probe){
      const data=await p.evaluate(()=>window.unslopProbe({vocab:[]}))
      console.log(width,dark,zoom,'overflow',data.pageOverflow,'unnamed',data.noName.length,'contrast',data.contrastFailTotal,'small',data.small.length,'clipped',data.clipped.length)
    }
    assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
 }
 await click('#bot')
 await p.waitForSelector('#botKey')
 await p.keyboard.press('Escape')
 await p.goto(url+'?demo=1#shops')
 await click('#addShop')
 const tag=Date.now().toString().slice(-8)
 await p.fill('#storeName','Новый магазин '+tag)
 await p.fill('#net0','@sample'+tag)
 await click('#storeForm .primary')
 await click('#reviewLinks .primary')
 await click('[data-shop]:has-text("'+tag+'")')
 await click('#addTariff')
 await p.selectOption('#tariffForm [name=currency]','CNY')
 await p.fill('#tariffForm [name=rate]','13')
 await p.fill('#tariffForm [name=evidence]','Учебный тариф')
 await shot('tariff')
 await click('#tariffForm .primary')
 if(errors.length)throw Error(errors.join(' '))
 await p.waitForSelector('#panel',{state:'hidden'})
 await p.locator('#status').filter({hasText:'Тарифы сохранены'}).waitFor()
 await click('[data-shop]:has-text("'+tag+'")')
 await click('[data-edit-tariff]')
 await click('#deleteTariff')
 await click('#confirmTariffDelete')
 await p.waitForSelector('#panel',{state:'hidden'})
 await click('nav [href="#interests"]')
 await click('#add')
 await p.waitForSelector('#settings')
 await p.selectOption('#kind',{label:'Персонаж'})
 await p.fill('#query','Тест '+tag)
 await click('summary:has-text("Где искать")')
 await p.check('input[value="ozon"]')
 await click('summary:has-text("События")')
 await p.check('[name=alerts][value=drop]')
 await p.check('#notify')
 await click('#settings .primary')
 await p.waitForSelector('#panel',{state:'hidden'})
 await click('[data-act=edit]')
 assert.equal(await p.isChecked('input[value=ozon]'),true)
 await p.keyboard.press('Escape')
 await click('[data-act=remove]')
 await click('#confirm')
 await p.waitForSelector('#panel',{state:'hidden'})
 await click('nav [href="#jobs"]')
 await click('#schedule')
 await p.fill('#hours [name=hour]','17')
 await p.fill('#hours [name=interval]','120')
 await p.fill('#hours [name=daily_limit]','0')
 await p.uncheck('#hours [name=active]')
 await click('#hours .primary')
 await p.waitForSelector('#panel',{state:'hidden'})
 await click('#schedule')
 assert.equal(await p.inputValue('#hours [name=hour]'),'17')
 assert.equal(await p.inputValue('#hours [name=interval]'),'120')
 assert.equal(await p.inputValue('#hours [name=daily_limit]'),'0')
 assert.equal(await p.isChecked('#hours [name=active]'),false)
 await p.keyboard.press('Escape')
 // The sign-in dialog is exercised only against an isolated, stubbed flow.
 await p.route('**/api/state*',async route=>{
    const res=await route.fetch()
    const json=await res.json()
    json.config.telegram=false
    json.config.qr=true
    await route.fulfill({response:res,json})
 })
 let submitted=false
 await p.route('**/api/telegram/**',async route=>{
   const cmd=route.request().url().split('/').pop().split('?')[0]
   if(cmd==='password')submitted=true
   const status=cmd==='start'?'connecting':submitted?'connected':'password'
   await route.fulfill({json:{id:'test',status,expires:new Date(Date.now()+60000).toISOString(),message:'Тест'}})
 })
 await p.goto(url+'#shops')
 await click('#login')
 await p.fill('#cloud input','synthetic')
 await click('#cloud .primary')
 await p.waitForSelector('#panel',{state:'hidden'})
 assert(submitted)
 // Simulated prices in an isolated page. Full totals outrank partial quotes.
 await p.route('**/api/state*',async route=>{
   const res=await route.fetch()
   const json=await res.json()
   const edition=(name,...quotes)=>({key:name,rank:1,favorite:true,offers:quotes.map(
     ([vendor,price,currency='RUB',total=null,status='preorder'])=>
       ({name,vendor,price,currency,total,status,condition:'unknown',tags:[]}))})
   json.library=[
      edition('Alpha',['First',21000],['Second',18000],['Archive',1000,'RUB',1000,'archive']),
      edition('Beta',['Foreign',200,'USD'],['Third',13000]),
      edition('Gamma',['Partial',12000],['Complete',19000,'RUB',23000]),
      edition('Delta',['Unknown',null],['Foreign only',140,'USD'])]
   await route.fulfill({response:res,json})
 })
 await p.goto(url+'?demo=1#favorites')
 await p.waitForSelector('.item')
 assert.match(await p.locator('.item').filter({hasText:'Alpha'}).innerText(),/Second/)
 await p.selectOption('#sort','price')
 assert.deepEqual(await p.locator('.item .name').allTextContents(),['Gamma','Beta','Alpha','Delta'])
 const labels=await p.locator('.item').allInnerTexts()
 for(const [index,expected] of ['Complete','Third','Second','Foreign only'].entries())
    assert(labels[index].includes(expected))
 assert.match(labels[2],/без расчёта доставки/)
 assert.deepEqual(errors,[])
 await p.unrouteAll({behavior:'wait'})
 console.log('Flows OK')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
