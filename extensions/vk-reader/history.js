'use strict'

// Historical traversal is independent from the fresh-post monitor. Each alarm
// advances one owned background tab by a small, bounded chunk.
function createHistoryMonitor({chrome,listSources,collect,fail,clock=Date.now}){
  const JOB='vkHistoryJob', FAILURES='vkHistoryFailures', ALARM='vk-history'
  let running=Promise.resolve()
  const taken=new Set()
  const load=async()=>(await chrome.storage.session.get(JOB))[JOB]
  const save=async job=>job?chrome.storage.session.set({[JOB]:job}):chrome.storage.session.remove(JOB)
  const resume=async()=>{if(!await chrome.alarms.get(ALARM))await chrome.alarms.create(ALARM,{periodInMinutes:1})}
  async function close(job){
    await save(null)
    if(!job)return
    try{
      const tab=await chrome.tabs.get(job.tabId)
      if(!tab.active&&!job.taken&&!taken.has(job.tabId)&&sameWall(tab,job.source,job.owner))await chrome.tabs.remove(job.tabId)
    }catch{}
  }
  function sameWall(tab,source,owner){
    try{
      const url=new URL(tab.pendingUrl||tab.url),selected=new URL(source)
      const path=url.pathname.replace(/\/$/,'').toLowerCase()
      return ['https://vk.ru','https://vk.com'].includes(url.origin)&&!url.username&&!url.password&&!url.hash&&!url.search&&
        (path===selected.pathname.toLowerCase()||(/^-[1-9]\d*$/.test(owner||'')&&path==='/wall'+owner))
    }catch{return false}
  }
  async function advance(){
    const remote=await listSources(),plan=remote.history
    let job=await load()
    const failures=(await chrome.storage.session.get(FAILURES))[FAILURES]||{}
    const entries=plan?.active&&plan.mode!=='visible'&&remote.monitorAllowed?Object.entries(plan.sources).filter(([source,v])=>
      remote.sources.includes(source)&&remote.historyReady?.includes(source)&&/^-[1-9]\d*$/.test(String(remote.historyOwners?.[source]||''))&&['waiting','scanning'].includes(v.state)):[]
    if(job&&(job.run!==plan?.run||job.owner!==String(remote.historyOwners?.[job.source]||'')||!entries.some(([source])=>source===job.source))){
      await close(job);job=null
    }
    if(!entries.length||remote.historyPaused)return
    if(!await chrome.permissions.contains({origins:['https://vk.ru/*','https://vk.com/*']})){await close(job);return}
    if(!job){
      const available=entries.filter(([source])=>(failures[plan.run+source]?.retry||0)<=clock())
      if(!available.length)return
      const win=(await chrome.windows.getAll({windowTypes:['normal']})).find(v=>!v.incognito)
      if(!win)return
      const [source]=available[0]
      const owner=String(remote.historyOwners?.[source]||'')
      const url='https://vk.ru/wall'+owner
      try{
        const tab=await chrome.tabs.create({windowId:win.id,url,active:false})
        await save({tabId:tab.id,source,owner,run:plan.run,started:clock()})
      }catch{
        const key=plan.run+source,next={count:(failures[key]?.count||0)+1,retry:clock()+5*60000}
        failures[key]=next
        await chrome.storage.session.set({[FAILURES]:failures})
        if(next.count>=3){try{await fail({source,run:plan.run})}catch{}}
      }
      return
    }
    async function failure(){
      const key=job.run+job.source,old=failures[key]||{count:0}
      const next={count:old.count+1,retry:clock()+5*60000}
      failures[key]=next
      await chrome.storage.session.set({[FAILURES]:failures})
      if(next.count>=3){
        try{await fail(job)}catch{}
      }
      await close(job)
    }
    const guard=async()=>{
      try{
        const tab=await chrome.tabs.get(job.tabId)
        const latest=await load()
        return !tab.active&&!taken.has(tab.id)&&!latest?.taken&&sameWall(tab,job.source,job.owner)&&latest?.tabId===tab.id
      }catch{return false}
    }
    if(!await guard()){await failure();return}
    const tab=await chrome.tabs.get(job.tabId)
    if(tab.status!=='complete'){
      if(clock()-job.started>120000)await failure()
      return
    }
    try{
      const result=await collect(tab,plan.sources[job.source],job,guard)
      delete failures[job.run+job.source]
      await chrome.storage.session.set({[FAILURES]:failures})
      if(result.state==='scanning'&&await guard())await save({...job,...result})
      else await close(job)
    }catch{await failure()}
  }
  const tick=()=>{
    const task=running.then(advance)
    running=task.catch(()=>{})
    return task
  }
  const activated=async id=>{taken.add(id);const job=await load();if(job?.tabId===id)await save({...job,taken:true})}
  const removed=async id=>{taken.delete(id);const job=await load();if(job?.tabId===id)await save(null)}
  return {tick,resume,activated,removed}
}
// A layout resize alone is not traversal. A date boundary needs distinct
// observed records, even when several pixels of the same cards are visible.
function historyProgress(previous,result,cutoff){
  const scroll=result.scroll||{}
  const signature=JSON.stringify([scroll.position,scroll.target,[...(result.candidateIds||[])].sort()])
  const progressed=signature!==previous.signature
  const unusable=scroll.visibility==='hidden'&&scroll.viewport<120
  const stagnant=progressed&&!unusable?0:(previous.stagnant||0)+1
  const dated=(result.records||[]).filter(v=>v.date)
  const old=Boolean(cutoff&&dated.length>=2&&dated.every(v=>
    new Date(v.date).toLocaleDateString('sv-SE',{timeZone:'Europe/Moscow'})<cutoff))
  const boundaryIds=old?new Set(previous.boundaryIds||[]):new Set()
  let boundary=old?previous.boundary||0:0
  if(progressed&&old&&dated.some(v=>!boundaryIds.has(v.url))){
    boundary++
    for(const v of dated)boundaryIds.add(v.url)
  }
  return {signature,stagnant,boundary,boundaryIds:[...boundaryIds],
    state:boundary>=2?'boundary':stagnant>=8?'stalled':'scanning'}
}
if(typeof module!=='undefined')module.exports={createHistoryMonitor,historyProgress}
