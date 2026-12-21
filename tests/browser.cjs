const {chromium}=require('playwright'), assert=require('node:assert/strict')
const url='http://127.0.0.1:8787/'
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try {
 const p=await browser.newPage()
 if(process.env.PROBE)await p.addInitScript({path:process.env.PROBE})
 const errors=[]
 p.on('pageerror',err=>{console.log(err.message);errors.push(err.message)})
 p.setDefaultTimeout(8000)
 const click=s=>p.locator(s).first().click()
 const visit=async path=>{await p.goto(url+path);await p.waitForSelector('h1')}
 await visit('')
 const populated=await p.locator('.item').count()
 for(const width of [375,768,1280,1920]){
   await p.setViewportSize({width,height:900})
   await p.evaluate(()=>Promise.all([...document.images].filter(img=>img.src.startsWith(location.origin)).map(img=>{img.loading='eager';return img.decode()})))
   await p.screenshot({path:'data/screen'+width+'.png'})
   const probe=process.env.PROBE
   if(probe){

     const data=await p.evaluate(()=>window.unslopProbe({vocab:[]}))
     console.log(width,JSON.stringify(data).slice(0,520))
     require('fs').writeFileSync('data/ui-'+width+'.json',JSON.stringify(data))
   }
   assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
 }
 if(populated){
   await click('.item')
   await p.waitForSelector('#notes')
   await p.screenshot({path:'data/detail.png'})
   await click('.close')
 }
 if(process.env.PRACTICE){
   await visit('?demo=1#shops')
   await click('#addShop')
   const suffix=Date.now().toString().slice(-7)
   await p.fill('#storeName','Учебный магазин '+suffix)
   await p.fill('#net0','@demo_'+suffix)
   await p.fill('#net1','https://vk.com/demo_'+suffix+'\nhttps://vk.ru/topic-'+suffix+'_123?offset=1')
   await click('#storeForm .primary')
   await p.selectOption('#role2',{label:'Правила'})
   await click('#reviewLinks .primary')
   await click('[data-shop]')
   await p.waitForSelector('#editShop')
   await click('.close')
   await click('nav [href="#search"]')
   await click('#new')
   await p.fill('#query','Каэдэ')
   await click('#settings .primary')
   await click('.item')
   await p.waitForSelector('.seller')
   if(await p.locator('#save').count())await click('#save')
   else await click('.close')
   await click('nav [href="#interests"]')
   await click('#add')
   await p.selectOption('#kind',{label:'NSFW'})
   await p.selectOption('#months','all')
   await p.check('#notify')
   await click('#settings .primary')
   await click('[data-view]')
   await p.waitForSelector('.heart')
   assert.match(await p.innerText('main'),/Ночной сад/)
   if(await p.locator('.heart').first().getAttribute('aria-pressed')==='false')await click('.heart')
   await p.waitForSelector('.heart[aria-pressed=true]')
   await click('nav [href="#interests"]')
   await click('[data-act="pause"]')
   await p.waitForSelector('button:has-text("Продолжить")')
   await click('[data-act="remove"]')
   await click('#confirm')
   await p.waitForSelector('#confirm',{state:'hidden'})
   await click('nav [href="#favorites"]')
   await p.waitForSelector('.heart')
   assert.match(await p.innerText('main'),/Ночной сад/)
 }
 assert.deepEqual(errors,[])
 console.log('Chrome OK')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
