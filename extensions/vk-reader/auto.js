'use strict'

// One durable subscription list and one browser-owned tab at a time.
// The session record is deliberately not reused after Chromium restarts.
function createAutoMonitor({chrome, listSources, collect, report, normalWindows=async value=>value, clock=Date.now, runId=()=>crypto.randomUUID()}){
  const KEY='vkAuto', JOB='vkAutoJob', ALARM='vk-auto', MINUTE=60000
  const defaults={enabled:false,interval:120,sources:[],error:'',run:''}
  let work=Promise.resolve()
  let cancelRequested=false
  const takenTabs=new Set()
  const serialize=fn=>{
    const task=work.then(fn)
    work=task.catch(()=>{})
    return task
  }
  const load=async()=>({...defaults,...(await chrome.storage.local.get(KEY))[KEY]})
  const save=async state=>{
    await chrome.storage.local.set({[KEY]:state})
    if(state.enabled)await chrome.action.setBadgeText({text:String(state.sources.length)})
  }
  const job=async()=>(await chrome.storage.session.get(JOB))[JOB]
  const setJob=value=>value?chrome.storage.session.set({[JOB]:value}):chrome.storage.session.remove(JOB)
  const message=error=>String(error?.message||error).slice(0,300)
  const allowed=source=>/^https:\/\/vk\.ru\/[a-zA-Z0-9_.-]+$/.test(source)
  function sameWall(url,source){
    try{
      const actual=new URL(url), expected=new URL(source)
      return ['https://vk.ru','https://vk.com'].includes(actual.origin)&&
        !actual.search&&!actual.hash&&actual.pathname.replace(/\/$/,'').toLowerCase()===expected.pathname.toLowerCase()
    }catch{return false}
  }
  async function publish(state){
    try{
      await report({enabled:state.enabled,interval:state.interval,sources:state.sources,error:state.error})
    }catch{/* Server may be offline. The next alarm reports the persistent state. */}
  }
  async function forget(current){
    await setJob(null)
    if(!current)return
    try{
      const tab=await chrome.tabs.get(current.tabId)
      // A user may have opened or navigated this tab since the task began.
      if(!tab.active&&!current.taken&&!takenTabs.has(tab.id))
        await chrome.tabs.remove(tab.id)
    }catch{/* Closed by the user or browser. */}
  }
  async function ensureAlarm(){
    const state=await load()
    if(state.enabled&&!await chrome.alarms.get(ALARM))await chrome.alarms.create(ALARM,{periodInMinutes:1})
    if(!state.enabled)await chrome.alarms.clear(ALARM)
  }
  function fail(state,entry,error,status='error'){
    entry.state=status
    entry.error=message(error)
    entry.due=clock()+(state.interval===120?state.interval:5)*MINUTE
  }
  async function finish(state,current,entry){
    let tab
    try{tab=await chrome.tabs.get(current.tabId)}catch{
      fail(state,entry,'Вкладка была закрыта; повторим проверку.')
      await forget(current)
      return true
    }
    if(tab.active||current.taken||takenTabs.has(tab.id)){
      fail(state,entry,'Вкладка открыта пользователем; повторим отдельно.')
      await forget(current)
      return true
    }
    if(!sameWall(tab.pendingUrl||tab.url,current.source)){
      fail(state,entry,'Стена переадресовала запрос. Проверьте авторизацию VK.')
      await forget(current)
      return true
    }
    if(tab.status!=='complete'){
      if(clock()-current.started<2*MINUTE)return false
      fail(state,entry,'Страница не успела загрузиться.')
      await forget(current)
      return true
    }
    try{
      const guard=async()=>{
        const pending=await job()
        return !cancelRequested&&!takenTabs.has(tab.id)&&pending?.tabId===tab.id&&!pending.taken
      }
      if(!await guard())throw Error('Проверка отменена.')
      const result=await collect(tab,state.run,current.source,guard)
      if(!result.posts)throw Error('Стена не распознана. Проверьте вход и разметку VK.')
      Object.assign(entry,{state:'success',error:'',last_success:clock(),posts:result.posts,
        jobs:result.jobs||0,skipped:(result.skipped||0)+(result.rejected||0),
        dated:result.dated??null,with_photos:result.with_photos??null,photos:result.photos??null,details:result.details||'',
        due:clock()+state.interval*MINUTE})
      await save(state)
    }catch(error){
      fail(state,entry,error)
      await save(state)
    }
    await forget(current)
    return true
  }
  async function advance(){
    const state=await load()
    if(!state.enabled||cancelRequested)return
    let remote
    try{remote=await listSources();state.error=''}
    catch(error){
      state.error=message(error)
      await save(state)
      return
    }
    const available=new Set(remote.sources.filter(allowed))
    let current=await job()
    if(remote.monitorAllowed!==true){
      await forget(current)
      state.error='Сбор приостановлен в журнале Figures Hub.'
      for(const entry of state.sources)entry.state='paused'
      await save(state)
      await publish(state)
      return
    }
    for(const entry of state.sources){
      if(!available.has(entry.source)){
        entry.state='removed'
        entry.error='Источник удалён или его роль изменена в Figures Hub.'
      }else if(['removed','paused'].includes(entry.state)){
        entry.state='waiting';entry.due=clock();entry.error=''
      }else if(entry.state==='loading'&&current?.source!==entry.source){
        // Chromium restarted, so a previous loading record has no owned tab.
        entry.state='waiting'
        if(state.interval!==120)entry.due=clock()
      }
    }
    if(current){
      const entry=state.sources.find(v=>v.source===current.source)
      if(!entry||!available.has(entry.source)||current.run!==state.run){
        await forget(current)
      }else if(!await chrome.permissions.contains({origins:['https://vk.ru/*','https://vk.com/*']})){
        fail(state,entry,'Разрешите доступ к VK в расширении.','permission')
        await forget(current)
      }else if(!await finish(state,current,entry)){
        await save(state)
        await publish(state)
        return
      }
    }
    const due=state.sources.filter(v=>available.has(v.source)&&v.due<=clock()).sort((a,b)=>a.due-b.due)
    if(due.length&&!cancelRequested){
      const entry=due[0]
      if(!await chrome.permissions.contains({origins:['https://vk.ru/*','https://vk.com/*']})){
        for(const value of due)fail(state,value,'Нужно разрешение чтения VK.','permission')
      }else{
        entry.last_attempt=clock()
        entry.state='loading'
        entry.error=''
        entry.due=clock()+state.interval*MINUTE
        await save(state)
        try{
          const windows=await normalWindows(await chrome.windows.getAll({windowTypes:['normal']}))
          const win=windows.find(v=>v.focused&&!v.incognito)||windows.find(v=>!v.incognito)
          if(!win)throw Error('Ожидаем открытое окно браузера.')
          if(cancelRequested)return
          const tab=await chrome.tabs.create({windowId:win.id,url:entry.source,active:false})
          await setJob({tabId:tab.id,source:entry.source,started:clock(),run:state.run})
        }catch(error){fail(state,entry,error)}
      }
    }
    await save(state)
    await publish(state)
  }
  const tick=()=>serialize(advance)
  const start=(sources,interval)=>serialize(async()=>{
    const remote=await listSources()
    const approved=[...new Set(sources)].filter(v=>allowed(v)&&remote.sources.includes(v))
    if(!approved.length||approved.length!==new Set(sources).size||approved.length>40)
      throw Error('Проверьте выбранные сообщества в «Магазинах».')
    if(![15,30,60,120].includes(interval))throw Error('Выберите интервал проверки.')
    if(!await chrome.permissions.contains({origins:['https://vk.ru/*','https://vk.com/*']}))
      throw Error('Разрешите чтение VK в браузере.')
    const old=await load()
    await forget(await job())
    cancelRequested=false
    const state={enabled:true,interval,intervalMigrated:true,run:old.enabled?old.run:runId(),error:'',
      sources:approved.map(source=>({...old.sources.find(v=>v.source===source),source,state:'waiting',error:'',due:clock()}))}
    await save(state)
    await ensureAlarm()
    await publish(state)
    return state
  })
  const stop=()=>{
    cancelRequested=true
    return serialize(async()=>{
    const state=await load()
    state.enabled=false
    state.error=''
    await save(state)
    await forget(await job())
    await ensureAlarm()
    await chrome.action.setBadgeText({text:''})
    await publish(state)
    return state
    })
  }
  const resume=()=>serialize(async()=>{
    const state=await load()
    if(state.enabled&&!state.intervalMigrated&&state.interval===15){
      state.interval=120
      state.intervalMigrated=true
      for(const entry of state.sources){
        const last=Math.max(entry.last_attempt||0,entry.last_success||0)
        if(last)entry.due=last+state.interval*MINUTE
      }
      await save(state)
    }
    await ensureAlarm()
  })
  const force=()=>serialize(async()=>{
    const state=await load()
    if(!state.enabled)throw Error('Сначала включите автосбор.')
    const current=await job()
    for(const entry of state.sources)if(current?.source!==entry.source)entry.due=clock()
    await save(state)
    await ensureAlarm()
    return state
  })
  const onTab=async(id)=>{
    const pending=await job()
    if(pending?.tabId===id)await tick()
  }
  const activated=id=>{
    // Once a user has selected a managed tab, do not read or close it, even
    // when they switch away again before the next lifecycle event.
    takenTabs.add(id)
    return serialize(async()=>{
      const pending=await job()
      if(pending?.tabId===id)await setJob({...pending,taken:true})
    })
  }
  const removed=id=>{takenTabs.delete(id);return onTab(id)}
  return {start,stop,tick,resume,force,onTab,activated,removed,status:load}
}
if(typeof module!=='undefined')module.exports={createAutoMonitor}
