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
   const offers=await page.evaluate(()=>{
     const item={shop_id:1,url:'https://t.me/shop/1',vendor:'First',price:100,deposit:50,currency:'RUB'}
     const rows=[item,{...item,vendor:'First Shop'},{...item,url:'https://vk.ru/wall-1_1'},
       {...item,dispatch_label:'Тайвань'},{...item,dispatch_label:'Китай'},{...item,shop_id:2}]
     return modelOptions([{family_id:'figure',variant_id:'base',key:'offer',offers:rows}])[0].offers.length
   })
   assert.equal(offers,4)
   const sharedPublication=await page.evaluate(()=>{
     const urls=['/api/media/joint.jpg','/api/media/single.jpg']
     const a={lot:'1',photos:[],publication_photos:urls,photo_scope:'shared'}
     const b={...a,lot:'2',photos:[urls[1]],photo_scope:'assigned'}
     const g={offers:[b],familyPhotoOffers:[a],includeShared:true}
     const gallery=albumFrames(b,g)
     return [gallery.map(f=>f.url),gallery[0].caption,art(b,g).includes('joint.jpg'),
       albumFrames(b)[0].url,albumFrames(ordinaryGallery([{offers:[a]}],{})[0].offers[0]).length]
   })
   assert.deepEqual(sharedPublication,[['/api/media/joint.jpg','/api/media/single.jpg'],
     'Общий альбом объявления',true,'/api/media/single.jpg',0])
   const accessory=await page.evaluate(()=>{
     const a={lot:'1',photos:['/api/media/portrait.jpg'],accessory_photos:['/api/media/base.jpg']}
     const b={...a,photos:[]}
     return [albumFrames(a,{offers:[a]}).map(f=>f.url),albumFrames(b)[0].caption,
       art(b,{}).includes('base.jpg'),ordinaryGallery([{offers:[a]}],{})[0].offers[0].accessory_photos||[]]
   })
   assert.deepEqual(accessory,[['/api/media/portrait.jpg','/api/media/base.jpg'],'Элемент комплектации',false,[]])
   const cover=await page.evaluate(()=>{
     const a={lot:'1',photos:[],photo_scope:'shared',accessory_photos:['/api/media/base.png']}
     const b={lot:'2',photos:['/api/media/shared.png'],photo_scope:'shared'}
     const g={offers:[a],includeShared:true,familyPhotoOffers:[b]}
     const root=document.createElement('div')
     root.innerHTML=art(a,g)
     const img=root.querySelector('img')
     photoAlbum(root,a,g,'grid')
     const first=img.getAttribute('src')
     img.dispatchEvent(new Event('error'))
     return [first,img.hidden,img.getAttribute('src')]
   })
   assert.deepEqual(cover,['/api/media/shared.png',true,'/api/media/shared.png'])
   const repeatCounts=await page.evaluate(()=>{
     const a={lot:'1',url:'https://t.me/shop/1',shop_id:1,price:100,currency:'RUB'}
     const b={...a,lot:'2',url:'https://t.me/shop/2',repeated_offer_of:'1'}
     const group=offers=>modelOptions([{family_id:'f',key:'e',offers}])[0]
     return [group([a,b]).offers.length,group([a,b]).photoOffers.length,group([b]).offers.length]
   })
   assert.deepEqual(repeatCounts,[1,2,1])
   const changedCount=await page.evaluate(()=>{
     const a={lot:'1',url:'https://t.me/shop/1',shop_id:1,price:100,currency:'RUB',confirmed_quote_member:true}
     return modelOptions([{family_id:'f',key:'e',offers:[a,{...a,lot:'2',shipping:45}]}])[0].offers.length
   })
   assert.equal(changedCount,2)
   const choices=await page.evaluate(()=>{
     const shared={key:'a',variant_id:'a',lot:'choice',url:'https://vk.ru/wall-1_1',shop_id:1,price:100,currency:'RUB',
       photos:['common.jpg'],
       shared_variant_ids:['a','b'],shared_choice_label:'Подставка на выбор'}
     const groups=['a','b'].map(id=>({family_id:'f',variant_id:id,key:id,offers:[
       {...shared,key:id,variant_id:id,lot:id,photos:[id+'.jpg'],shop_id:2,url:'https://t.me/shop/1',shared_variant_ids:[]}
     ]}))
     groups[0].offers.push(shared)
     const options=modelOptions(groups)[0].options
     const counts=options.map(v=>v.offers.length)
     const same=options.every(v=>v.offers.includes(shared))
     const label=offerSellerLabel(shared)
     const frames=albumFrames(shared,options[1]).map(f=>f.url)
     const full=albumFrames(shared,{...options[1],includeShared:true}).map(f=>f.url)
     groups[0].offers.pop()
     const filtered=modelOptions(groups)[0].options.map(v=>v.offers.length)
     return {counts,same,label,filtered,frames,full}
   })
   assert.deepEqual(choices.counts,[2,2])
   assert(choices.same)
   assert(choices.label.includes('Подставка на выбор'))
   assert.deepEqual(choices.filtered,[1,1])
   assert.deepEqual(choices.frames,['b.jpg'])
   assert.deepEqual(choices.full,['b.jpg','common.jpg'])
   const card=page.locator('.card').first()
   await card.waitFor()
   await page.evaluate(()=>{
     const options=['Фрирен','Ферн'].map((character,i)=>({
       key:'pair-'+i,offers:[{...state.library[0].offers[0],character,scale:'1/5',height_cm:39+i*4}]
     }))
     showEdition(options[0],options[0].offers[0],'',options)
   })
   const labels=page.locator('#panel .configuration label')
   assert.match(await labels.first().innerText(),/Фрирен · 1\/5 · 39 см/)
   await labels.last().click()
   assert.match(await labels.last().innerText(),/Ферн · 1\/5 · 43 см/)
   await page.locator('#panel .close').click()
   await page.route('**/api/media/base.png',route=>route.fulfill({contentType:'image/png',
     body:Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=','base64')}))
   const groupCount=await page.evaluate(()=>{
     const groups=['На выбор · А / Б','Б'].map((variant_label,i)=>({
       variant_label,key:'item'+i,family_id:'pair',variant_id:'v'+i,
       offers:[{...state.library[0].offers[0],key:'item'+i,lot:'l'+i,photos:i?[]:['/static/marin.png'],
         accessory_photos:i?['/api/media/base.png']:[],price:i?1900:2300,currency:i?'JPY':'RUB'}]
     }))
     const cards=modelOptions(groups)
     showEdition(cards[0])
     return cards.length
   })
   assert.equal(groupCount,1)
   assert.match(await labels.first().innerText(),/На выбор · А \/ Б/)
   assert.equal(await labels.count(),2)
   await labels.last().click()
   await page.locator('#panel .photo-caption').filter({hasText:'Элемент комплектации'}).waitFor()
   assert.equal(await page.locator('#panel .art img').first().getAttribute('src'),'/api/media/base.png')
   await labels.first().click()
   assert.equal(await page.locator('#panel .art img').first().getAttribute('src'),'/static/marin.png')
   await page.locator('#panel .close').click()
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
