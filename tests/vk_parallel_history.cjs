'use strict'
const assert=require('node:assert/strict')
const {createVisibleHistory}=require('../extensions/vk-reader/visible_history.js')
;(async()=>{
 const urls=['https://vk.ru/one','https://vk.ru/two','https://vk.ru/three'],owners=Object.fromEntries(urls.map((s,i)=>[s,String(-99-i)]))
 const windows=new Map([[1,{id:1,tabs:[],focused:true}]]),session={},local={},calls=[],reports=[],plans=[];let nextWindow=1,nextTab=50
 const lookup=id=>[...windows.values()].flatMap(w=>w.tabs).find(t=>t.id===id)
 const store=data=>({get:async k=>({[k]:structuredClone(data[k])}),set:async data2=>Object.assign(data,structuredClone(data2)),remove:async k=>delete data[k]})
 const clone=structuredClone
 function tab(w,url,active){if(active)for(const t of w.tabs)t.active=false;const t={id:++nextTab,windowId:w.id,url,active,status:'complete'};w.tabs.push(t);return t}
 const chrome={runtime:{getURL:f=>'chrome-extension://fixture/'+f},storage:{session:store(session),local:store(local)},permissions:{contains:async()=>true},windows:{
  getAll:async()=>clone([...windows.values()]),get:async id=>{if(!windows.has(id))throw Error('closed');return clone(windows.get(id))},create:async opts=>{assert.equal(opts.focused,false);const w={id:++nextWindow,tabs:[],focused:false};windows.set(w.id,w);tab(w,opts.url,true);return clone(w)},remove:async id=>{assert.notEqual(id,1);windows.delete(id)}},tabs:{query:async({windowId})=>clone(windows.get(windowId).tabs),create:async({windowId,url,active})=>clone(tab(windows.get(windowId),url,active)),get:async id=>clone(lookup(id)),update:async(id,opts)=>{const t=lookup(id);if(opts.url)t.url=opts.url;if(opts.active)windows.get(t.windowId).tabs.forEach(x=>x.active=x.id===id);return clone(t)},remove:async id=>{const t=lookup(id),w=windows.get(t.windowId);w.tabs=w.tabs.filter(x=>x.id!==id)}}}
 const controllers=urls.map((source,i)=>{
  const entry={state:'waiting'},plan={run:'r',generation:'g',verified:true,parallel:3,mode:'visible',active:true,window:{state:'waiting'},sources:{[source]:entry}}
  plans.push(plan)
  return createVisibleHistory({chrome,lane:i+1,limit:1,listSources:async()=>({sources:urls,historyOwners:owners,history:clone(plan),monitorAllowed:true,historyPaused:false}),
   collect:async(t,e,job,guard)=>{assert(await guard());assert.equal(job.source,source);calls.push([source,t.windowId]);if(i===1)throw Error('isolated test failure');return {state:'scanning'}},
   report:async(p,state,detail)=>{reports.push({source,state,detail});plan.window={state};if(state==='error')entry.state='stalled'}})
 })
 await Promise.all(controllers.map(c=>c.tick()));assert.equal(windows.size,4)
 await Promise.all(controllers.map(c=>c.tick()));assert.equal(calls.length,3);assert.equal(new Set(calls.map(v=>v[1])).size,3)
 await Promise.all(controllers.map(c=>c.tick()));assert.equal(calls.filter(v=>v[0]===urls[1]).length,1);assert(calls.filter(v=>v[0]===urls[0]).length>1);assert(calls.filter(v=>v[0]===urls[2]).length>1)
 assert.equal(windows.size,4);assert.equal(windows.get(1).focused,true);assert.equal(reports.filter(r=>r.state==='error').length,1)
 const previousWindows=[...windows.keys()]
 for(const plan of plans){plan.previous_generation='g';plan.generation='g2';plan.window={state:'waiting'};Object.values(plan.sources)[0].state='waiting'}
 for(const key of Object.keys(session))delete session[key]
 await Promise.all(controllers.map(c=>c.tick()))
 assert.deepEqual([...windows.keys()],previousWindows,'Date repair must reuse each dedicated window')
 assert([...windows.values()].slice(1).every(w=>w.tabs.some(t=>t.url.includes('#g2~'))))
 console.log('Parallel collector: three independent windows; one failure retains its window and other walls continue')
})().catch(e=>{console.error(e);process.exitCode=1})
