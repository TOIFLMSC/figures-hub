'use strict'
importScripts('auto.js','history.js','visible_history.js')
const BASE='http://127.0.0.1:8787/api/vk/extension/'
const INTERVAL=15*60*1000
async function request(path,token,body){
  const r=await fetch(BASE+path,{method:body?'POST':'GET',signal:AbortSignal.timeout(12000),
    headers:{Authorization:'Bearer '+token,...(body?{'Content-Type':'application/json'}:{})},
    ...(body?{body:JSON.stringify(body)}:{})})
  const data=await r.json()
  if(!r.ok)throw Error(typeof data.detail==='string'?data.detail:'Ошибка локального импорта.')
  return data
}
async function connected(){
  const {pairing}=await chrome.storage.local.get('pairing')
  if(!pairing)throw Error('Введите код подключения из Figures Hub.')
  return pairing
}
async function sourceFor(tab){
  const token=await connected()
  const {sources,monitorAllowed}=await request('sources',token)
  if(!tab?.url)throw Error('Откройте вкладку магазина.')
  const url=new URL(tab.url)
  if(!['https://vk.ru','https://vk.com'].includes(url.origin))throw Error('Откройте страницу ВКонтакте.')
  const path=url.pathname.replace(/\/$/,'').toLowerCase()
  const source=sources.find(s=>new URL(s).pathname.replace(/\/$/,'').toLowerCase()===path)
  if(!source)throw Error('Сообщество не добавлено в магазинах Figures Hub.')
  return {source,token,origin:url.origin,monitorAllowed}
}
async function capture(tab,watch=false,baseline=false,automatic_run='',guard=async()=>true){
  const {source,token,monitorAllowed}=await sourceFor(tab)
  if(watch&&!monitorAllowed)throw Error('Сбор приостановлен в журнале Figures Hub.')
  let result
  const records=new Map(),candidates=new Set()
  for(let attempt=0;attempt<(automatic_run?3:1);attempt++){
    if(automatic_run)await new Promise(resolve=>setTimeout(resolve,1500))
    if(!await guard())throw Error('Проверка отменена.')
    const latest=await chrome.tabs.get(tab.id)
    if(automatic_run&&(latest.active||new URL(latest.url).search||new URL(latest.url).hash))
      throw Error('Вкладка изменилась во время сбора.')
    const candidate=await sourceFor(latest)
    if(candidate.source!==source)throw Error('Адрес сообщества изменился.')
    if(watch&&!candidate.monitorAllowed)throw Error('Сбор приостановлен в журнале Figures Hub.')
    await chrome.scripting.executeScript({target:{tabId:tab.id},files:['capture.js']})
    if(automatic_run){
      const [{result:expanded}]=await chrome.scripting.executeScript({target:{tabId:tab.id},
        func:value=>globalThis.figuresHubExpand(value),args:[source]})
      if(expanded)await new Promise(resolve=>setTimeout(resolve,1000))
      if(!await guard())throw Error('Проверка отменена.')
    }
    ;[{result}]=await chrome.scripting.executeScript({target:{tabId:tab.id},
      func:value=>globalThis.figuresHubCollect(value),args:[source]})
    if(result?.error)throw Error(result.error)
    for(const url of result?.candidateIds||[])candidates.add(url)
    for(const post of result?.records||[])if(records.size<100||records.has(post.url))records.set(post.url,post)
    if(records.size&&[...candidates].every(url=>records.has(url)))break
    if(automatic_run&&attempt<2&&await guard())await chrome.scripting.executeScript({target:{tabId:tab.id},
      func:value=>globalThis.figuresHubAdvance(value),args:[source]})
  }
  if(!records.size)throw Error('Нет распознанных постов. '+(result?.diagnostic||'Раскройте текст или прокрутите стену.'))
  const latest=await chrome.tabs.get(tab.id)
  if((await sourceFor(latest)).source!==source||automatic_run&&(latest.active||new URL(latest.url).search||new URL(latest.url).hash))
    throw Error('Вкладка изменилась во время сбора.')
  if(!await guard())throw Error('Проверка отменена.')
  const imported=await request('import',token,{source,records:[...records.values()],watch,baseline,automatic_run})
  const skipped=[...candidates].filter(url=>!records.has(url)).length
  const details=[]
  if(skipped)details.push(result?.diagnostic||'Часть карточек ещё не загрузилась.')
  if(imported.dated!=null&&imported.dated<imported.posts)
    details.push('Даты не распознаны у '+(imported.posts-imported.dated)+(result?.dateHints?.length?' · '+result.dateHints.join(' / '):''))
  return {...imported,skipped,details:details.join(' · ').slice(0,400)}
}
const auto=createAutoMonitor({
  chrome,normalWindows:windows=>visibleHistory.normalWindows(windows),listSources:async()=>request('sources',await connected()),
  collect:async(tab,run,source,guard)=>{
    if((await sourceFor(tab)).source!==source)throw Error('Адрес сообщества изменился.')
    return capture(tab,true,false,run,guard)
  },
  report:async data=>request('report',await connected(),data)
})

async function collectHistory(tab,entry,job,guard,visibleOnly=false){
  const token=await connected(),remote=await request('sources',token),source=job.source
  const owner=String(remote.historyOwners?.[source]||'')
  if(!remote.sources.includes(source)||!remote.monitorAllowed||job.owner!==owner||!/^-[1-9]\d*$/.test(owner)||!await guard())
    throw Error('Исторический сбор приостановлен или адрес стены изменился.')
  async function submit(payload,progress){
    try{
      const result=await request('history',token,payload)
      const {signature,stagnant,boundary,boundaryIds}=progress
      return {signature,stagnant,boundary,boundaryIds,state:result.progress.state}
    }catch(error){
      if(visibleOnly&&(error.message==='Ожидается разбор исторической очереди.'||
        ['TimeoutError','TypeError','AbortError'].includes(error.name)))
        return {...progress,pendingBatch:payload,state:'backpressure'}
      throw error
    }
  }
  if(job.pendingBatch)return submit(job.pendingBatch,job)
  const records=new Map(),candidates=new Set()
  let progress=job,scroll={}
  const hide=()=>{progress={...progress,state:'visibility'}}
  const unusable=metrics=>metrics.visibility!=='visible'||metrics.viewport<120
  async function canContinue(){
    if(await guard())return true
    if(visibleOnly&&await guard(false)){hide();return false}
    throw Error('Исторический сбор отменён.')
  }
  for(let step=0;step<8;step++){
    if(!await canContinue())break
    await chrome.scripting.executeScript({target:{tabId:tab.id},files:['capture.js']})
    if(visibleOnly){
      const [{result:metrics}]=await chrome.scripting.executeScript({target:{tabId:tab.id},
        func:(value,id)=>globalThis.figuresHubHistoryStatus(value,id),args:[source,owner]})
      if(metrics.error)throw Error(metrics.error)
      scroll=metrics
      if(unusable(scroll)){hide();break}
    }
    await chrome.scripting.executeScript({target:{tabId:tab.id},
      func:(value,id,visible)=>globalThis.figuresHubExpand(value,true,id,visible),args:[source,owner,visibleOnly]})
    await new Promise(resolve=>setTimeout(resolve,1600))
    if(!await canContinue())break
    const [{result}]=await chrome.scripting.executeScript({target:{tabId:tab.id},
      func:(value,id,visible)=>globalThis.figuresHubCollect(value,true,id,visible),args:[source,owner,visibleOnly]})
    if(result.error)throw Error(result.error)
    scroll=result.scroll||{}
    if(visibleOnly&&result.paused){hide();break}
    for(const url of result.candidateIds||[])candidates.add(url)
    for(const post of result.records||[])records.set(post.url,post)
    progress=historyProgress(progress,result,entry.cutoff)
    if(progress.state!=='scanning')break
    const [{result:stepResult}]=await chrome.scripting.executeScript({target:{tabId:tab.id},
      func:(value,id,visible)=>globalThis.figuresHubHistoryStep(value,id,visible),args:[source,owner,visibleOnly]})
    if(stepResult?.error)throw Error(stepResult.error)
    if(visibleOnly&&stepResult?.paused){scroll=stepResult;hide();break}
    if(records.size>=140)break
  }
  if(!await guard(!visibleOnly))throw Error('Исторический сбор отменён.')
  const missing=[...candidates].filter(url=>!records.has(url)).length
  return submit({source,run:job.run,records:[...records.values()].slice(0,200),
    state:progress.state,missing,...(scroll.target?{scroll}:{}),stagnant:progress.stagnant||0},progress)
}
const history=createHistoryMonitor({
  chrome,
  listSources:async()=>request('sources',await connected()),
  fail:async job=>request('history',await connected(),{source:job.source,run:job.run,records:[],state:'stalled',missing:0}),
  collect:collectHistory
})
const visibleHistory=createVisibleHistory({
  chrome,listSources:async()=>request('sources',await connected()),collect:collectHistory,
  report:async(plan,state)=>request('history-window',await connected(),{run:plan.run,generation:plan.generation,state})
})
async function historyTick(){
  await history.tick()
  await visibleHistory.tick()
}
function wakeAuto(){
  auto.resume().then(()=>auto.tick()).catch(()=>{})
  history.resume().then(()=>historyTick()).catch(()=>{})
}
chrome.runtime.onStartup.addListener(wakeAuto)
chrome.runtime.onInstalled.addListener(wakeAuto)
chrome.storage.local.setAccessLevel({accessLevel:'TRUSTED_CONTEXTS'}).catch(()=>{})
auto.resume().catch(()=>{})
history.resume().catch(()=>{})
async function watches(){
  return (await chrome.storage.session.get('watches')).watches||{}
}
async function saveWatches(map){
  await chrome.storage.session.set({watches:map})
  if(!(await auto.status()).enabled)await chrome.action.setBadgeText({text:Object.keys(map).length?String(Object.keys(map).length):''})
}
async function stop(id){
  const map=await watches()
  delete map[id]
  await saveWatches(map)
}
async function start(tab){
  const {source,origin}=await sourceFor(tab)
  if(new URL(tab.url).search||new URL(tab.url).hash)throw Error('Для мониторинга откройте основную страницу сообщества.')
  if(!await chrome.permissions.contains({origins:[origin+'/*']}))throw Error('Разрешите чтение выбранного сайта в браузере.')
  const result=await capture(tab,true,true)
  const map=await watches()
  map[tab.id]={source,origin,due:Date.now()+INTERVAL}
  await saveWatches(map)
  await chrome.alarms.create('monitor',{periodInMinutes:1})
  return result
}
chrome.runtime.onMessage.addListener((message,sender,reply)=>{
  if(sender.id!==chrome.runtime.id)return
  ;(async()=>{
    const tab=message.tab
    if(message.type==='pair'){
      const token=String(message.token||'').trim()
      const data=await request('sources',token)
      await auto.stop()
      await chrome.storage.local.set({pairing:token})
      await saveWatches({})
      return {sources:data.sources}
    }
    if(message.type==='capture')return capture(tab,false)
    if(message.type==='start'){
      if((await auto.status()).enabled)throw Error('Автосбор уже включён для магазинов.')
      return start(tab)
    }
    if(message.type==='stop'){await stop(tab.id);return {}}
    if(message.type==='autoStart'){
      await saveWatches({})
      await chrome.alarms.clear('monitor')
      const state=await auto.start(message.sources,message.interval)
      auto.tick().catch(()=>{})
      return state
    }
    if(message.type==='autoStop')return auto.stop()
    if(message.type==='autoCheck'){
      const state=await auto.force()
      auto.tick().catch(()=>{})
      return state
    }
    if(message.type==='status'){
      const paired=!!(await chrome.storage.local.get('pairing')).pairing
      let sources=[],error=''
      if(paired)try{sources=(await request('sources',await connected())).sources}catch(e){error=e.message}
      return {paired,watches:await watches(),auto:await auto.status(),sources,error}
    }
    throw Error('Неизвестная команда.')
  })().then(data=>reply({ok:true,data}),error=>reply({ok:false,error:String(error.message||error)}))
  return true
})
chrome.alarms.onAlarm.addListener(async alarm=>{
  if(alarm.name==='vk-history'){await historyTick();return}
  if(alarm.name==='vk-auto'){await auto.tick();return}
  if(alarm.name!=='monitor')return
  const map=await watches()
  for(const [id,entry] of Object.entries(map)){
    if(entry.due>Date.now())continue
    try{
      const tab=await chrome.tabs.get(Number(id))
      const candidate=await sourceFor(tab)
      if(candidate.source!==entry.source||candidate.origin!==entry.origin||new URL(tab.url).search||new URL(tab.url).hash)
        throw Error('Вкладка изменилась.')
      if(!candidate.monitorAllowed){
        entry.due=Date.now()+60000;await saveWatches(map);continue
      }
      entry.pending=true;entry.due=Date.now()+INTERVAL
      await saveWatches(map)
      await chrome.tabs.reload(tab.id)
    }catch{
      delete map[id];await saveWatches(map)
    }
  }
})
chrome.tabs.onUpdated.addListener(async (id,change,tab)=>{
  if(change.status==='complete'||change.url)auto.onTab(id).catch(()=>{})
  const map=await watches(),entry=map[id]
  if(!entry)return
  if(change.url){
    try{
      const candidate=await sourceFor(tab)
      if(candidate.source!==entry.source||candidate.origin!==entry.origin||new URL(tab.url).search||new URL(tab.url).hash){await stop(id);return}
    }catch{await stop(id);return}
  }
  if(change.status==='complete'&&entry.pending){
    entry.pending=false
    await saveWatches(map)
    // Rendered cards may load after the page's load event. Wait briefly, then inspect DOM.
    setTimeout(async()=>{
      try{
        const current=(await watches())[id]
        if(!current)return
        const live=await chrome.tabs.get(id)
        const candidate=await sourceFor(live)
        if(candidate.source!==current.source||candidate.origin!==current.origin||new URL(live.url).search||new URL(live.url).hash){await stop(id);return}
        await capture(live,true)
        const latest=await watches()
        if(latest[id]){delete latest[id].error;await saveWatches(latest)}
      }catch(error){
        const current=await watches()
        if(current[id]){current[id].error=String(error.message||error);await saveWatches(current)}
      }
    },1500)
  }
})
chrome.tabs.onRemoved.addListener(id=>{history.removed(id).catch(()=>{});auto.removed(id).catch(()=>{});stop(id).catch(()=>{})})
chrome.tabs.onActivated.addListener(info=>{history.activated(info.tabId).catch(()=>{});auto.activated(info.tabId).catch(()=>{})})
