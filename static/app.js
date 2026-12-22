'use strict'
const demo = new URLSearchParams(location.search).get('demo')==='1'
const pages={library:'Библиотека',interests:'Мои интересы',favorites:'Избранное',search:'Поиск',shops:'Магазины',jobs:'Журнал'}
const kinds=['Тема','Персонаж','Тайтл','Игра','Стиль','Категория','Производитель','NSFW']
const sorts={relevance:'По совпадению',price:'Сначала дешевле',stock:'Сначала в наличии',days:'Сначала быстрее',height:'По высоте'}
const availability={stock:'В наличии',preorder:'Предзаказ',order:'Под заказ',preview:'Анонс',ended:'Предзаказ завершён',sold:'Нет в наличии',check:'Требует проверки'}
const conditions={new:'Новая',open:'Распакована',used:'Б/у',unknown:'Состояние не указано'}
const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'",'&#39;')
const options=(list,ch)=>list.map((v,i)=>'<option value="'+i+'" '+(i===ch?'selected':'')+'>'+esc(v)+'</option>').join('')
const pick=(map,key)=>Object.entries(map).map(([k,v])=>'<option value="'+esc(k)+'" '+(key==k?'selected':'')+'>'+esc(v)+'</option>').join('')
const money=(v,c='RUB')=>v==null?'Неизвестно':v.toLocaleString('ru-RU',{maximumFractionDigits:2})+' '+({RUB:'₽',USD:'$',EUR:'€',JPY:'JPY',CNY:'CNY'})[c]
const stamp=v=>v?new Date(v).toLocaleString('ru-RU',{day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',timeZone:'Europe/Moscow'}):'Пока не проверено'
const issues=v=>v?.length?'<details><summary>Что уточнить · '+v.length+'</summary><ul>'+v.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul></details>':''
const button=(label,id,css='btn')=>'<button class="'+css+'" id="'+id+'">'+esc(label)+'</button>'
const qa=(selector,fn)=>document.querySelectorAll(selector).forEach(fn)
let state, page, timer, observer, serial=0, snapshot='', interest=0, search=0, order='', phrase='', statusFilter=''
function tell(message){
  clearTimeout(timer)
  $('#status').textContent=message
  timer=setTimeout(()=>$('#status').textContent='',3800)
}
function popup(html,big=false){
  panel.onkeydown=null
  panel.className=big?'':'small'
  panel.innerHTML='<div class="panel"><button class="close" aria-label="Закрыть">'+icon('x')+'</button>'+html+'</div>'
  $('.close').onclick=()=>panel.close()
  if(!panel.open)panel.showModal()
  panel.scrollTop=0
}
panel.onclick=e=>{if(e.target===panel)panel.close()}
async function api(path,body){
  const res=await fetch('/api/'+path+'?demo='+demo,body?{method:'POST',headers:{'X-Tirazh':'1','Content-Type':'application/json'},body:JSON.stringify(body)}:{})
  const data=await res.json()
  if(!res.ok)throw Error(typeof data.detail==='string'?data.detail:'Проверьте поля и допустимые значения.')
  return data
}
async function change(path,body){
  const reply=await api(path,body)
  if(path==='searches'){search=reply.id;order=body.sort;phrase='';statusFilter=''}
  if(path==='interest/remove' && interest===body.id)interest=0
  if(panel.open)panel.close()
  await reload()
  return reply
}
function action(path,body){change(path,body).catch(e=>tell(e.message))}
function editor(q={},once=false,copy=false){
  const edit=!!q.id&&!once&&!copy, title=once?'Разовый поиск':edit?'Изменить интерес':'Добавить интерес'
  const months=q.months===undefined?12:q.months
  const depth={'0':'Только новые публикации','1':'За месяц','3':'За 3 месяца','6':'За полгода','12':'За год','24':'За 2 года',all:'Вся история',custom:'Указать в месяцах'}
  const value=months==null?'all':months in depth?String(months):'custom'
  popup('<h2 id="title">'+title+'</h2><form class="stack" id="settings">'+
    '<label>Искать по<select id="kind">'+options(kinds,Math.max(0,kinds.indexOf(q.kind)))+'</select></label>'+
    '<label>Название<input class="text" required maxlength="180" id="query" placeholder="Персонаж, игра, серия или тема" value="'+esc(q.query)+'"></label>'+
    '<label>Другие написания<input class="text" id="aliases" placeholder="Через запятую" value="'+esc(q.aliases?.join(', '))+'"></label>'+
    '<div class="two"><label>История публикаций<select id="months">'+pick(depth,value)+'</select></label>'+
    '<label>Сортировка<select id="sorting">'+pick(sorts,q.sort||'relevance')+'</select></label></div>'+
    '<input type="number" id="custom" aria-label="Число месяцев" min="1" max="1200" value="'+(months||12)+'">'+
    '<details '+(q.height||q.budget||q.scales?.length||q.available?'open':'')+'><summary>Масштаб, высота, бюджет и наличие</summary>'+
    '<div class="stack"><label>Допустимые масштабы<input class="text" id="scales" placeholder="1/7, 1/8" value="'+esc(q.scales?.join(', '))+'"></label>'+
    '<div class="two"><label>До, см<input type="number" min=".1" max="1000" step=".1" id="height" value="'+(q.height||'')+'"></label>'+
    '<label>Бюджет до, ₽<input type="number" min="1" max="1000000000" id="budget" value="'+(q.budget||'')+'"></label></div>'+
    '<label>Цена от, ₽<input type="number" min="1" max="1000000000" id="minimum" value="'+(q.minimum||'')+'"></label>'+
    '<label class="choice"><input type="checkbox" id="available" '+(q.available?'checked':'')+'>Только доступные предложения</label>'+
    '<small>При включённом ограничении пропускаем карточки, где значение неизвестно.</small></div></details>'+
    preferences(q,once)+(once?'':'<label class="choice"><input type="checkbox" id="notify" '+(q.notify?'checked':'')+'>Получать уведомления по интересу</label>')+
    '<small>'+(once?'Результаты останутся в истории. ':'Сначала соберём подходящие издания без рассылки. ')+
    (demo?'Учебная база. Попробуйте «Каэдэ», «Соляная обсерватория» или NSFW.':state.config.codex?'Codex проверит написания и открытые площадки.':'Codex выключен. Сейчас поиск идёт только по сохранённым карточкам.')+
    (!once&&!state.config.bot?' Без бота новые уведомления попадут только в журнал.':'')+'</small>'+
    '<p class="red" role="alert"></p><button class="btn primary">'+(once?'Найти':edit?'Сохранить изменения':'Добавить интерес')+'</button></form>')
  function controls(){
    const adult=kinds[$('#kind').selectedIndex]==='NSFW'
    const field=$('#query')
    if(adult)field.value='NSFW'
    else if(field.readOnly)field.value=''
    field.readOnly=adult
    $('#custom').hidden=$('#custom').disabled=$('#months').value!=='custom'
    $('#custom').required=!$('#custom').disabled
  }
  $('#kind').onchange=$('#months').onchange=controls
  controls()
  $('#query').focus()
  $('#settings').onsubmit=async e=>{
    e.preventDefault()
    const list=id=>$(id).value.split(',').map(i=>i.trim()).filter(Boolean)
    const val=id=>$(id).value?Number($(id).value):null
    const data={id:edit?q.id:0,query:$('#query').value.trim(),kind:kinds[$('#kind').selectedIndex],
      months:$('#months').value==='all'?null:$('#custom').disabled?val('#months'):val('#custom'),
      aliases:list('#aliases'),height:val('#height'),budget:val('#budget'),minimum:val('#minimum'),scales:list('#scales'),...readPreferences(),
      sort:$('#sorting').value,available:$('#available').checked,notify:!!$('#notify')?.checked}
    const submit=e.submitter
    submit.disabled=true
    try{
      const r=await change(once?'searches':'interests',data)
      if(!once){
        interest=r.id
        order=data.sort
        if(page==='search')location.hash='library'
        else if(page==='library'){phrase='';statusFilter='';gallery()}
        tell('Интерес сохранён')
      }
    }catch(err){$('#settings [role="alert"]').textContent=err.message}
    finally{submit.disabled=false}
  }
}
function interestsPage(){
  app.innerHTML='<section class="box"><div class="line"><h1>Мои интересы</h1>'+button('+ Добавить интерес','add','btn primary')+'</div>'+
    '<p class="sub">Выберите, что попадёт в библиотеку. Для каждой темы можно задать свою глубину поиска и уведомления.</p>'+
    (!demo&&!state.config.codex?'<p class="meta">Внешний сбор выключен. Пока доступны совпадения по сохранённым карточкам. <a class="link" href="#jobs">Журнал</a></p>':'')+
    (state.interests.length?'':'<p class="inset">Начните с персонажа, игры или категории. Для поиска без подписки откройте <a href="#search" class="link">разовый поиск</a>.</p>')+
    state.interests.map(q=>'<article class="row interest-row">'+interestArt(q)+'<div class="grow"><small>'+esc(q.kind)+' · '+(q.paused?'На паузе':q.months===null?'Вся история':q.months?q.months+' мес.':'Только новые')+(q.notify?' · Уведомления':'')+'</small>'+
    '<h3><button data-view="'+q.id+'">'+esc(q.query)+' →</button></h3><p class="sub">'+esc(q.franchise||q.aliases.join(' · '))+'</p>'+
    '<small>В библиотеке '+state.library.filter(g=>g.matches.includes(q.id)).length+' · '+stamp(q.checked)+'</small>'+issues(q.gaps)+'</div>'+
    '<div class="tools">'+(q.paused||(!demo&&!state.config.codex)?'':'<button class="btn" data-act="refresh">Обновить</button>'+
    (Object.keys(q.offsets||{}).length?'<button class="btn" data-act="more">Искать глубже</button>':''))+
    '<button class="btn" data-act="edit">Изменить</button><button class="link" data-act="pause">'+(q.paused?'Продолжить':'Пауза')+'</button>'+
    '<button class="link red" data-act="remove">Удалить</button></div></article>').join('')+'</section>'
  $('#add').onclick=()=>editor()
  qa('article', (row,i)=>{
    const q=state.interests[i]
    row.querySelector('[data-view]').onclick=()=>{interest=q.id;location.hash='library'}
    row.querySelectorAll('[data-act]').forEach(b=>b.onclick=()=>{
      const op=b.dataset.act
      if(op==='edit')return editor(q)
      if(op==='remove'){
        popup('<h2 id="title">Удалить интерес?</h2><p class="inset">Сбор по теме «'+esc(q.query)+'» остановится. В библиотеке останутся избранное, добавленные вручную издания и совпадения с другими интересами. Остальное уйдёт в архив.</p>'+button('Удалить интерес','confirm','btn primary full'))
        $('#confirm').onclick=()=>action('interest/remove',{id:q.id})
      }else action('interest/'+op,{id:q.id})
    })
  })
}
const availabilityKey=d=>d.availability?.code||(d.status==='archive'?'check':d.status)
const badge=d=>'<span class="badge s'+Object.keys(availability).indexOf(availabilityKey(d))+'">'+availability[availabilityKey(d)]+'</span>'
const facts=d=>[d.maker,d.scale,d.height_cm?d.height_cm+' см':''].filter(Boolean).join(' · ')
const quoteRange=d=>d.total_range||d.costs?.total
const cost=d=>d.status==='archive'?(d.price?money(d.price,d.currency):'Справочно'):d.total!=null?(d.price_confidence==='confirmed'?'':'≈ ')+money(d.total):
  quoteRange(d)?'≈ '+money(quoteRange(d)[0])+' – '+money(quoteRange(d)[1]):d.costs?.known_minimum?'от ≈ '+money(d.costs.known_minimum):d.price?money(d.price,d.currency):'Цена по запросу'
const detailCost=d=>d.status==='archive'?'цена из публикации':d.total!=null||quoteRange(d)?'до Москвы':d.costs?.known_minimum?'ориентир до склада, без прочих расходов':d.reference_fx?'≈ '+money(d.reference_fx.amount)+' по ЦБ, без расходов':'без расчёта доставки'
function proof(text){
  const links=[]
  const plain=text.replace(/\[([^\]]+)\]\((https:\/\/[^\s)]+)\)/g,(_,title,url)=>{
    links.push('<a class="link" target="_blank" rel="noopener noreferrer" href="'+esc(url)+'">'+esc(title)+' ↗</a>')
    return title
  })
  return '<p class="sub">'+esc(plain)+'</p>'+links.join(' · ')
}
function showEdition(g,d=g.offers[0],selected='',variants=g.options||[g]){
  const optionPicker=variants.length>1?'<fieldset class="configuration"><legend>Комплектация</legend>'+variants.map((v,i)=>{
    const offer=v.offers[0]
    const label=[offer.variant,offer.scale,offer.height_cm?offer.height_cm+' см':''].filter(Boolean).join(' · ')||offer.name
    return '<label><input type="radio" name="configuration" value="'+i+'" '+(v.key===g.key?'checked':'')+'><span>'+esc(label)+'<small>'+esc(cost(offer))+' · '+esc(availability[availabilityKey(offer)])+'</small></span></label>'
  }).join('')+'</fieldset>':''
  const part=(label,value)=>'<div class="pair"><span>'+label+'</span><b>'+esc(value)+'</b></div>'
  const existing=state.library.find(v=>v.key===g.key)
  popup('<div class="details"><div class="photo-column"><div class="photo-stage">'+art(d,g)+'</div><div class="photo-info"><div class="photo-source"></div></div><div class="photo-extra"><p class="meta">'+esc(d.franchise)+'</p>'+
    (d.photo_scope==='shared'?'<p class="meta">Фото из общего объявления · принадлежность отдельной позиции не подтверждена. <a class="link" href="'+esc(d.url)+'" target="_blank" rel="noopener noreferrer">Исходный пост ↗</a></p>':'')+
    (existing?photoAssignment(d):'')+
    (existing?'<form id="notes"><label>Заметка<textarea class="text" maxlength="1200" rows="2">'+esc(existing.note)+'</textarea></label><button class="link">Сохранить заметку</button></form>':'')+
    '</div></div><section>'+badge(d)+'<h2 id="title">'+esc(d.name)+'</h2><div class="sub">'+esc(facts(d))+'</div>'+optionPicker+
    '<p class="meta">'+esc(d.availability?.reason)+'</p><p class="meta">'+esc([d.jan?'JAN '+d.jan:'',d.matched_by,conditions[d.condition],d.defects,d.days!=null?d.days+' дн. до Москвы':''].filter(Boolean).join(' · '))+'</p>'+
    (g.offers.length>1?'<h3>Предложения и источники · '+g.offers.length+'</h3>'+g.offers.map((v,i)=>'<button data-lot="'+i+'" class="seller pair '+(v===d?'active':'')+'"><span>'+esc(v.vendor||v.maker)+' · '+availability[availabilityKey(v)]+'</span><b>'+cost(v)+'</b></button>').join(''):'')+
    (d.price?'<div class="estimate"><strong>'+esc(d.vendor)+'</strong><p class="price">'+cost(d)+' <small>'+detailCost(d)+'</small></p>'+
    part('Цена товара',money(d.price,d.currency))+(d.currency!=='RUB'?part('Курс за единицу',money(d.rate)):'')+
    part('Комиссия',money(d.fee))+part('Доставка',money(d.shipping))+(d.deposit!=null?part('В том числе аванс',money(d.deposit)):'')+'</div>':'<h3>'+esc(d.vendor||'Справочная карточка')+'</h3>')+
    tariffBreakdown(d)+(existing?parcelEditor(d)+listingEditor(d,existing):'')+quoteInfo(d,existing)+proof(d.evidence)+'<p class="meta">'+(d.checked?'Проверка · '+stamp(d.checked):'Снимок поиска')+' · '+esc(productionLabels[d.production||'unknown'])+'</p>'+
    (!demo?'<a class="btn primary full" href="'+esc(d.url)+'" target="_blank" rel="noopener noreferrer">'+(d.status==='archive'?'Открыть источник':'Перейти к продавцу')+' ↗</a>':'')+
    (existing&&variants.length>1?button(existing.favorite?'Убрать выбранную комплектацию из избранного':'В избранное выбранную комплектацию','favoriteOption','btn full'):'')+
    coverageDetails(existing)+(page==='search'&&(!existing||existing.archived)?button('Добавить в библиотеку','save','btn full'):'')+'</section></div>',true)
  photoAlbum($('.photo-column'),d,g,'detail',selected)
  qa('[data-lot]',b=>b.onclick=()=>showEdition(g,g.offers[b.dataset.lot],'',variants))
  qa('input[name="configuration"]',input=>input.onchange=()=>{
    const index=Number(input.value),next=variants[index]
    showEdition(next,next.offers[0],'',variants)
    document.querySelector('input[name="configuration"][value="'+index+'"]').focus()
  })
  if($('#favoriteOption'))$('#favoriteOption').onclick=()=>action('edition',{key:g.key})
  if($('#assignPhotos'))$('#assignPhotos').onsubmit=e=>{
    e.preventDefault()
    const positions=[...e.currentTarget.querySelectorAll('input:checked')].map(input=>Number(input.value))
    action('listing/photos',{lot:d.lot,version:d.album_version,positions})
  }
  if($('#compare'))$('#compare').onclick=()=>action('compare',{key:g.key})
  if($('#verify'))$('#verify').onclick=()=>action('verify',{lot:d.lot,version:d.version,verified:d.price_confidence!=='confirmed'})
  if($('#save'))$('#save').onclick=()=>action('save',{id:search,key:g.key})
  if($('#moveListing'))$('#moveListing').onsubmit=e=>{
    e.preventDefault()
    const target=$('#moveTarget').value
    if(!confirm(target?'Перенести предложение в выбранную модель?':'Создать отдельную модель для этого предложения?'))return
    action('listing/move',{lot:d.lot,target})
  }
  if($('#notes'))$('#notes').onsubmit=e=>{e.preventDefault();action('edition',{key:g.key,note:$('#notes textarea').value})}
}
function photoAssignment(d){
  if(!d.album_version)return ''
  const all=d.shared_photos||d.photos||[]
  const confirmed=new Set(d.photo_scope==='assigned'?d.photos:[])
  return '<details class="listingDetails"><summary>Уточнить принадлежность фото · '+all.length+'</summary>'+
    '<form id="assignPhotos" class="stack"><p>Общий альбом источника. Выберите только снимки, которые относятся к выбранной позиции. Снимите все отметки, чтобы отменить привязку.</p>'+
    '<div class="photo-assignment">'+all.map((url,i)=>'<label><img loading="lazy" alt="" src="'+esc(url)+'"><span><input type="checkbox" value="'+(i+1)+'" '+(confirmed.has(url)?'checked':'')+'> Фото '+(i+1)+'</span></label>').join('')+'</div>'+
    '<button class="btn">Сохранить привязку</button></form></details>'
}
function listingEditor(d,g){
  const choices=state.library.filter(v=>v.key!==g.key&&v.matches.some(id=>g.matches.includes(id)))
  if(g.offers.length<2&&!choices.length)return ''
  return '<details class="listingDetails"><summary>Исправить связь издания</summary><form id="moveListing" class="stack">'+
    '<p>Переносится предложение '+esc(d.vendor)+'. Фото и история цены остаются с ним.</p>'+
    '<label>Модель<select id="moveTarget">'+(g.offers.length>1?'<option value="">Отделить в новую карточку</option>':'')+
    choices.map(v=>'<option value="'+esc(v.key)+'">'+esc([v.offers[0].name,v.offers[0].maker,v.offers[0].scale].filter(Boolean).join(' · '))+'</option>').join('')+
    '</select></label><button class="btn">Применить</button></form></details>'
}
function results(q){
  const rows=new Map()
  for(const d of q.results){
    if(!rows.has(d.key))rows.set(d.key,{key:d.key,offers:[],rank:0})
    const g=rows.get(d.key)
    g.offers.push(d)
    g.rank=Math.max(g.rank,d.rank)
  }
  return [...rows.values()]
}
function gallery(){
  const once=page==='search', library=page==='library'
  let q=once?(state.searches.find(q=>q.id===search)||state.searches[0]):state.interests.find(q=>q.id===interest)
  if(once)search=q?.id
  if(!order)order=q?.sort||'relevance'
  const pending=state.jobs.filter(j=>['В очереди','В работе'].includes(j.state))
  const title=page==='archive'?'Архив':pages[page]
  const actionBtn=once?button('+ Новый поиск','new','btn primary'):library?button('+ Добавить интерес','new','btn primary'):''
  const sources=once?q?results(q):[]:state.library.filter(g=>page==='archive'?g.archived:page==='favorites'?g.favorite:!g.archived && (!interest||g.matches.includes(interest)))
  const intro=once?'Поиск сохраняется в истории. Добавьте выбранные модели в библиотеку или создайте интерес.':
    page==='archive'?'Модели без активной привязки. Сердце вернёт издание в библиотеку.':
    library?'По вашим интересам и вручную. Цены с доставкой до Москвы отмечены знаком ≈.':'Ваши сохранённые модели.'
  const filters=library?'<select id="interest" aria-label="Интерес"><option value="0">Все интересы</option>'+interestOptions()+'</select>':''
  app.innerHTML='<div class="line"><h1>'+title+' <span class="number" id="count"></span></h1><div class="tools">'+(library?'<a href="#archive" class="btn">Архив · '+state.library.filter(g=>g.archived).length+'</a>':page==='archive'?'<a href="#library" class="btn">В библиотеку</a>':'')+actionBtn+'</div></div>'+
    '<div class="meta">'+intro+(pending.length?' <a href="#jobs" class="link">Заданий в работе · '+pending.length+'</a>':'')+'</div>'+
    (once&&q?'<div class="line section"><select class="history" id="history" aria-label="История поиска">'+pick(Object.fromEntries(state.searches.map(v=>[v.id,v.query+' · '+stamp(v.created)])),search)+'</select>'+button('Создать интерес','copy')+'</div>'+issues(q.gaps):'')+
    '<div class="toolbar"><label class="field">'+icon('search')+'<input id="phrase" type="search" aria-label="Фильтр по карточкам" placeholder="Название, серия, студия" value="'+esc(phrase)+'"></label>'+filters+
    '<select id="availability" aria-label="Доступность"><option value="">Все статусы</option>'+pick(availability,statusFilter)+'</select>'+
    '<select id="sort" aria-label="Сортировка">'+pick(sorts,order)+'</select></div>'+
    (q&&!demo?'<details id="manual"></details>':'')+'<div class="grid"></div><div id="end"></div>'
  manualLinks(q)
  if($('#new'))$('#new').onclick=()=>editor({},once)
  if($('#copy'))$('#copy').onclick=()=>editor(q,false,true)
  if($('#history'))$('#history').onchange=e=>{search=+e.target.value;reset();gallery()}
  if($('#interest'))$('#interest').onchange=e=>{interest=+e.target.value;reset();gallery()}
  $('#sort').onchange=e=>{order=e.target.value;fill()}
  $('#phrase').oninput=e=>{phrase=e.target.value;fill()}
  $('#availability').onchange=e=>{statusFilter=e.target.value;fill()}
  function fill(){
    observer?.disconnect()
    // Rank delivered totals separately from seller quotes. Never compare raw currencies.
    const priceTier=d=>d.total!=null||quoteRange(d)?0:d.costs?.known_minimum?1:d.price==null?4:d.currency==='RUB'?2:3
    const byPrice=(a,b)=>priceTier(a)-priceTier(b)||
      ((a.total??quoteRange(a)?.[1]??a.costs?.known_minimum??(a.currency==='RUB'?a.price:0)??0)-
       (b.total??quoteRange(b)?.[1]??b.costs?.known_minimum??(b.currency==='RUB'?b.price:0)??0))
    const stock=d=>Object.keys(availability).indexOf(availabilityKey(d))
    const compare=(a,b)=>(a.status==='archive')-(b.status==='archive')||byPrice(a,b)||stock(a)-stock(b)
    const score=g=>({stock:stock(g.offers[0]),relevance:-g.rank,days:g.offers[0].days??Infinity,height:g.offers[0].height_cm??Infinity})[order]
    const byOrder=(a,b)=>order==='price'?byPrice(a.offers[0],b.offers[0]):score(a)-score(b)
    const hasPhoto=g=>g.offers.some(d=>d.photo_scope!=='shared'&&(d.photos?.length||d.image||d.cover!=null||d.art!=null))
    const editions=sources.map(g=>({...g,photoOffers:g.offers,offers:g.offers.filter(d=>(!library||!interest||d.matches?.includes(interest))&&(!statusFilter||statusFilter===availabilityKey(d))&&
      [d.name,d.character,d.maker,d.franchise,d.vendor,d.jan,...d.tags].join(' ').toLowerCase().includes(phrase.trim().toLowerCase())).sort(compare)}))
      .filter(g=>g.offers.length).sort((a,b)=>(a.offers[0].status==='archive')-(b.offers[0].status==='archive')||byOrder(a,b)||hasPhoto(b)-hasPhoto(a)||compare(a.offers[0],b.offers[0]))
    const matches=modelOptions(editions).map(g=>{
      if(!g.options)return g
      const best=[...g.options].sort((a,b)=>compare(a.offers[0],b.offers[0]))[0]
      return {...best,options:g.options}
    }).sort((a,b)=>(a.offers[0].status==='archive')-(b.offers[0].status==='archive')||byOrder(a,b)||compare(a.offers[0],b.offers[0]))
    $('.grid').innerHTML=''
    $('#count').textContent=matches.length
    $('#end').innerHTML=matches.length?'':'<div class="inset">'+(phrase||statusFilter?button('Сбросить фильтры','reset','link'):once&&!q?'Запустите первый разовый поиск.':pending.length?'Идёт проверка источников…':library&&!interest?'Добавьте интерес или откройте <a class="link" href="#search">поиск</a>.':'Подходящих карточек пока нет.')+'</div>'
    if($('#reset'))$('#reset').onclick=()=>{reset();gallery()}
    let n=0
    function more(){
      const batch=matches.slice(n,n+20)
      for(const g of batch){
        const d=g.offers[0]
        const node=document.createElement('article')
        node.className='card'
        node.innerHTML='<button class="item">'+art(d,g)+badge(d)+'<span class="name">'+esc(d.name)+'</span><small>'+esc(facts(d))+'</small>'+
          (g.options?'<small class="configuration-count">Комплектаций · '+g.options.length+'</small>':'')+
          (d.status==='archive'&&!d.price?'':'<span class="price">'+cost(d)+'<small>'+detailCost(d)+'</small></span>')+
          '<small>'+esc([d.vendor,g.offers.length>1?'Источников · '+g.offers.length:'',d.condition==='used'?'Б/у':d.condition==='open'?'Распакована':'',d.defects?'См. состояние':''].filter(Boolean).join(' · '))+'</small></button>'+
          (once?'':'<button class="heart" aria-pressed="'+g.favorite+'" aria-label="Избранное · '+esc([d.name,d.maker,d.scale].filter(Boolean).join(' · '))+'">'+icon('heart')+'</button>')
        const current=photoAlbum(node,d,g)
        node.querySelector('.item').onclick=()=>showEdition(g,d,current?.())
        if(!once)node.querySelector('.heart').onclick=()=>action('edition',{key:g.key})
        $('.grid').append(node)
      }
      n+=batch.length
      if(n>=matches.length)observer.disconnect()
    }
    observer=new IntersectionObserver(entries=>{if(entries[0].isIntersecting)more()},{rootMargin:'500px'})
    observer.observe($('#end'))
    more()
  }
  fill()
}
function reset(){phrase='';statusFilter='';order=''}
function render(){
  journal.screen?.abort()
  observer?.disconnect()
  const raw=location.hash.slice(1)
  page=Object.hasOwn(pages,raw)||raw==='archive'?raw:'library'
  document.title='Figures Hub · '+(pages[page]||'Архив')
  $('nav').innerHTML=Object.entries(pages).map(([k,v])=>'<a href="#'+k+'" '+(page===k?'aria-current="page"':'')+'>'+v+'</a>').join('')
  $('.demo').textContent=demo?'Учебная база':state.config.codex?'Codex включён':'Локально'
  if(page==='shops')shopsPage()
  else if(page==='interests')interestsPage()
  else if(page==='jobs'){journal.screen=new AbortController();jobsPage()}
  else gallery()
}
async function reload(background=false){
  const ticket=++serial
  const data=await api('state')
  const same=JSON.stringify(data)
  if(ticket!==serial||background&&(snapshot===same||panel.open||document.activeElement.matches('input,textarea,select')))return
  snapshot=same
  state=data
  render()
}
window.onhashchange=()=>{
  if(panel.open)panel.close()
  reset()
  if(location.hash!=='#library')interest=0
  if(state)render()
  scrollTo(0,0)
}
reload().catch(()=>tell('Сервис недоступен'))
setInterval(()=>{if(!document.hidden&&!panel.open)reload(true).catch(()=>tell('Нет связи с сервисом'))},2500)
