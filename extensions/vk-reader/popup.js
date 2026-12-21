'use strict'
const $=id=>document.getElementById(id)
let current=null,busy=false,editing=false,reconnecting=false
async function send(type,extra={}){
  const [tab]=await chrome.tabs.query({active:true,currentWindow:true})
  const r=await chrome.runtime.sendMessage({type,tab:tab?{id:tab.id,url:tab.url}:null,...extra})
  if(!r?.ok)throw Error(r?.error||'Расширение не ответило.')
  return r.data
}
function status(text){$('status').textContent=text}
function formatTime(value){return value?new Date(value).toLocaleString('ru-RU',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}):'—'}
function render(data){
  current=data
  $('pairPanel').hidden=data.paired&&!reconnecting
  $('autoPanel').hidden=!data.paired
  $('manualPanel').hidden=!data.paired
  const a=data.auto
  $('autoState').textContent=a.enabled?'Автосбор включён · каждые '+a.interval+' мин':'Автосбор выключен'
  if(a.error||data.error)$('autoState').textContent+=' · '+(a.error||data.error)
  $('autoState').className=a.error||data.error?'error':'state'
  $('intervalLabel').hidden=a.enabled
  $('autoStart').hidden=a.enabled
  $('autoStop').hidden=!a.enabled
  $('autoCheck').hidden=!a.enabled
  $('grant').hidden=!a.enabled||!a.sources.some(v=>v.state==='permission')
  $('start').disabled=a.enabled
  $('stop').disabled=a.enabled
  if(a.enabled||!editing){
    const selected=new Set(a.sources.map(v=>v.source))
    const sources=a.enabled?a.sources.map(v=>v.source):data.sources
    $('sources').replaceChildren()
    for(const source of sources){
      const row=document.createElement('div');row.className='source'
      const label=document.createElement('label')
      const checkbox=document.createElement('input')
      checkbox.type='checkbox';checkbox.value=source;checkbox.checked=a.enabled||!selected.size||selected.has(source)
      checkbox.disabled=a.enabled
      checkbox.onchange=()=>{editing=true;$('autoStart').disabled=!document.querySelector('#sources input:checked')}
      label.append(checkbox,document.createTextNode(new URL(source).pathname.slice(1)))
      row.append(label)
      const entry=a.sources.find(v=>v.source===source)
      const notes=document.createElement('small')
      if(a.enabled&&entry){
        const states={waiting:'В очереди',loading:'Читаем страницу',success:'Проверено',error:'Повторим',permission:'Нужно разрешение',removed:'Источник отключён',paused:'На паузе'}
        notes.textContent=states[entry.state]||'В очереди'
        if(entry.last_success)notes.textContent+=' · '+formatTime(entry.last_success)+' · записей '+(entry.posts||0)
        if(entry.photos!=null)notes.textContent+=' · фото '+entry.photos+' · с датой '+entry.dated
        if(entry.skipped)notes.textContent+=' · пропущено '+entry.skipped
        if(entry.error){notes.textContent+=' · '+entry.error;notes.className='error'}
        if(entry.due&&!['paused','removed'].includes(entry.state))notes.textContent+=' · снова '+formatTime(entry.due)
      }else notes.textContent=source
      row.append(notes)
      $('sources').append(row)
    }
    $('interval').value=String(a.interval)
    $('autoStart').disabled=!sources.length||!!data.error
  }
}
async function refresh(){
  if(busy)return
  try{render(await send('status'))}catch(e){status(e.message)}
}
async function perform(type,extra={}){
  if(busy)return
  busy=true
  try{
    status('Обработка…')
    const result=await send(type,extra)
    editing=false
    if(type==='pair'){$('key').value='';reconnecting=false;status('Подключено. Выберите магазины и включите автосбор.')}
    else if(type==='autoStart')status('Автосбор запущен. Первая выборка сохраняется без рассылки.')
    else if(type==='autoStop')status('Автосбор остановлен.')
    else if(type==='autoCheck')status('Проверка выбранных магазинов поставлена в очередь.')
    else if(type==='stop')status('Отслеживание этой вкладки остановлено.')
    else status('Прочитано '+result.posts+' · Заданий '+result.jobs+' · Пропущено '+((result.skipped||0)+result.rejected))
  }catch(e){status(e.message)}
  finally{busy=false;await refresh()}
}
$('pair').onclick=()=>perform('pair',{token:$('key').value})
$('reconnect').onclick=()=>{reconnecting=true;$('pairPanel').hidden=false;$('key').focus()}
$('capture').onclick=()=>perform('capture')
$('stop').onclick=()=>perform('stop')
$('autoStop').onclick=()=>perform('autoStop')
$('autoCheck').onclick=()=>perform('autoCheck')
$('grant').onclick=async()=>{
  try{
    if(!await chrome.permissions.request({origins:['https://vk.ru/*','https://vk.com/*']}))throw Error('Доступ к VK не предоставлен.')
    await perform('autoCheck')
  }catch(e){status(e.message)}
}
$('interval').onchange=()=>{editing=true}
$('autoStart').onclick=async()=>{
  try{
    const sources=[...document.querySelectorAll('#sources input:checked')].map(v=>v.value)
    const interval=Number($('interval').value)
    if(!sources.length)throw Error('Выберите хотя бы один магазин.')
    if(!await chrome.permissions.request({origins:['https://vk.ru/*','https://vk.com/*']}))throw Error('Доступ к VK не предоставлен.')
    await perform('autoStart',{sources,interval})
  }catch(e){status(e.message)}
}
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
refresh()
setInterval(()=>{if(current?.auto.enabled)refresh()},4000)
