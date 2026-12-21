'use strict'
const BASE='http://127.0.0.1:8787/api/vk/extension/'
const INTERVAL=15*60*1000
async function request(path,token,body){
  const r=await fetch(BASE+path,{method:body?'POST':'GET',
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
  const {sources}=await request('sources',token)
  if(!tab?.url)throw Error('Откройте вкладку магазина.')
  const url=new URL(tab.url)
  if(!['vk.ru','vk.com'].includes(url.hostname)||url.protocol!=='https:')throw Error('Откройте страницу ВКонтакте.')
  const path=url.pathname.replace(/\/$/,'').toLowerCase()
  const source=sources.find(s=>new URL(s).pathname.replace(/\/$/,'').toLowerCase()===path)
  if(!source)throw Error('Сообщество не добавлено в магазинах Figures Hub.')
  return {source,token,origin:url.origin}
}
async function capture(tab,watch=false,baseline=false){
  const {source,token}=await sourceFor(tab)
  await chrome.scripting.executeScript({target:{tabId:tab.id},files:['capture.js']})
  const [{result}]=await chrome.scripting.executeScript({target:{tabId:tab.id},
    func:value=>globalThis.figuresHubCollect(value),args:[source]})
  if(result?.error)throw Error(result.error)
  if(!result?.records?.length)throw Error('Нет распознанных полностью раскрытых постов. Раскройте текст или прокрутите стену.')
  const imported=await request('import',token,{source,records:result.records,watch,baseline})
  return {...imported,skipped:result.skipped}
}
async function watches(){
  return (await chrome.storage.session.get('watches')).watches||{}
}
async function saveWatches(map){
  await chrome.storage.session.set({watches:map})
  await chrome.action.setBadgeText({text:Object.keys(map).length?String(Object.keys(map).length):''})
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
      await chrome.storage.local.set({pairing:token})
      await saveWatches({})
      return {sources:data.sources}
    }
    if(message.type==='capture')return capture(tab,false)
    if(message.type==='start')return start(tab)
    if(message.type==='stop'){await stop(tab.id);return {}}
    if(message.type==='status')return {paired:!!(await chrome.storage.local.get('pairing')).pairing,
      watches:await watches()}
    throw Error('Неизвестная команда.')
  })().then(data=>reply({ok:true,data}),error=>reply({ok:false,error:String(error.message||error)}))
  return true
})
chrome.alarms.onAlarm.addListener(async alarm=>{
  if(alarm.name!=='monitor')return
  const map=await watches()
  for(const [id,entry] of Object.entries(map)){
    if(entry.due>Date.now())continue
    try{
      const tab=await chrome.tabs.get(Number(id))
      const candidate=await sourceFor(tab)
      if(candidate.source!==entry.source||candidate.origin!==entry.origin||new URL(tab.url).search||new URL(tab.url).hash)
        throw Error('Вкладка изменилась.')
      entry.pending=true;entry.due=Date.now()+INTERVAL
      await saveWatches(map)
      await chrome.tabs.reload(tab.id)
    }catch{
      delete map[id];await saveWatches(map)
    }
  }
})
chrome.tabs.onUpdated.addListener(async (id,change,tab)=>{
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
chrome.tabs.onRemoved.addListener(id=>stop(id))
