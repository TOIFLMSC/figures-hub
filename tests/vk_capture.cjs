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
  await p.evaluate(()=>{
    document.body.innerHTML='<div role="feed" data-testid="feed_wall"><article class="vkitFeedItem"><div data-post-id="-99_222"><div class="vkitPostText__text">Mira · long post</div><button class="PostTextMore">Показать полностью…</button><article><div data-post-id="-333_77"><div class="vkitPostText__text">Nested repost</div></div></article></div></article></div>'
    document.querySelector('button').onclick=e=>{e.target.remove();document.querySelector('.vkitPostText__text').innerText='Expanded modern text'}
  })
  assert.equal(await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store').records.length),0)
  assert.match(await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store').diagnostic),/ID 1; без текста 0; свёрнуто 1/)
  assert.equal(await p.evaluate(()=>figuresHubExpand('https://vk.ru/example_store')),1)
  const modern=await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))
  assert.equal(modern.records.length,1,JSON.stringify(modern))
  assert.equal(modern.records[0].url,'https://vk.ru/wall-99_222')
  assert.equal(modern.records[0].text,'Expanded modern text')
  assert.deepEqual(modern.candidateIds,['https://vk.ru/wall-99_222'])
  await p.evaluate(()=>{
    const ad=document.createElement('article')
    ad.id='post-88_900'
    ad.innerHTML='<div data-testid="ad-label">Реклама</div><div class="wall_post_text">Other store</div>'
    document.body.append(ad)
  })
  assert.equal((await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))).records.length,1)
  await p.evaluate(()=>{
    document.body.innerHTML='<article><a class="post_link" href="/wall-99_200">сегодня в 10:00</a><div class="wall_post_text">Outer</div><article id="post-333_77"><div class="wall_post_text">Nested</div></article></article>'
  })
  const outer=await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))
  assert.equal(outer.records.length,1)
  assert.equal(outer.records[0].url,'https://vk.ru/wall-99_200')
  assert.equal(outer.records[0].text,'Outer')
  await p.evaluate(()=>{
    document.body.innerHTML='<article id="post-99_210"><div class="wall_post_text">Outer<article><div class="wall_post_text">Nested</div></article></div></article>'
  })
  assert.equal(await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store').records.length),0)
  await p.evaluate(()=>{
    document.body.innerHTML='<article id="post-99_211"><div class="wall_post_text">Outer <a href="https://example.org"><span role="button">Показать полностью…</span></a></div></article>'
    document.querySelector('a').onclick=e=>{e.preventDefault();window.unexpectedClick=true}
  })
  assert.equal(await p.evaluate(()=>figuresHubExpand('https://vk.ru/example_store')),0)
  assert.equal(await p.evaluate(()=>window.unexpectedClick),undefined)
  await p.evaluate(()=>{
    document.body.innerHTML='<article><div class="vkuiHeader"><div class="SpaPostContextMenu__root"><button data-post-id="-99_400">More</button></div></div><div class="vkuiTypography">Открыт предзаказ на фигурку Mira, Example Studio. Полная стоимость 10000 рублей.</div></article>'
  })
  const unknown=await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))
  assert.equal(unknown.records.length,1,JSON.stringify(unknown))
  assert.equal(unknown.records[0].url,'https://vk.ru/wall-99_400')
  assert.match(unknown.records[0].text,/Полная стоимость/)
  await p.evaluate(()=>{
    const a=document.createElement('a')
    a.href='/wall-99_400'
    a.innerText='21 дек в 13:30'
    document.querySelector('article').prepend(a)
  })
  const dated=await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))
  assert.equal(dated.records[0].date,await p.evaluate(()=>new Date(2026,11,21,13,30).toISOString()))
  await p.evaluate(()=>{
    document.body.innerHTML=[
      '<article id="post-99_501"><header><a href="/wall-99_501">20 дек. · 13:30 (ред.)</a></header><div class="wall_post_text">Дата релиза 2027</div></article>',
      '<article id="post-99_502"><header><button aria-label="Дата публикации: 20.12.2026, 11:15"></button></header><div class="wall_post_text">Предзаказ</div></article>',
      '<article id="post-99_503" data-time="1797768000"><div class="wall_post_text">Title</div></article>',
      '<article id="post-99_504"><header><span>позавчера в 13:30</span></header><div class="wall_post_text">Title</div></article>',
      '<article id="post-99_505"><header><span>2 дня назад</span></header><div class="wall_post_text">Title</div></article>',
      '<article id="post-99_506"><header><span>в субботу в 13:30</span></header><div class="wall_post_text">Title</div></article>',
      '<article id="post-99_507"><div class="wall_post_text">Релиз: <time datetime="2025-06-01T12:00:00Z">1 июня 2025</time></div></article>',
      '<article id="post-99_508"><header><span>20 декабря в неизвестное время</span></header><div class="wall_post_text">Title</div></article>',
      '<article id="post-99_509"><header><a href="/wall-99_509">20 дек 2025</a></header><div class="wall_post_text">Title</div><span data-time="5">5 сек.</span></article>',
      '<article id="post-99_510"><div class="wall_post_text">Срок релиза <a href="/wall-99_510">1.2</a></div></article>',
      '<article id="post-99_511"><header><a href="/wall-99_511">5 д назад</a></header><div class="wall_post_text">Title</div></article>',
      '<article id="post-99_512"><header><a href="/wall-99_512">5 д назад</a><a href="/wall-99_512" hidden>17 дек 2026 в 20:10</a></header><div class="wall_post_text">Title</div></article>'
    ].join('')
  })
  const formats=(await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))).records
  assert.equal(formats.length,12)
  assert.equal(formats[0].date,await p.evaluate(()=>new Date(2026,11,20,13,30).toISOString()))
  assert.equal(formats[1].date,await p.evaluate(()=>new Date(2026,11,20,11,15).toISOString()))
  assert.equal(formats[2].date,new Date(1797768000*1000).toISOString())
  assert.equal(formats[3].date,await p.evaluate(()=>{const d=new Date();d.setDate(d.getDate()-2);d.setHours(13,30,0,0);return d.toISOString()}))
  assert.equal(formats[4].date,await p.evaluate(()=>{const d=new Date();d.setDate(d.getDate()-2);d.setHours(0,0,0,0);return d.toISOString()}))
  assert.equal(formats[5].date,await p.evaluate(()=>{const d=new Date();const delta=(d.getDay()-6+7)%7||7;d.setDate(d.getDate()-delta);d.setHours(13,30,0,0);return d.toISOString()}))
  assert.equal(formats[6].date,'','Release dates in the offer body are not publication dates')
  assert.deepEqual(formats[7].dateLabels,['20 декабря в неизвестное время'])
  assert.equal(formats[8].date,await p.evaluate(()=>new Date(2025,11,20).toISOString()))
  assert.equal(formats[9].date,'','A post permalink inside its body is not a publication date')
  assert.equal(formats[10].date,await p.evaluate(()=>{const d=new Date();d.setDate(d.getDate()-5);d.setHours(0,0,0,0);return d.toISOString()}))
  assert.equal(formats[11].date,await p.evaluate(()=>new Date(2026,11,17,20,10).toISOString()))
  await p.evaluate(()=>{
    document.body.innerHTML='<article id="post-99_401"><div class="vkuiTypography">Открыт предзаказ на фигурку Mira, Example Studio. Полная стоимость 10000 рублей.</div><div class="PostComments"><div class="wall_post_text">A comment</div><time datetime="2020-01-01T12:00:00Z"></time><button class="PostTextMore">Показать полностью…</button></div></article>'
  })
  const comment=await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store'))
  assert.equal(comment.records.length,1)
  assert.match(comment.records[0].text,/Полная стоимость/)
  assert.equal(comment.records[0].date,'')
  assert.equal(await p.evaluate(()=>figuresHubExpand('https://vk.ru/example_store')),0)
  await p.evaluate(()=>{document.body.innerHTML='<article><div data-post-id="-99_200"><a class="post_link" href="/wall-333_77">сегодня в 10:00</a><div class="wall_post_text">Wrong identity</div></div></article>'})
  assert.equal(await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store').records.length),0)
  await p.evaluate(()=>{const h=document.createElement('header');h.innerText='Закрытая группа';document.body.prepend(h)})
  assert.match(await p.evaluate(()=>figuresHubCollect('https://vk.ru/example_store').error),/Закрытое/)
  console.log('Synthetic rendered-wall capture: 1 verified post / 2 photos / partial+forwarded omitted / wrong source refused')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)})
