const {chromium}=require('playwright')
const assert=require('node:assert/strict')
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try{
  const page=await browser.newPage({viewport:{width:1000,height:800}})
  const source='https://vk.ru/example_store',wall='https://vk.ru/wall-99',owner='-99'
  await page.route('**/*',route=>route.request().url()===wall?route.fulfill({contentType:'text/html; charset=utf-8',
    body:'<style>body{margin:0;height:100vh;overflow:hidden}main{height:620px;overflow-y:auto}article{height:350px}</style><main id="feed"></main>'}):route.abort())
  await page.goto(wall)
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
  await page.evaluate(()=>{
    const foreign=document.createElement('article')
    foreign.id='post-88_1'
    foreign.innerHTML='<div class="wall_post_text">Foreign</div><button>Показать полностью</button>'
    document.getElementById('feed').prepend(foreign)
    foreign.querySelector('button').onclick=()=>window.foreignClicked=true
  })
  await page.addScriptTag({path:'extensions/vk-reader/capture.js'})
  assert((await page.evaluate(url=>figuresHubCollect(url),source)).error)
  assert((await page.evaluate(url=>figuresHubCollect(url,true,'-88'),source)).error)
  await page.evaluate(([url,id])=>figuresHubExpand(url,true,id),[source,owner])
  assert.equal(await page.evaluate(()=>Boolean(window.foreignClicked)),false)
  await page.evaluate(()=>{
    const panel=document.createElement('aside')
    panel.innerHTML='<article style="position:fixed;top:200px;width:500px;height:52px">Community navigation</article>'
    document.body.append(panel)
    const composer=document.createElement('article')
    composer.style.height='52px'
    composer.innerHTML='<textarea placeholder="Write a post"></textarea>'
    document.getElementById('feed').prepend(composer)
    const sponsored=document.createElement('article')
    sponsored.id='promo-fixture';sponsored.style.height='52px'
    sponsored.innerText='Сторонняя реклама Подтверждённый бизнес · Действия Воспроизвести Включить звук Выбор реакции'
    document.getElementById('feed').prepend(sponsored)
    const unknown=document.createElement('article')
    unknown.id='unknown-fixture'
    unknown.style.height='52px';document.getElementById('feed').prepend(unknown)
  })
  const strictSample=await page.evaluate(([url,id])=>figuresHubCollect(url,true,id,true,true),[source,owner])
  assert.equal(strictSample.blockers.filter(v=>v.reason==='unknown_card').length,1,'Unknown wall slot must block, generic navigation and editor must not')
  assert.equal(strictSample.blockers.find(v=>v.reason==='unknown_card').sameRow,true)
  assert.equal(strictSample.excluded[0].reason,'business_video_promo')
  await page.evaluate(()=>{document.querySelector('aside').remove();document.querySelector('textarea').closest('article').remove();document.getElementById('unknown-fixture').remove();document.getElementById('promo-fixture').remove()})
  await page.evaluate(()=>{
    const feed=document.getElementById('feed')
    for(const card of feed.querySelectorAll('article[id^="post-99_"]')){
      const header=document.createElement('header');header.innerHTML='<a href="/example_store">Store</a>';card.prepend(header)
    }
    for(const [id,name,path,hasWall] of [
      ['foreign-recommendation','Foreign publisher','/other',true],
      ['foreign-no-permalink','TESS','/tess',false],
      ['unknown-repost','Store','/example_store',true],
      ['renamed-shop','Store renamed','/example_store',false]
    ]){
      const card=document.createElement('article');card.id=id;card.style.height='60px'
      card.innerHTML='<a href="'+path+'">'+name+'</a> Верифицировано · Действия '+(hasWall?'<a href="/wall-88_45">Picture</a>':'Caption')
      feed.prepend(card)
    }
  })
  const recommendations=await page.evaluate(([url,id])=>figuresHubCollect(url,true,id,true,true),[source,owner])
  assert.equal(recommendations.excluded.filter(v=>v.kind==='foreign_verified_card').length,2,'Verified foreign publisher may bridge a recommendation')
  assert.equal(recommendations.blockers.filter(v=>v.reason==='unknown_card').length,2,'Unknown shop repost must still block')
  await page.evaluate(()=>{document.getElementById('foreign-recommendation').remove();document.getElementById('unknown-repost').remove();document.getElementById('foreign-no-permalink').remove();document.getElementById('renamed-shop').remove()})
  await page.evaluate(()=>Object.defineProperty(document,'visibilityState',{configurable:true,value:'hidden'}))
  const hidden=await page.evaluate(([url,id])=>figuresHubCollect(url,true,id,true),[source,owner])
  assert.equal(hidden.paused,true);assert.equal(hidden.records.length,0)
  const stalled=await page.evaluate(([url,id])=>figuresHubHistoryStep(url,id,true),[source,owner])
  assert.equal(stalled.paused,true);assert.equal(stalled.position,0)
  await page.evaluate(()=>Object.defineProperty(document,'visibilityState',{configurable:true,value:'visible'}))
  const original=await page.evaluate(([url,id])=>figuresHubCollect(url,true,id).records.map(v=>v.url),[source,owner])
  for(let i=0;i<6;i++)await page.evaluate(()=>window.scrollBy({top:600,behavior:'instant'}))
  const old=await page.evaluate(([url,id])=>figuresHubCollect(url,true,id).records.map(v=>v.url),[source,owner])
  assert.deepEqual(old,original,'Old window-only scroll stalls when the wall has an inner scroller')
  const collected=new Set(original)
  let last
  for(let i=0;i<12;i++){
    last=await page.evaluate(([url,id])=>figuresHubHistoryStep(url,id),[source,owner])
    await page.waitForTimeout(75)
    const next=await page.evaluate(([url,id])=>figuresHubCollect(url,true,id),[source,owner])
    next.records.forEach(v=>{assert.equal(v.ownerId,-99);assert.equal(v.ownerScreenName,'example_store');collected.add(v.url)})
  }
  assert(last.position>0,'inner scroll position must progress')
  assert.equal(last.target,'element')
  assert(collected.size>original.length,'new wall cards must appear')
  console.log('VK historical nested scroller:',original.length,'=>',collected.size,'unique records')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
