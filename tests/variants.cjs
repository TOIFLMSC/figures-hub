const {chromium}=require('playwright')
const assert=require('node:assert/strict')
;(async()=>{
  const browser=await chromium.launch({channel:'chrome'})
  try{
    for(const width of [375,768,1280,1920]){
      const page=await browser.newPage({viewport:{width,height:870}})
      const errors=[]
      page.on('pageerror',e=>errors.push(e.message))
      const offer={name:'Mira',character:'Mira',franchise:'Test',maker:'Studio East',vendor:'Test Store',
        url:'https://example.org/one',currency:'RUB',price:10000,status:'preorder',condition:'unknown',
        tags:[],matches:[],evidence:'Fixture',photos:['/static/atlas.png'],scale:'1/8'}
      const group=(key,data)=>({key,offers:[{...data,key,lot:key}],matches:[],favorite:true,rank:1})
      await page.route('**/api/state*',async route=>{
        const response=await route.fetch(),json=await response.json()
        json.library=[
          {...group('standard',{...offer,variant:'Standard',model_family:'Mira',height_cm:20}),family_id:'family-mira',variant_id:'standard',family_name:'Mira'},
          {...group('second',{...offer,variant:'Standard',model_family:'Mira',height_cm:20,vendor:'Second Store',url:'https://second.example/1',price:11000,photos:['/static/atlas.png?second']}),family_id:'family-mira',variant_id:'standard',family_name:'Mira'},
          {...group('deluxe',{...offer,variant:'Deluxe',model_family:'Mira',name:'Mira DX',url:'https://example.org/deluxe',scale:'1/4',height_cm:40,price:25000,
            photos:['/static/atlas.png?deluxe']}),family_id:'family-mira',variant_id:'deluxe',family_name:'Mira'},
          group('pair',{...offer,name:'Mira',variant:'Pair',character:'Mira + Alice',price:35000,photo_scope:'shared'}),
          group('alice',{...offer,name:'Alice',character:'Alice',price:15000,photo_scope:'shared',image:'/static/atlas.png'}),
          group('legacy',{...offer,name:'Mira',variant:'Pair',price:36000}),
          {...group('plain',{...offer,name:'Fallback family',variant:'Plain',price:1000,photos:[],image:''}),family_id:'fallback-family',variant_id:'plain',family_name:'Fallback family'},
          {...group('painted',{...offer,name:'Fallback family',variant:'Painted',price:3000,photos:['/static/atlas.png?painted']}),family_id:'fallback-family',variant_id:'painted',family_name:'Fallback family'},
          group('faulty',{...offer,name:'Faulty cover',price:2300,photos:['/static/missing-figure.png'],gallery_urls:['/static/atlas.png?recovered']})
        ]
        await route.fulfill({response,json})
      })
      await page.goto('http://127.0.0.1:8787/?demo=1#library')
      await page.locator('.card').first().waitFor()
      assert.equal(await page.locator('.card').count(),6)
      const family=page.locator('.card').filter({hasText:'Комплектаций · 2'}).filter({hasText:'Mira'})
      assert.equal(await family.count(),1)
      assert((await family.innerText()).includes('10'))
      await family.locator('.item').click()
      assert.equal(await page.locator('input[name=configuration]').count(),2)
      assert.equal(await page.locator('[data-lot]').count(),2)
      await page.getByText('Second Store · Предзаказ').click()
      assert((await page.locator('#panel .price').innerText()).includes('11'))
      await page.getByText('Deluxe · 1/4 · 40 см').click()
      assert((await page.locator('#panel .price').innerText()).includes('25'))
      assert.equal(await page.locator('.photo-column .art img').getAttribute('src'),'/static/atlas.png?deluxe')
      assert.equal(await page.locator('[data-lot]').count(),0)
      await page.getByText('Все фото модели').click()
      assert.equal(await page.locator('.photo-thumbs button').count(),3)
      assert.equal(await page.locator('#panel').evaluate(n=>n.scrollWidth<=n.clientWidth+1),true)
      await page.keyboard.press('Escape')
      const alice=page.locator('.card').filter({hasText:'Alice'}).filter({hasText:'15'})
      assert.equal(await alice.locator('.item img').count(),1)
      assert((await alice.innerText()).includes('Общие фото объявления'))
      await alice.locator('.item').click()
      assert.match(await page.locator('#panel .photo-caption').innerText(),/Общие фото объявления/)
      await page.keyboard.press('Escape')
      await page.locator('#panel').waitFor({state:'hidden'})
      const fallback=page.locator('.card').filter({hasText:'Fallback family'})
      assert.equal(await fallback.locator('img').getAttribute('src'),'/static/atlas.png?painted')
      assert.match(await fallback.locator('.photo-caption').innerText(),/Другая комплектация/)
      await fallback.locator('.item').click()
      assert.equal(await page.locator('input[name=photoMode][value=family]').isChecked(),true)
      await page.keyboard.press('Escape')
      await page.locator('#panel').waitFor({state:'hidden'})
      const faulty=page.locator('.card').filter({hasText:'Faulty cover'})
      await faulty.locator('img').waitFor()
      await page.waitForFunction(()=>Array.from(document.querySelectorAll('.card')).some(c=>c.textContent.includes('Faulty cover')&&c.querySelector('img')?.getAttribute('src')?.includes('recovered')&&c.querySelector('img').naturalWidth>0))
      await page.goto('http://127.0.0.1:8787/?demo=1#figure/family-mira?variant=standard')
      await page.locator('#panel[open]').waitFor()
      assert.equal(await page.locator('[data-lot]').count(),2)
      await page.keyboard.press('Escape')
      await page.waitForFunction(()=>location.hash==='#library')
      assert.deepEqual(errors,[])
      await page.close()
      console.log(width,'options, pair separation and shared-photo attribution OK')
    }
  }finally{await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1})
