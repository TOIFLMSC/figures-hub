const {chromium}=require('playwright')
const assert=require('node:assert/strict')
;(async()=>{
  const browser=await chromium.launch({channel:'chrome'})
  try{
    for(const width of [375,1280]){
      const p=await browser.newPage({viewport:{width,height:900}})
      const errors=[]
      p.on('pageerror',e=>errors.push(e.message))
      p.setDefaultTimeout(6000)
      const url='http://127.0.0.1:8787/'
      const topics=['Тайтл','Персонаж','Игра','Тема'].map((kind,i)=>({
        id:i+1,query:'Пример '+i,aliases:[],kind,portrait:'/static/marin.png',
        months:12,paused:false,gaps:[],focus:i===1?{x:50,y:30,zoom:2}:null
      }))
      const offer={key:'ex',lot:'sale',status:'archive',name:'Мира',maker:'Аки',price:5400,
        currency:'RUB',evidence:'Пример',tags:[],matches:[2],image:'/static/marin.png',
        availability:{code:'ended',label:'Предзаказ завершён',reason:'Прошёл срок приёма заявок.'}}
      await p.route('**/api/state*',async route=>{
        const response=await route.fetch()
        const data=await response.json()
        data.interests=topics
        data.library=[{key:'ex',matches:[2],favorite:true,offers:[offer]}]
        await route.fulfill({response,json:data})
      })
      await p.goto(url+'?demo=1#interests')
      await p.waitForSelector('.interest-row')
      assert.equal(await p.locator('.interest-row img').count(),4)
      assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
      await p.locator('[data-view="2"]').click()
      await p.waitForSelector('#interest')
      assert.deepEqual(await p.locator('#interest optgroup').evaluateAll(nodes=>nodes.map(n=>n.label)),['Персонажи','Тайтлы','Игры','Темы'])
      assert.equal(await p.locator('#interest').inputValue(),'2')
      await p.locator('#availability').selectOption('ended')
      assert.equal(await p.locator('.item .badge').innerText(),'Предзаказ завершён')
      await p.locator('.item').click()
      assert((await p.locator('#panel').innerText()).includes('Прошёл срок'))
      await p.keyboard.press('Escape')
      await p.locator('#interest').selectOption('3')
      assert.equal(await p.locator('#count').innerText(),'0')
      assert.deepEqual(errors,[])
      console.log(width,'groups and availability OK')
      await p.close()
    }
  }finally{await browser.close()}
})().catch(e=>{console.error(String(e));process.exitCode=1})
