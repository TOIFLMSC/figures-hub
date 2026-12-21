const {chromium}=require('playwright'), assert=require('node:assert/strict')
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try{
  const p=await browser.newPage({viewport:{width:1280,height:800}})
  const html='<article id="post-99_123"><div class="wall_post_text">Mira · full text</div><time datetime="2026-12-21T12:00:00Z"></time><div class="wall_post_cont"><img/><img/></div></article>'+
    '<article id="post-99_122"><div class="wall_post_text">Partial</div><button>Показать полностью</button></article>'+
    '<article id="post-99_121"><article id="post-333_99"><div class="wall_post_text">Forwarded content</div></article></article>'+
    '<article id="post-99_120" hidden><div class="wall_post_text">Hidden</div></article>'
  await p.route('**/*',route=>route.request().url()==='https://vk.ru/example_store'?route.fulfill({contentType:'text/html; charset=utf-8',body:html}):route.abort())
  await p.goto('https://vk.ru/example_store')
  await p.evaluate(()=>document.querySelectorAll('img').forEach((img,i)=>{
   Object.defineProperties(img,{currentSrc:{value:'https://test.userapi.com/photo'+i+'.jpg'},naturalWidth:{value:400},naturalHeight:{value:400},complete:{value:true}})
   img.style.width='120px';img.style.height='120px'
  }))
  await p.addScriptTag({path:'extensions/vk-reader/capture.js'})
  const r=await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))
  assert.equal(r.records.length,1,JSON.stringify(r))
  assert.equal(r.records[0].url,'https://vk.ru/wall-99_123')
  assert.equal(r.records[0].date,'2026-12-21T12:00:00.000Z')
  assert.equal(r.records[0].photoUrls.length,2)
  assert.equal(r.skipped,2)
  assert(await p.evaluate(()=>figuresHubCollect('https://vk.ru/another_shop').error))
  await p.evaluate(()=>{document.querySelector('#post-99_122 button').onclick=e=>{e.target.remove();document.querySelector('#post-99_122 .wall_post_text').innerText='Expanded post'}})
  assert.equal(await p.evaluate(()=>figuresHubExpand('https://vk.ru/example_store')),1)
  assert.equal((await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))).records.length,2)
  await p.evaluate(()=>{const h=document.createElement('header');h.innerText='Закрытая группа';document.body.prepend(h)})
  assert.match(await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store').error),/Закрытое/)
  console.log('Synthetic rendered-wall capture: 1 verified post / 2 photos / partial+forwarded omitted / wrong source refused')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)})
