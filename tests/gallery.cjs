const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const url='http://127.0.0.1:8787/'
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try{
  for(const width of [375,1280]){
   const page=await browser.newPage({viewport:{width,height:870},hasTouch:width===375})
   const errors=[]
   page.on('pageerror',err=>errors.push(err.message))
   page.setDefaultTimeout(5000)
   const photos=['/static/marin.png','/static/atlas.png','/static/marin.png?detail']
   const quote={key:'demo',lot:'test',name:'Каэдэ',maker:'Aki',nsfw:true,price:5000,
     currency:'RUB',vendor:'Учебный магазин',condition:'unknown',status:'stock',tags:[],
     url:'https://example.org/a',matches:[],evidence:'Тест',photos}
   await page.route('**/api/state*',async route=>{
     const response=await route.fetch()
     const json=await response.json()
     json.library=[{key:'demo',matches:[],favorite:true,offers:[quote,{...quote,lot:'b',vendor:'Другой',photos:[photos[1]],price:5500}]}]
     await route.fulfill({response,json})
   })
   await page.goto(url+'?demo=1')
   const card=page.locator('.card').first()
   await card.waitFor()
   await card.hover()
   assert.equal(await card.locator('.photo-nav span').innerText(),'1 / 3')
   assert(!(await card.innerText()).includes('18+'))
   if(width===375)await card.locator('.item').press('ArrowRight')
   else await card.locator('.photo-next').click()
   assert.equal(await card.locator('.item img').getAttribute('src'),photos[1])
   assert.equal(await page.locator('#panel').isVisible(),false)
   await card.locator('.item').click()
   const detail=page.locator('.photo-column')
   const expand=await detail.locator('.photo-expand').boundingBox()
   const close=await page.locator('#panel .close').boundingBox()
   assert(expand.x+expand.width<=close.x || expand.y>=close.y+close.height)
   const pic=await detail.locator('.art').boundingBox()
   const nav=await detail.locator('.photo-nav').boundingBox()
   assert(nav.y>=pic.y+pic.height-1)
   assert.equal(await detail.locator('.art img').getAttribute('src'),photos[1])
   assert.equal(await detail.locator('.photo-thumbs button').count(),3)
   await detail.locator('.photo-thumbs button').last().click()
   await page.keyboard.press('ArrowRight')
   assert.equal(await detail.locator('.art img').getAttribute('src'),photos[0])
   await detail.locator('.photo-expand').click()
   const viewer=page.locator('.photo-viewer')
   await viewer.waitFor()
   await page.keyboard.press('ArrowLeft')
   assert.equal(await viewer.locator('img').getAttribute('src'),photos[2])
   await page.keyboard.press('Escape')
   await viewer.waitFor({state:'detached'})
   assert.equal(await detail.locator('.art img').getAttribute('src'),photos[2])
   const swipe=el=>el.evaluate(node=>{
     for(const [type,clientX] of [['touchstart',140],['touchend',25]]){
       const touch=new Touch({identifier:7,target:node,clientX,clientY:100})
       node.dispatchEvent(new TouchEvent(type,{touches:type==='touchstart'?[touch]:[],changedTouches:[touch],bubbles:true}))
     }
   })
   await swipe(detail.locator('.art'))
   assert.equal(await detail.locator('.art img').getAttribute('src'),photos[0])
   await page.locator('#notes textarea').press('ArrowRight')
   assert.equal(await detail.locator('.art img').getAttribute('src'),photos[0])
   assert(await page.locator('#panel').evaluate(n=>n.scrollWidth<=n.clientWidth+1))
   await page.locator('[data-lot]').last().click()
   assert.equal(await detail.locator('.art img').getAttribute('src'),photos[1])
   await page.keyboard.press('Escape')
   await page.locator('#panel').waitFor({state:'hidden'})
   await page.locator('#phrase').fill('Другой')
   assert.equal(await card.locator('.photo-nav span').innerText(),'1 / 3')
   assert.equal(await card.locator('img').getAttribute('src'),photos[1])
   await card.locator('.item').click()
   assert.equal(await detail.locator('.photo-thumbs button').count(),3)
   assert.equal(await page.locator('[data-lot]').count(),0)
   await page.keyboard.press('Escape')
   assert.deepEqual(errors,[])
   console.log(width,'Album OK')
   await page.close()
  }
 }finally{await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1})
