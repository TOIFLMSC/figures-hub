const {chromium}=require('playwright')
const assert=require('node:assert/strict')
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try{
  const page=await browser.newPage({viewport:{width:1000,height:800}})
  const source='https://vk.ru/example_store'
  await page.route('**/*',route=>route.request().url()===source?route.fulfill({contentType:'text/html; charset=utf-8',
    body:'<style>body{margin:0;height:100vh;overflow:hidden}main{height:620px;overflow-y:auto}article{height:350px}</style><main id="feed"></main>'}):route.abort())
  await page.goto(source)
  await page.evaluate(()=>{
    let id=100
    const feed=document.getElementById('feed')
    const append=()=>{for(let i=0;i<4;i++){
      const card=document.createElement('article')
      card.id='post-99_'+id--
      card.innerHTML='<div class="wall_post_text">Example figure</div><time datetime="2026-12-20T12:00:00Z"></time>'
      feed.append(card)
    }}
    append()
    feed.addEventListener('scroll',()=>{if(feed.scrollHeight-feed.clientHeight-feed.scrollTop<400)append()})
  })
  await page.addScriptTag({path:'extensions/vk-reader/capture.js'})
  const original=await page.evaluate(url=>figuresHubCollect(url,true).records.map(v=>v.url),source)
  for(let i=0;i<6;i++)await page.evaluate(()=>window.scrollBy({top:600,behavior:'instant'}))
  const old=await page.evaluate(url=>figuresHubCollect(url,true).records.map(v=>v.url),source)
  assert.deepEqual(old,original,'Old window-only scroll stalls when the wall has an inner scroller')
  const collected=new Set(original)
  let last
  for(let i=0;i<12;i++){
    last=await page.evaluate(url=>figuresHubHistoryStep(url),source)
    await page.waitForTimeout(75)
    const next=await page.evaluate(url=>figuresHubCollect(url,true),source)
    next.records.forEach(v=>collected.add(v.url))
  }
  assert(last.position>0,'inner scroll position must progress')
  assert.equal(last.target,'element')
  assert(collected.size>original.length,'new wall cards must appear')
  console.log('VK historical nested scroller:',original.length,'=>',collected.size,'unique records')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
