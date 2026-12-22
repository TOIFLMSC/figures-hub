const {chromium}=require('playwright')
const assert=require('node:assert/strict')
;(async()=>{
  const browser=await chromium.launch({channel:'chrome'})
  try{
    for(const width of [375,1280]){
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
          group('standard',{...offer,variant:'Standard',model_family:'Mira',height_cm:20}),
          group('deluxe',{...offer,variant:'Deluxe',model_family:'Mira',name:'Mira DX',scale:'1/4',height_cm:40,price:25000,
            photos:['/static/atlas.png?deluxe']}),
          group('pair',{...offer,name:'Mira',variant:'Pair',character:'Mira + Alice',price:35000,photo_scope:'shared'}),
          group('alice',{...offer,name:'Alice',character:'Alice',price:15000,photo_scope:'shared',image:'/static/atlas.png'}),
          group('legacy',{...offer,name:'Mira',variant:'Pair',price:36000})
        ]
        await route.fulfill({response,json})
      })
      await page.goto('http://127.0.0.1:8787/?demo=1#library')
      await page.locator('.card').first().waitFor()
      assert.equal(await page.locator('.card').count(),4)
      const family=page.locator('.card').filter({hasText:'Комплектаций · 2'})
      assert.equal(await family.count(),1)
      assert((await family.innerText()).includes('10'))
      await family.locator('.item').click()
      assert.equal(await page.locator('input[name=configuration]').count(),2)
      await page.getByText('Deluxe · 1/4 · 40 см').click()
      assert((await page.locator('#panel .price').innerText()).includes('25'))
      assert.equal(await page.locator('.photo-column .art img').getAttribute('src'),'/static/atlas.png?deluxe')
      assert.equal(await page.locator('#panel').evaluate(n=>n.scrollWidth<=n.clientWidth+1),true)
      await page.keyboard.press('Escape')
      const alice=page.locator('.card').filter({hasText:'Alice'}).filter({hasText:'15'})
      assert.equal(await alice.locator('.item img').count(),0)
      assert((await alice.innerText()).includes('Фото не привязаны'))
      assert.deepEqual(errors,[])
      await page.close()
      console.log(width,'options, pair separation and shared-photo attribution OK')
    }
  }finally{await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1})
