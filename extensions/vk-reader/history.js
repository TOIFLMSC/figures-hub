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
      if(!tab.active&&!job.taken&&!taken.has(job.tabId)&&sameWall(tab,job.source))await chrome.tabs.remove(job.tabId)
    }catch{}
  }
  function sameWall(tab,source){
    try{
      const url=new URL(tab.pendingUrl||tab.url),selected=new URL(source)
      return ['https://vk.ru','https://vk.com'].includes(url.origin)&&!url.hash&&!url.search&&
        url.pathname.replace(/\/$/,'').toLowerCase()===selected.pathname.toLowerCase()
    }catch{return false}
  }
  async function advance(){
    const remote=await listSources(),plan=remote.history
    let job=await load()
    const failures=(await chrome.storage.session.get(FAILURES))[FAILURES]||{}
    const entries=plan?.active&&remote.monitorAllowed?Object.entries(plan.sources).filter(([source,v])=>
      remote.sources.includes(source)&&remote.historyReady?.includes(source)&&['waiting','scanning'].includes(v.state)):[]
    if(job&&(job.run!==plan?.run||!entries.some(([source])=>source===job.source))){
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
      const tab=await chrome.tabs.create({windowId:win.id,url:source,active:false})
      await save({tabId:tab.id,source,run:plan.run,started:clock()})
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
        return !tab.active&&!taken.has(tab.id)&&!latest?.taken&&sameWall(tab,job.source)&&latest?.tabId===tab.id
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
if(typeof module!=='undefined')module.exports={createHistoryMonitor}
