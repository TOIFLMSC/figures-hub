// Browser tests use intercepted demo data. test_tariffs.py exercises the real API.
const {chromium}=require('playwright')
const assert=require('node:assert/strict')
;(async()=>{
  const browser=await chromium.launch({channel:'chrome'})
  try{
    for(const width of [375,1280]){
      const p=await browser.newPage({viewport:{width,height:840}})
      p.setDefaultTimeout(5000)
      const errors=[]
      p.on('pageerror',e=>errors.push(e.message))
      const source='https://t.me/hub_shop'
      const rule={source,currency:'RUB',shipping_mode:'split',per_kg:100,
        per_kg_max:120,reference_only:true,evidence:'Ставка для проверки'}
      const costs={state:'reference',rule,missing:['комиссия','доставка'],rate:1}
      const row={key:'sku',lot:'test',name:'Каэдэ',maker:'Aki',price:5000,art:2,
        currency:'RUB',vendor:'Магазин',condition:'unknown',status:'stock',tags:[],
        url:source+'/12',matches:[],evidence:'Тест',costs,price_confidence:'incomplete'}
      await p.route('**/api/state*',async route=>{
        const response=await route.fetch()
        const json=await response.json()
        json.shops=[{id:91,name:'Магазин',sources:[{url:source,role:'Все данные'}],
          rules:[],gaps:[],tariffs:[rule],summary:''}]
        json.library=[{key:'sku',matches:[],offers:[row]}]
        await route.fulfill({response,json})
      })
      let submitted
      await p.route('**/api/estimate*',async route=>{
        submitted=route.request().postDataJSON()
        await route.fulfill({json:{weight:2,split:true,local:300,fee:0,
          linehaul:[200,240],shipping:[500,540],total:[5500,5540]}})
      })
      await p.goto('http://127.0.0.1:8787/?demo=1')
      await p.locator('.item').first().click()
      await p.locator('.costDetails summary').click()
      const form=p.locator('.costEstimate')
      const expected={use_reference:true,lot:'test',fee:0,weight_kg:2,
        dimensions_cm:[25,20,20],volume_divisor:5000,surcharge:0,local_shipping:300}
      await form.locator('[name=use_reference]').check()
      for(const [name,value] of Object.entries({fee:0,weight_kg:2,dim0:25,dim1:20,dim2:20,
        volume_divisor:5000,surcharge:0,local_shipping:300})){
        await form.locator('[name='+name+']').fill(String(value))
      }
      await form.locator('button').click()
      await form.locator('strong').waitFor()
      assert.deepEqual(submitted,expected)
      assert.match((await form.innerText()).replaceAll(/\s/g,''),/5500₽–5540₽/)
      await form.locator('[name=weight_kg]').fill('3')
      assert.equal(await form.locator('[role=status]').innerText(),'')
      const fits=()=>p.locator('#panel').evaluate(n=>n.scrollWidth<=n.clientWidth+1)
      assert(await fits())
      await p.keyboard.press('Escape')
      await p.locator('nav [href="#shops"]').click()
      await p.locator('[data-shop]').first().click()
      await p.locator('[data-edit-tariff]').first().click()
      const edit=p.locator('#tariffForm')
      assert(await edit.locator('[name=reference_only]').isChecked())
      assert(await edit.locator('[name=local_shipping]').isVisible())
      await edit.locator('[name=shipping_mode]').selectOption('combined')
      assert(await edit.locator('[name=local_shipping]').isHidden())
      await edit.locator('[name=per_kg_max]').fill('80')
      await edit.locator('button.primary').click()
      assert.match(await edit.locator('[role=alert]').innerText(),/в порядке возрастания/)
      assert(await fits())
      assert.deepEqual(errors,[])
      console.log(width,'Estimate OK')
      await p.close()
    }
  }finally{await browser.close()}
})().catch(err=>{console.error(err);process.exitCode=1})
