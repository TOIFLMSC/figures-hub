const assert=require('node:assert/strict')
const {createHistoryMonitor}=require('../extensions/vk-reader/history.js')
;(async()=>{
 const sources=['https://vk.ru/one','https://vk.ru/two'],tabs=new Map(),opened=[],closed=[],failed=[]
 const plan={active:true,run:'archive',sources:Object.fromEntries(sources.map(source=>[source,{state:'waiting'}]))}
 const session={},alarms=new Map()
 let time=0,id=10,paused=false
 const chrome={
  storage:{session:{get:async key=>({[key]:structuredClone(session[key])}),set:async data=>Object.assign(session,structuredClone(data)),
                   remove:async key=>delete session[key]}},
  alarms:{get:async key=>alarms.get(key),create:async(key,value)=>alarms.set(key,value)},
  windows:{getAll:async()=>[{id:1}]},permissions:{contains:async()=>true},
  tabs:{create:async v=>{const tab={...v,id:++id,status:'complete'};tabs.set(tab.id,tab);opened.push(tab);return tab},
        get:async id=>{if(!tabs.has(id))throw Error('closed');return tabs.get(id)},
        remove:async id=>{closed.push(id);tabs.delete(id)}}
 }
 const make=()=>createHistoryMonitor({chrome,clock:()=>time,listSources:async()=>({sources,monitorAllowed:true,historyReady:sources,historyPaused:paused,history:plan}),
   collect:async(tab,entry,job,guard)=>{
      if(job.source===sources[0])throw Error('wall unavailable')
      assert(await guard())
      return {state:'scanning',position:500}
   },
   fail:async job=>{failed.push(job.source);plan.sources[job.source].state='stalled'}
 })
 let monitor=make()
 await monitor.resume();await monitor.tick();assert.equal(opened.at(-1).url,sources[0])
 await monitor.tick();monitor=make()
 await monitor.tick();assert.equal(opened.at(-1).url,sources[1])
 await monitor.tick()
 const tab=opened.at(-1)
 paused=true;await monitor.tick();assert(tabs.has(tab.id))
 paused=false
 await monitor.activated(tab.id);monitor=make();await monitor.tick()
 assert(tabs.has(tab.id),'user-owned tab survives worker restart')
 for(let i=0;i<2;i++){
    time+=5*60000
    await monitor.tick();monitor=make();await monitor.tick();monitor=make()
 }
 assert.deepEqual(failed,[sources[0]])
 assert(!closed.includes(tab.id))
 console.log('VK history: durable retries, separate sources, backpressure and ownership OK')
})().catch(err=>{console.error(err);process.exitCode=1})
