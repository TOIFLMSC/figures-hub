const {chromium}=require('playwright'), assert=require('node:assert/strict')
;(async()=>{
  const browser=await chromium.launch({channel:'chrome'})
  try{
    const p=await browser.newPage()
    p.setDefaultTimeout(4000)
    const errors=[],calls=[]
    p.on('pageerror',e=>errors.push(e.message))
    let tick=0
    let stats={count:0,cap:null}

    const notice={event:'b',at:'2026-10-14T12:00:00Z',status:'Доставлено в Telegram'}
    const events=['a','b','c'].map((id,i)=>({
      id,posted:'2026-10-1'+(4-i)+'T12:00:00Z',sample:i>0,url:'https://t.me/example/'+(10+i),
      text:'Figures Hub · '+(i?'Луна':'Север')+'\nФигурка <Лис> '+id+'\nДепозит: 800 рублей\n'+
        (i?'':'Полная стоимость: 12 500 рублей\n')+'Совпало · Лис\nhttps://t.me/example/'+(10+i)
    }))
    await p.route('**/api/**',route=>{
      if(!route.request().url().includes('/state?'))return route.abort()
      return route.fulfill({json:{
        config:{stats,schedule:{},telegram:true,used:0,limit:12},
        jobs:[{id:1,label:'Лис',state:'Ошибка',created:notice.at,gaps:['Источник недоступен']}],
        notices:[],library:[],interests:[],tick,
        watchpilot:{interests:1,active:true,channels:[{shop:'Луна',url:'https://t.me/example',error:'Нет доступа'}],events,delivery:notice,interval:300}
      }})
    })
    await p.route('**/api/watchpilot*',async route=>{
      const mode=route.request().postDataJSON().mode
      calls.push(mode)
      await route.fulfill({json:{}})
    })
    await p.goto('http://127.0.0.1:8787/#jobs')
    const rows=p.locator('.jr-event')
    await p.waitForSelector('.jr-event')
    assert.equal(await rows.count(),3)
    assert.match(await rows.first().innerText(),/12\s500 ₽/)
    assert.doesNotMatch(await rows.last().innerText(),/800/)
    assert.equal(await p.locator('.jr-event script,.jr-event лис').count(),0)
    await p.selectOption('#jrFilter',{label:'Луна'})
    await p.fill('#jrSearch','Лис b')
    assert.equal(await rows.count(),1)
    const summary=rows.locator('summary')
    await summary.focus()
    await p.keyboard.press('Space')
    tick++
    await p.waitForFunction(()=>state.tick===1)
    assert(await summary.evaluate(el=>el.parentNode.open && el===document.activeElement))
    await p.fill('#jrSearch','пусто')
    await p.click('#jrReset')
    assert.equal(await rows.count(),3)
    for(const width of [375,768,1280,1920,320]){
      await p.setViewportSize({width,height:900})
      for(const key of ['tasks','sent','usage','feed']){
        await p.click('[data-journal="'+key+'"]')
        assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
        const txt=await p.innerText('#jrList')
        if(key==='tasks')assert.match(txt,/Источник недоступен/)
        if(key==='sent')assert.match(txt,/Доставлено в Telegram/)
        if(key==='usage')assert.match(txt,/запусков/i)
      }
    }
    stats={count:3,cap:null,today:'2026-10-14',days:[
      {date:'2026-10-14',count:2,withoutUsage:1,usage:{input_tokens:1000,cached_input_tokens:400,output_tokens:50},models:[{model:'gpt-6.2-sol',effort:'medium',count:2,withoutUsage:1,usage:{input_tokens:1000,cached_input_tokens:400,output_tokens:50}}]},
      {date:'2026-10-01',count:1,withoutUsage:0,usage:{input_tokens:200,output_tokens:20}}],calls:[]}
    tick++
    await p.waitForFunction(()=>state.tick===2)
    await p.click('[data-journal="usage"]')
    assert.equal(await p.locator('.usage-chart').count(),2)
    assert.match(await p.innerText('#usageModels'),/gpt-6.2-sol · medium/)
    assert.match(await p.innerText('.usage-dashboard'),/У 1 запросов нет данных/)
    await p.selectOption('#usageRange','7')
    assert.equal(await p.locator('.usage-dashboard .measures strong').first().innerText(),'2')
    await p.selectOption('#usageRange','30')
    assert.equal(await p.locator('.usage-dashboard .measures strong').first().innerText(),'3')
    for(const width of [320,375,768,1280,1920]){
      await p.setViewportSize({width,height:900})
      assert(await p.evaluate(()=>document.documentElement.scrollWidth<=innerWidth))
    }
    await p.locator('#usageDays summary').click()
    assert.equal(await p.locator('#usageDays .usage-table tbody tr').count(),30)
    await p.setViewportSize({width:375,height:900})
    await p.click('[data-journal="feed"]')
    await p.click('#jrRail > summary')
    await p.click('#jrChannels > summary')
    assert.match(await p.innerText('#jrChannels'),/Нет доступа/)
    await p.setViewportSize({width:1280,height:900})
    for(const id of ['Poll','Replay','Stop'])await p.click('#watch'+id)
    assert.deepEqual(calls,['poll','replay','stop'])
    assert.deepEqual(errors,[])
    console.log('Journal OK')
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
