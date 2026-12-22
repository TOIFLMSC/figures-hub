const assert=require('node:assert/strict')
const {createVisibleHistory}=require('../extensions/vk-reader/visible_history.js')
;(async()=>{
 const sources=['https://vk.ru/one','https://vk.ru/two','https://vk.ru/three']
 const owners=Object.fromEntries(sources.map((source,i)=>[source,String(-99-i)]))
 const session={},local={},windows=new Map([[1,{id:1,focused:true,tabs:[]}]]),calls=[],created=[],closed=[]
 let tabId=100,hidden=true
 const plan={run:'history',generation:'gen1',active:true,mode:'visible',window:{state:'waiting'},
   sources:Object.fromEntries(sources.map(source=>[source,{state:'waiting'}]))}
 const store=data=>({get:async key=>({[key]:structuredClone(data[key])}),set:async values=>Object.assign(data,structuredClone(values)),
   remove:async key=>delete data[key]})
 const find=id=>[...windows.values()].flatMap(w=>w.tabs).find(t=>t.id===id)
 function makeTab(win,url,active){
  if(active)win.tabs.forEach(t=>t.active=false)
  const tab={id:++tabId,windowId:win.id,url,status:'complete',active}
  win.tabs.push(tab);return tab
 }
 const chrome={
  runtime:{getURL:file=>'chrome-extension://fixture/'+file},
  storage:{session:store(session),local:store(local)},permissions:{contains:async()=>true},
  windows:{
   getAll:async()=>[...windows.values()].map(v=>structuredClone(v)),
   get:async id=>{if(!windows.has(id))throw Error('closed');return structuredClone(windows.get(id))},
   create:async options=>{
    assert.equal(options.focused,false);assert.equal(options.type,'normal')
    const win={id:2,focused:false,tabs:[]};windows.set(2,win);makeTab(win,options.url,true);created.push(2);return structuredClone(win)
   },
   remove:async id=>{closed.push(id);windows.delete(id)}
  },
  tabs:{
   query:async({windowId})=>structuredClone(windows.get(windowId).tabs),
   create:async({windowId,url,active})=>structuredClone(makeTab(windows.get(windowId),url,active)),
   get:async id=>structuredClone(find(id)),
   update:async(id,options)=>{assert.deepEqual(options,{active:true});const t=find(id);windows.get(t.windowId).tabs.forEach(v=>v.active=v.id===id);return structuredClone(t)},
   remove:async id=>{const t=find(id);windows.get(t.windowId).tabs=windows.get(t.windowId).tabs.filter(v=>v.id!==id)}
  }
 }
 const make=()=>createVisibleHistory({chrome,
  listSources:async()=>({sources,historyOwners:owners,history:structuredClone(plan),monitorAllowed:true,historyPaused:false}),
  report:async(p,state)=>{plan.window={state};if(['closed','changed','error'].includes(state))plan.active=false},
  collect:async(tab,entry,job,guard,visibleOnly)=>{
   assert(visibleOnly);assert(await guard());assert.equal(tab.url,'https://vk.ru/wall'+job.owner)
   calls.push([job.source,job.offset||0,hidden])
   return hidden?{state:'visibility',offset:job.offset||0}:{state:'scanning',offset:(job.offset||0)+1}
  }})
 let controller=make()
 await controller.tick()
 assert.deepEqual(created,[2])
 assert.deepEqual((await controller.normalWindows([...windows.values()])).map(w=>w.id),[1])
 await controller.tick()
 assert.equal(windows.get(2).tabs.length,4)
 assert.deepEqual(calls,[[sources[0],0,true]])
 assert.equal(plan.window.state,'hidden')
 controller=make()
 await controller.tick()
 assert.deepEqual(calls.at(-1),[sources[0],0,true])
 hidden=false
 await controller.tick();await controller.tick();await controller.tick();await controller.tick()
 assert.deepEqual(calls.slice(-4).map(v=>v.slice(0,2)),[[sources[0],0],[sources[1],0],[sources[2],0],[sources[0],1]])
 assert.equal(plan.window.state,'visible')
 assert.equal(windows.get(1).focused,true);assert.equal(windows.get(2).focused,false)
 makeTab(windows.get(2),'https://example.org/user',true)
 await controller.tick();assert.equal(plan.active,false);assert.equal(plan.window.state,'changed')
 assert.deepEqual(closed,[]);assert(windows.has(2),'user window must not be removed')
 console.log('Visible history: one nonfocused window, 3 tabs, hidden pause, round robin, saved progress, user ownership')
})().catch(error=>{console.error(error);process.exitCode=1})
