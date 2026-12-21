const {chromium}=require('playwright'), assert=require('node:assert/strict')
;(async()=>{
  const browser=await chromium.launch({channel:'chrome'})
  try{
    const p=await browser.newPage()
    p.setDefaultTimeout(4000)
    const errors=[],calls=[]
    p.on('pageerror',e=>errors.push(e.message))
    let tick=0
    const notice={event:'b',at:'2026-10-14T12:00:00Z',status:'Доставлено в Telegram'}
    const events=['a','b','c'].map((id,i)=>({
      id,posted:'2026-10-1'+(4-i)+'T12:00:00Z',sample:i>0,url:'https://t.me/example/'+(10+i),
      text:'Figures Hub · '+(i?'Луна':'Север')+'\nФигурка <Лис> '+id+'\nДепозит: 800 рублей\n'+
        (i?'':'Полная стоимость: 12 500 рублей\n')+'Совпало · Лис\nhttps://t.me/example/'+(10+i)
    }))
    await p.route('**/api/**',route=>{
      if(!route.request().url().includes('/state?'))return route.abort()
      return route.fulfill({json:{
        config:{stats:{count:0,cap:25},schedule:{},telegram:true,used:0,limit:12},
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
