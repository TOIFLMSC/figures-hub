const {chromium}=require('playwright'),assert=require('node:assert/strict'),fs=require('node:fs')
;(async()=>{
 const browser=await chromium.launch({channel:'chrome'})
 try{
  const p=await browser.newPage({viewport:{width:420,height:850}})
  await p.setContent(fs.readFileSync('extensions/vk-reader/popup.html','utf8').replace(/<script.*?<\/script>/,''))
  await p.evaluate(()=>{
   const sources=['https://vk.ru/store_one','https://vk.ru/store_two','https://vk.ru/store_three']
   window.calls=[]
   window.mockState={paired:true,watches:{},auto:{enabled:false,interval:15,sources:[]},sources,error:''}
   Object.defineProperty(window,'chrome',{value:{
    tabs:{query:async()=>[{id:9,url:'https://example.test'}]},
    permissions:{request:async v=>{calls.push(['permission',v]);return true}},
    runtime:{sendMessage:async msg=>{
     calls.push([msg.type,msg])
     if(msg.type==='status')return {ok:true,data:mockState}
     if(msg.type==='autoStart')mockState.auto={enabled:true,interval:msg.interval,sources:msg.sources.map(source=>({source,state:'waiting'}))}
     if(msg.type==='autoStop')mockState.auto.enabled=false
     return {ok:true,data:mockState.auto}
    }}
   }})
  })
  await p.addScriptTag({path:'extensions/vk-reader/popup.js'})
  await p.waitForSelector('#autoStart')
  assert.equal(await p.locator('#sources input:checked').count(),3)
  await p.click('#autoStart')
  await p.waitForSelector('#autoStop')
  const start=await p.evaluate(()=>calls.find(v=>v[0]==='autoStart')[1])
  assert.equal(start.sources.length,3)
  assert.equal(start.interval,15)
  assert.match(await p.innerText('#autoState'),/Автосбор включён/)
  await p.click('#autoStop')
  await p.waitForSelector('#autoStart')
  assert.match(await p.innerText('#autoState'),/Автосбор выключен/)
  assert.equal(await p.locator('#sources input:checked').count(),3)
  console.log('VK popup: choose three groups, grant optional access, start/stop auto collection')
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exit(1)})
