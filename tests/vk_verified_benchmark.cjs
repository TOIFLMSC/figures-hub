'use strict'
// Known synthetic wall ground truth, real Chromium, no network or personal data.
const {chromium}=require('playwright')
const assert=require('node:assert/strict')
const {VERIFIED_PROFILE,verifiedViewport,verifiedOverlap}=require('../extensions/vk-reader/verified_history.js')
const path=require('node:path')
const WALL='https://vk.ru/wall-99',SOURCE='https://vk.ru/example_store',OWNER='-99'
const ROOT=path.join(__dirname,'../extensions/vk-reader/capture.js')
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms))
const count=Number(process.env.BENCH_POSTS||30)
const stress=process.env.STRESS==='1'
async function fixture(browser,seed){
  const page=await browser.newPage({viewport:{width:1000,height:800}})
  await page.route('**/*',async route=>{
    const u=route.request().url()
    if(u===WALL)return route.fulfill({contentType:'text/html; charset=utf-8',body:'<style>body{margin:0;overflow:hidden}main{position:relative;width:720px;height:760px;overflow-y:auto;margin:auto}#canvas{position:relative}article{box-sizing:border-box;width:100%;position:absolute;overflow:hidden;padding:12px;border:1px solid #ddd}img{width:120px;height:120px}</style><main><div id="canvas"></div></main>'})
    if(u.startsWith('https://fixture.userapi.com/')){
      const id=Number(u.match(/(\d+)\.svg$/)?.[1]);await wait(100+((id*31+seed)%6)*330)
      return route.fulfill({contentType:'image/svg+xml',body:'<svg xmlns="http://www.w3.org/2000/svg" width="120" height="120"><rect width="120" height="120" fill="#c6d5e2"/></svg>'}).catch(()=>{})
    }
    return route.abort()
  })
  await page.goto(WALL)
  await page.evaluate(({count,seed,stress})=>{
    const main=document.querySelector('main'),canvas=document.querySelector('#canvas'),items=[]
    let top=0
    for(let i=0;i<count;i++){
      const height=240+((i*71+seed)%6)*65,id=10000-i,text='Figure '+id+' — complete model details, version and scale.'
      items.push({id,top,height,text,photo:'https://fixture.userapi.com/'+id+'.svg',delay:100+((i*7+seed)%9)*250+(stress&&i%13===0?3200:0),ready:false})
      top+=height
    }
    canvas.style.height=top+'px';window.fixtureExpected=items.map(v=>({id:v.id,text:v.text,photo:v.photo}));window.fixtureBottom=top-main.clientHeight
    const mounted=new Map();let timer
    function hydrate(item,card){
      if(!card.isConnected)return
      card.setAttribute('aria-busy','false');card.id='post-99_'+item.id;card.innerHTML=''
      const text=document.createElement('div');text.className='wall_post_text';text.innerText=item.text
      if(item.id%7===0&&!item.expanded){
        text.innerText='Figure '+item.id+'…';const b=document.createElement('button');b.innerText='Показать полностью';b.onclick=()=>{if(item.expanding)return;item.expanding=true;setTimeout(()=>{item.expanded=true;if(card.isConnected)text.innerText=item.text},180+seed*30)};text.append(b)
      }
      const photo=document.createElement('img');photo.loading='lazy';photo.src=item.photo;photo.style.width='120px';photo.style.height='120px'
      const t=document.createElement('time');t.setAttribute('datetime','2026-12-20T12:00:00Z')
      const gallery=document.createElement('div');gallery.className='PostAttachment';gallery.append(photo)
      card.append(text,t,gallery);item.ready=true
    }
    function render(){
      const start=main.scrollTop-220,end=main.scrollTop+main.clientHeight+300
      for(const [id,card] of mounted){const item=items.find(x=>x.id===id);if(item.top+item.height<start||item.top>end){card.remove();mounted.delete(id)}}
      for(const item of items){
        if(item.top+item.height<start||item.top>end||mounted.has(item.id))continue
        const card=document.createElement('article');card.style.top=item.top+'px';card.style.height=item.height+'px';if(!stress||item.id%9!==0)card.id='post-99_'+item.id
        card.setAttribute('aria-busy','true');card.innerHTML='<div class="Skeleton" style="height:180px">Loading</div>'
        canvas.append(card);mounted.set(item.id,card)
        if(item.ready)hydrate(item,card);else setTimeout(()=>hydrate(item,card),item.delay)
      }
    }
    main.addEventListener('scroll',()=>{clearTimeout(timer);timer=setTimeout(render,90+seed*15)})
    render()
  },{count,seed,stress})
  await page.addScriptTag({path:ROOT})
  return page
}
async function benchmark(browser,kind,seed){
  const page=await fixture(browser,seed),start=Date.now(),found=new Map(),expected=await page.evaluate(()=>window.fixtureExpected)
  const expand=()=>page.evaluate(([s,o])=>figuresHubExpand(s,true,o,true),[SOURCE,OWNER])
  const read=strict=>page.evaluate(([s,o,v])=>figuresHubCollect(s,true,o,true,v),[SOURCE,OWNER,strict])
  const scroll=fraction=>page.evaluate(([s,o,f])=>figuresHubHistoryStep(s,o,true,f),[SOURCE,OWNER,fraction])
  let previous=null,blocked=0,steps=0,waitMs=0,atEnd=0,profile={...VERIFIED_PROFILE,fraction:kind==='verified-70'?.70:.55}
  try{
    for(let i=0;i<180;i++){
      let snap
      if(kind.startsWith('verified')){
        snap=await verifiedViewport({read:()=>read(true),expand,guard:async()=>true,wait,profile});waitMs+=snap.waitMs||0
        if(!snap.ready){blocked++;break}
        const current={position:snap.scroll.position,viewport:snap.scroll.viewport,coreIds:snap.coreIds}
        if(!verifiedOverlap(previous,current)){blocked++;break}previous=current
      }else{
        const expanded=await expand();const delay=kind==='fixed-1600'||expanded?1600:600;await wait(delay);snap=await read(false)
        if(kind==='legacy'&&delay===600&&(snap.skipped||!snap.records.length)){await wait(1000);snap=await read(false)}
      }
      if(snap.error||snap.paused){blocked++;break}
      for(const r of snap.records)found.set(r.url,r)
      steps++
      const bottom=await page.evaluate(()=>window.fixtureBottom)
      if(snap.scroll.position>=bottom-2){atEnd++;if(atEnd>=2)break}else atEnd=0
      await scroll(kind.startsWith('verified')?profile.fraction:.8)
    }
    const full=expected.filter(x=>{const r=found.get('https://vk.ru/wall-99_'+x.id);return r&&r.text===x.text&&r.photoUrls.includes(x.photo)}).length
    return {kind,seed,truth:expected.length,received:found.size,full,missing:expected.length-full,blocked,steps,seconds:Math.round((Date.now()-start)/100)/10,waitMs}
  }finally{await page.close()}
}
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'});try{
  const profiles=(process.env.PROFILES||'legacy,fixed-1600,verified-55,verified-70').split(',')
  const walls=Number(process.env.BENCH_WALLS||2),concurrency=Number(process.env.BENCH_CONCURRENCY||walls*profiles.length)
  const tasks=profiles.flatMap(kind=>Array.from({length:walls},(_,i)=>[kind,i+1])),results=[],start=Date.now()
  for(let i=0;i<tasks.length;i+=concurrency)results.push(...await Promise.all(tasks.slice(i,i+concurrency).map(([kind,seed])=>benchmark(browser,kind,seed).then(r=>{console.log(JSON.stringify(r));return r}))))
  console.log('Aggregate',results.reduce((n,v)=>n+v.full,0),'records in',Math.round((Date.now()-start)/100)/10,'seconds; concurrency',concurrency)
  for(const kind of profiles){const r=results.filter(x=>x.kind===kind);console.log(kind,'full',r.reduce((n,v)=>n+v.full,0),'/',r.reduce((n,v)=>n+v.truth,0),'rate',Math.round(r.reduce((n,v)=>n+v.full/v.seconds*60,0)/r.length),'posts/min per wall')}
  assert(results.filter(r=>r.kind.startsWith('verified')).every(r=>r.missing===0&&!r.blocked),'verified profiles must capture all fixture records')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1})
