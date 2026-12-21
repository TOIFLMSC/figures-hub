'use strict'
const $=id=>document.getElementById(id)
async function send(type,extra={}){
  const [tab]=await chrome.tabs.query({active:true,currentWindow:true})
  const r=await chrome.runtime.sendMessage({type,tab:{id:tab.id,url:tab.url},...extra})
  if(!r?.ok)throw Error(r?.error||'Расширение не ответило.')
  return r.data
}
function status(text){$('status').textContent=text}
async function perform(type,extra){
  try{
    status('Обработка…')
    const result=await send(type,extra)
    if(type==='pair'){$('key').value='';status('Подключено. Выберите вкладку магазина.')}
    else if(type==='stop')status('Отслеживание этой вкладки остановлено.')
    else status('Прочитано '+result.posts+' · Заданий '+result.jobs+' · Пропущено '+(result.skipped+result.rejected))
  }catch(e){status(e.message)}
}
$('pair').onclick=()=>perform('pair',{token:$('key').value})
$('capture').onclick=()=>perform('capture')
$('stop').onclick=()=>perform('stop')
$('start').onclick=async()=>{
  try{
    const [tab]=await chrome.tabs.query({active:true,currentWindow:true})
    const url=new URL(tab.url)
    if(!['https://vk.ru','https://vk.com'].includes(url.origin))throw Error('Откройте сайт VK.')
    if(!confirm('Обновлять эту вкладку каждые 15 минут и сохранять открытые публикации?'))return
    if(!await chrome.permissions.request({origins:[url.origin+'/*']}))throw Error('Доступ к вкладке не предоставлен.')
    await perform('start')
  }catch(e){status(e.message)}
}
send('status').then(v=>status(v.paired?'Расширение подключено. Отслеживаемых вкладок: '+Object.keys(v.watches).length+
  Object.values(v.watches).filter(x=>x.error).map(x=>'\n'+x.source+' · '+x.error).join(''):'Введите код из локального приложения.'),e=>status(e.message))
