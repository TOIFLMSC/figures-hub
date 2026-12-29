'use strict'

// The owner explicitly dedicates this window. Chrome's active tab may change
// inside it, but the OS window is never programmatically focused.
function createVisibleHistory({chrome,listSources,collect,report,clock=Date.now,limit=3,lane=0,windowBounds=null}){
  const KEY='vkVisibleHistory'+(lane?':'+lane:''), CREATED='vkVisibleGeneration'+(lane?':'+lane:'')
  const markerBase=chrome.runtime.getURL('history-window.html')
  let running=Promise.resolve(),opening=null
  const load=async()=>(await chrome.storage.session.get(KEY))[KEY]
  const save=async value=>value?chrome.storage.session.set({[KEY]:value}):chrome.storage.session.remove(KEY)
  const marker=plan=>markerBase+'#'+plan.generation+(lane?'~'+lane:'')
  const address=tab=>tab.pendingUrl||tab.url||''
  function matches(tab,record){
    try{
      const url=new URL(address(tab)),path=url.pathname.replace(/\/$/,'').toLowerCase()
      return ['https://vk.ru','https://vk.com'].includes(url.origin)&&!url.search&&!url.hash&&!url.username&&!url.password&&
        (path==='/wall'+record.owner||path===new URL(record.source).pathname.toLowerCase())
    }catch{return false}
  }
  async function readWindow(id){
    try{return await chrome.windows.get(id,{populate:true})}catch{return null}
  }
  function owned(job,win){
    return Boolean(win&&!win.incognito&&win.id===job.windowId&&win.tabs?.length===job.tabs.length+1&&
      win.tabs.some(t=>t.id===job.markerId&&address(t)===job.marker)&&
      job.tabs.every(v=>win.tabs.some(t=>t.id===v.id&&matches(t,v))))
  }
  async function release(job,close=false){
    if(!job)return
    if(close){
      const win=await readWindow(job.windowId)
      if(owned(job,win)&&win.tabs.every(t=>t.status==='complete'))await chrome.windows.remove(job.windowId).catch(()=>{})
    }
    await save(null)
  }
  async function status(plan,state){
    if(plan.window?.state!==state)await report(plan,state)
  }
  function pendingEntries(remote,plan){
    return Object.entries(plan.sources||{}).flatMap(([source,entry])=>{
      const owner=String(remote.historyOwners?.[source]||'')
      return remote.sources.includes(source)&&/^-[1-9]\d*$/.test(owner)&&
        ['waiting','scanning','visibility'].includes(entry.state)?[{source,owner}]:[]
    })
  }
  function configuredEntries(remote,plan){
    return Object.keys(plan.sources||{}).flatMap(source=>{
      const owner=String(remote.historyOwners?.[source]||'')
      return /^-[1-9]\d*$/.test(owner)&&remote.sources.includes(source)?[{source,owner}]:[]
    })
  }
  function adopt(plan,win,allowed){
    const mark=win.tabs.find(t=>address(t)===marker(plan))
    if(!mark)return null
    const tabs=[]
    for(const tab of win.tabs.filter(v=>v.id!==mark.id)){
      const record=allowed.find(v=>matches(tab,v))
      if(!record||tabs.some(v=>v.source===record.source)||tabs.length>=limit)return null
      tabs.push({...record,id:tab.id,served:0,progress:{}})
    }
    return {run:plan.run,generation:plan.generation,windowId:win.id,markerId:mark.id,
      marker:marker(plan),tabs,activeSource:null,turn:0}
  }
  async function advance(){
    const remote=await listSources(),plan=remote.history
    let job=await load()
    if(job&&(!plan?.active||plan.mode!=='visible'||job.generation!==plan.generation)){
      if(plan?.verified&&plan.window?.state==='incomplete'&&job.generation===plan.generation)return false
      const reuse=Boolean(plan?.verified&&plan.active&&job.generation!==plan.generation&&(plan.previous_generation===job.generation&&plan.run===job.run||!lane&&plan.parallel!==3))
      await release(job,!reuse);job=null
    }
    if(!plan?.active||plan.mode!=='visible'||!remote.monitorAllowed)return
    const pending=pendingEntries(remote,plan)
    if(!pending.length){
      if(job&&!owned(job,await readWindow(job.windowId))){await status(plan,'changed');await release(job)}
      return
    }
    if(!await chrome.permissions.contains({origins:['https://vk.ru/*','https://vk.com/*']})){
      await status(plan,'error');return
    }
    if(!job){
      const windows=await chrome.windows.getAll({windowTypes:['normal'],populate:true})
      let candidates=windows.filter(w=>!w.incognito&&w.tabs?.some(t=>address(t)===marker(plan)))
      // An explicitly restarted verified pass may reuse the user's existing
      // dedicated collector window and its screen placement. Never touch a
      // window containing tabs outside the configured walls and marker.
      if(!candidates.length&&plan.verified&&(!lane||plan.previous_generation)){
        const allowed=configuredEntries(remote,plan)
        const previousMarker=plan.previous_generation?marker({...plan,generation:plan.previous_generation}):null
        const isPrevious=t=>previousMarker?address(t)===previousMarker:!lane&&address(t).startsWith(markerBase+'#')
        const old=windows.filter(w=>!w.incognito&&w.tabs?.some(isPrevious)&&w.tabs.length<=limit+1&&w.tabs.filter(t=>!isPrevious(t)).every(t=>allowed.some(v=>matches(t,v))))
        if(old.length===1){
          const win=old[0],marks=win.tabs.filter(isPrevious)
          if(marks.length===1){
            await chrome.tabs.update(marks[0].id,{url:marker(plan)})
            const renewed=await readWindow(win.id)
            if(renewed?.tabs?.some(t=>address(t)===marker(plan)))candidates=[renewed]
            else return true
          }
        }
      }
      if(candidates.length){
        job=candidates.length===1?adopt(plan,candidates[0],configuredEntries(remote,plan)):null
        if(!job){await status(plan,'changed');return}
        await chrome.storage.local.set({[CREATED]:plan.generation})
      }else{
        // A manually closed window stays closed until a new explicit start.
        if((await chrome.storage.local.get(CREATED))[CREATED]===plan.generation){
          await status(plan,'closed');return
        }
        opening=new Set(windows.map(w=>w.id))
        try{
          await chrome.storage.local.set({[CREATED]:plan.generation})
          const win=await chrome.windows.create({focused:false,type:'normal',width:1100,height:850,...(windowBounds||{}),url:marker(plan)})
          if(!win?.id)throw Error('Окно не открыто')
          const tabs=await chrome.tabs.query({windowId:win.id})
          if(tabs.length!==1){await status(plan,'changed');return}
          job={run:plan.run,generation:plan.generation,windowId:win.id,markerId:tabs[0].id,
            marker:marker(plan),tabs:[],activeSource:null,turn:0}
          await save(job)
          return true
        }catch{await status(plan,'error');return}
        finally{opening=null}
      }
      await save(job)
    }
    const win=await readWindow(job.windowId)
    if(!win){await status(plan,'closed');await release(job);return}
    if(!owned(job,win)){
      if(win.tabs?.some(t=>t.status==='loading'&&
          (t.id===job.markerId||job.tabs.some(v=>v.id===t.id)))&&
          win.tabs.length===job.tabs.length+1)return
      await status(plan,'changed');await release(job);return
    }
    if(remote.historyPaused)return
    // Completed walls relinquish a slot; uncompleted ones keep their
    // scroll position while a different active tab is processed.
    for(const record of [...job.tabs]){
      const needsSlot=pending.some(v=>!job.tabs.some(t=>t.source===v.source))&&job.tabs.length>=limit
      if(pending.some(v=>v.source===record.source)||plan.verified&&plan.sources[record.source]?.state==='stalled'&&!needsSlot)continue
      if(!owned(job,await readWindow(job.windowId))){await status(plan,'changed');await release(job);return}
      const recordTab=await chrome.tabs.get(record.id)
      if(recordTab.status!=='complete'||!matches(recordTab,record))return
      await chrome.tabs.remove(record.id)
      job.tabs=job.tabs.filter(v=>v.id!==record.id)
      if(job.activeSource===record.source)job.activeSource=null
      await save(job)
    }
    for(const record of pending.filter(v=>!job.tabs.some(t=>t.source===v.source)).slice(0,limit-job.tabs.length)){
      if(!owned(job,await readWindow(job.windowId))){await status(plan,'changed');await release(job);return}
      const tab=await chrome.tabs.create({windowId:job.windowId,url:'https://vk.ru/wall'+record.owner,active:false})
      job.tabs.push({...record,id:tab.id,served:0,progress:{}})
      await save(job)
    }
    const available=job.tabs.filter(v=>pending.some(p=>p.source===v.source))
    const next=available.find(v=>v.source===job.activeSource)||
      [...available].sort((a,b)=>a.served-b.served)[0]
    if(!next)return
    const tab=await chrome.tabs.get(next.id)
    if(!owned(job,await readWindow(job.windowId))||!matches(tab,next))return
    if(!tab.active)await chrome.tabs.update(next.id,{active:true})
    job.activeSource=next.source
    await save(job)
    const guard=async(active=true)=>{
      const latest=await load(),live=await readWindow(job.windowId)
      if(latest?.generation!==job.generation||latest.activeSource!==next.source||!owned(latest,live))return false
      return live.tabs.some(t=>t.id===next.id&&(!active||t.active)&&matches(t,next))
    }
    if(!await guard())return
    const live=await chrome.tabs.get(next.id)
    if(live.status!=='complete'){
      next.loadingSince=next.loadingSince||clock()
      if(clock()-next.loadingSince>180000){await status(plan,'error');await release(job);return}
      next.served=++job.turn;job.activeSource=null;await save(job);return false
    }
    delete next.loadingSince
    if(plan.sources[next.source].state==='waiting'&&next.progress?.state==='stalled')next.progress={}
    try{
      const result=await collect(live,plan.sources[next.source],{...next.progress,source:next.source,owner:next.owner,run:plan.run,generation:plan.generation,verified:plan.verified===true},guard,true)
      if(!await guard(false))return
      next.progress=result
      if(result.state==='backpressure'){
        await save(job);return true
      }else if(result.state==='visibility'){
        await status(plan,'hidden')
      }else{
        await status(plan,'visible')
        next.served=++job.turn
        job.activeSource=null
      }
      await save(job)
      return result.state==='scanning'||result.state==='boundary'
    }catch(error){
      // User activity and a hidden window are retried without taking focus.
      if(!await guard())return
      if(plan.verified&&['TimeoutError','TypeError','AbortError','TransientVKError'].includes(error.name)){
        await save(job);return true
      }
      if(plan.verified){
        const detail=String(error?.message||error||'Ошибка чтения области').slice(0,500)
        await report(plan,'error',{source:next.source,detail})
        next.progress={...next.progress,state:'stalled'};next.served=++job.turn;job.activeSource=null
        await save(job);return true
      }
      await status(plan,'error')
      await release(job,true)
    }
  }
  const tick=()=>{
    const task=running.then(advance)
    running=task.catch(()=>{})
    return task
  }
  async function normalWindows(windows){
    if(opening)return windows.filter(v=>opening.has(v.id))
    const job=await load()
    if(job)return windows.filter(v=>v.id!==job.windowId)
    if(!(await chrome.storage.local.get(CREATED))[CREATED])return windows
    const detailed=await chrome.windows.getAll({windowTypes:['normal'],populate:true})
    const dedicated=new Set(detailed.filter(w=>w.tabs?.some(t=>address(t).startsWith(markerBase+'#'))).map(w=>w.id))
    return windows.filter(v=>!dedicated.has(v.id))
  }
  return {tick,normalWindows}
}
if(typeof module!=='undefined')module.exports={createVisibleHistory}
