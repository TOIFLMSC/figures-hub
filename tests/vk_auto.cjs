const assert=require('node:assert/strict')
const {createAutoMonitor}=require('../extensions/vk-reader/auto.js')

const clone=value=>structuredClone(value)
function area(){
  const data={}
  return {get:async key=>key in data?{[key]:clone(data[key])}:{},
    set:async values=>Object.assign(data,clone(values)),
    remove:async key=>delete data[key],clear:async()=>Object.keys(data).forEach(key=>delete data[key])}
}
;(async()=>{
  const sources=['https://vk.ru/store_one','https://vk.ru/store_two','https://vk.ru/store_three']
  const local=area(),session=area(),alarms=new Map(),tabs=new Map(),opened=[],removed=[],collected=[],reports=[]
  const ordinary={id:1,url:sources[0],active:true,status:'complete'}
  tabs.set(1,ordinary)
  let time=1000000,id=1,available=[...sources],online=true,permission=true,monitorAllowed=true
  const chrome={
    storage:{local,session},
    alarms:{get:async name=>alarms.get(name),create:async(name,options)=>alarms.set(name,options),
      clear:async name=>alarms.delete(name)},
    action:{setBadgeText:async()=>{}},
    permissions:{contains:async()=>permission},
    windows:{getAll:async()=>[{id:10,focused:true,incognito:false}]},
    tabs:{
      create:async options=>{
        const tab={id:++id,url:options.url,active:options.active,status:'loading'}
        tabs.set(tab.id,tab);opened.push(tab.id);return clone(tab)
      },
      get:async id=>{if(!tabs.has(id))throw Error('gone');return clone(tabs.get(id))},
      remove:async id=>{removed.push(id);tabs.delete(id)}
    }
  }
  const make=collectOverride=>createAutoMonitor({chrome,clock:()=>time,runId:()=> 'run-1',
    listSources:async()=>{if(!online)throw Error('offline');return {sources:available,monitorAllowed}},
    collect:collectOverride|| (async(tab,run,source)=>{collected.push({id:tab.id,source,run});return {posts:4,jobs:1,rejected:0,skipped:1}}),
    report:async data=>{reports.push(clone(data))}})
  let auto=make()
  await auto.start(sources,15)
  assert.equal((await auto.status()).sources.length,3)
  assert.equal(alarms.get('vk-auto').periodInMinutes,1)
  await Promise.all([auto.tick(),auto.tick(),auto.tick()])
  assert.equal(opened.length,1)
  for(let i=0;i<3;i++){
    const tab=tabs.get(opened.at(-1))
    tab.status='complete'
    await Promise.all([auto.onTab(tab.id),auto.onTab(tab.id)])
  }
  assert.equal(opened.length,3)
  assert.deepEqual(collected.map(x=>x.source),sources)
  assert.equal(removed.length,3)
  assert(tabs.has(1),'ordinary user tab preserved')
  assert((await auto.status()).sources.every(s=>s.state==='success'&&s.posts===4&&s.due===time+900000))
  const legacy=await auto.status()
  delete legacy.intervalMigrated
  await local.set({vkAuto:legacy})
  await auto.resume()
  assert.equal((await auto.status()).interval,120)
  assert((await auto.status()).sources.every(s=>s.due===time+7200000))
  await auto.tick()
  assert.equal(opened.length,3)
  await auto.start(sources,15)
  await auto.resume()
  assert.equal((await auto.status()).interval,15)
  await local.set({vkAuto:{...legacy,intervalMigrated:true}})
  await auto.tick()
  assert.equal(opened.length,3)

  // Restart the Chromium session and recreate the alarm. Persisted positions
  // prevent a catch-up burst or a new monitoring generation.
  await session.clear();alarms.clear()
  auto=make()
  await auto.resume()
  assert(alarms.has('vk-auto'))
  await auto.tick();assert.equal(opened.length,3)
  time+=900000
  online=false;await auto.tick()
  assert.equal((await auto.status()).error,'offline')
  assert.equal(opened.length,3)
  online=true;await auto.tick()
  assert.equal(opened.length,4)
  assert.equal((await auto.status()).run,'run-1')

  // A user who interacts with an owned tab retains it.
  const taken=tabs.get(opened.at(-1));taken.active=true;taken.status='complete'
  const activation=auto.activated(taken.id)
  taken.active=false
  await activation
  await auto.onTab(taken.id)
  assert(tabs.has(taken.id))
  assert(!removed.includes(taken.id))
  assert.equal(collected.length,3)
  // The next source can still advance; pausing globally ends the pending check.
  monitorAllowed=false
  await auto.tick()
  assert.equal((await auto.status()).sources[0].state,'paused')
  assert.equal(collected.length,3)
  assert(tabs.has(1))

  monitorAllowed=true;permission=false;await auto.tick()
  assert((await auto.status()).sources.some(s=>s.state==='permission'))
  permission=true;time+=5*60000;available=sources.slice(1)
  await auto.tick()
  assert.equal((await auto.status()).sources[0].state,'removed')
  const latest=tabs.get(opened.at(-1))
  assert.notEqual(latest.url,sources[0])
  await auto.stop()
  assert.equal((await auto.status()).enabled,false)
  assert(!alarms.has('vk-auto'))
  assert(tabs.has(1))
  assert(reports.some(v=>v.enabled&&v.sources.length===3))
  assert.equal(reports.at(-1).enabled,false)
  const before=opened.length
  await auto.tick()
  assert.equal(opened.length,before)
  available=[...sources]
  let entered,release
  const collecting=new Promise(resolve=>{entered=resolve})
  const gate=new Promise(resolve=>{release=resolve})
  auto=make(async(tab,run,source,guard)=>{
    entered()
    await gate
    assert.equal(await guard(),false,'stop cancels the current attempt before import')
    throw Error('cancelled')
  })
  await auto.start(sources,15)
  await auto.tick()
  const waiting=tabs.get(opened.at(-1));waiting.status='complete'
  const inflight=auto.onTab(waiting.id)
  await collecting
  const openedBeforeStop=opened.length
  const stopped=auto.stop()
  release()
  await Promise.all([inflight,stopped])
  assert.equal(opened.length,openedBeforeStop,'stop must not open another wall')
  auto=make(async()=>{throw Error('wall unavailable')})
  await auto.start([sources[0]],120)
  await auto.tick()
  const failed=tabs.get(opened.at(-1))
  failed.status='complete'
  await auto.onTab(failed.id)
  assert(!tabs.has(failed.id))
  assert.equal((await auto.status()).sources[0].due,time+7200000)
  time+=119*60000
  await auto.tick()
  assert(!tabs.has(opened.at(-1)))
  time+=60000
  await auto.tick()
  assert(tabs.has(opened.at(-1)))
  console.log('VK autoscheduler: three sources, repeat alarms, restart, offline, pause, permission, changed source, user tab protection, stop')
})().catch(e=>{console.error(e);process.exitCode=1})
