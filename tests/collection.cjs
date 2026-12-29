const {chromium}=require('playwright'),assert=require('node:assert/strict');
(async()=>{
 const browser=await chromium.launch({channel:'chrome'});
 try{
  const page=await browser.newPage({viewport:{width:1280,height:900}}),errors=[];
  page.on('pageerror',e=>errors.push(e.message));
  await page.goto('http://127.0.0.1:8787/?demo=1#library');await page.waitForSelector('h1');
  const snap=await page.evaluate(async()=>await (await fetch('/api/state?demo=true')).json());
  if(!snap.library.length)throw Error('No practice figures available');
  const raw=snap.library.find(x=>!x.archived&&!snap.collection[x.family_id||x.key]);
  assert(raw,'missing practice fixture outside collection');
  const group=raw.family_id||raw.key;
  const change=async body=>page.evaluate(async body=>{const response=await fetch('/api/collection?demo=true',{method:'POST',headers:{'Content-Type':'application/json','X-Tirazh':'1'},body:JSON.stringify(body)});if(!response.ok)throw Error(await response.text())},body);
  await page.goto('http://127.0.0.1:8787/?demo=1#figure/'+encodeURIComponent(group));
  await page.locator('#detailCollection').click();
  try{
   await page.goto('http://127.0.0.1:8787/?demo=1#collection');
   await page.locator('.collection-card-status').first().waitFor();
   const card=page.locator('.card').filter({hasText:raw.family_name||raw.offers[0].name}).first();
   await card.locator('select').selectOption('ordered');
   await page.waitForFunction(group=>fetch('/api/state?demo=true').then(r=>r.json()).then(s=>s.collection[group]?.status==='ordered'),group);
   await page.waitForFunction(()=>Array.from(document.querySelectorAll('.collection-card-status')).some(el=>el.value==='ordered'));
   await page.locator('#collectionFilter').selectOption('ordered');
   await card.waitFor({state:'visible'});
   for(const width of [375,768,1151,1280,1920]){await page.setViewportSize({width,height:900});assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),'overflow '+width)}
   await card.locator('.item').click();await page.locator('#removeCollection').click();
   await page.waitForFunction(group=>fetch('/api/state?demo=true').then(r=>r.json()).then(s=>!s.collection[group]),group);
   assert.deepEqual(errors,[]);console.log('Collection: add, ordered, filter, remove, responsive widths OK');
  }finally{await change({key:group,status:'remove'})}
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
