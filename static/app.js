'use strict'
const demo = !window.figuresHub && new URLSearchParams(location.search).get('demo')==='1'
const pages={library:'Библиотека',interests:'Мои интересы',favorites:'Избранное',collection:'Моя коллекция',search:'Поиск',shops:'Магазины',jobs:'Журнал'}
const kinds=['Тема','Персонаж','Тайтл','Игра','Стиль','Категория','Производитель','NSFW']
const isNsfwInterest=q=>q?.kind==='NSFW'||q?.query?.trim().toLowerCase()==='nsfw'
const sorts={relevance:'По совпадению',price:'Сначала дешевле',stock:'Сначала в наличии',days:'Сначала быстрее',height:'По высоте'}
const availability={stock:'В наличии',preorder:'Предзаказ',order:'Под заказ',preview:'Анонс',ended:'Предзаказ завершён',sold:'Нет в наличии',check:'Требует проверки'}
const collectionStatuses={want:'К покупке',ordered:'Заказана',owned:'В коллекции'}
const collectionItem=g=>state.collection?.[g.family_id||g.key]
const conditions={new:'Новая',open:'Распакована',used:'Б/у',unknown:'Состояние не указано'}
const esc=x=>String(x??'').replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;').replaceAll('"','&quot;').replaceAll("'",'&#39;')
function offerSellerLabel(offer){
  const seller=offer.vendor||offer.maker||''
  let url
  try{url=new URL(offer.url)}catch{return seller}
  if(!['http:','https:'].includes(url.protocol)||!url.hostname)return seller
  const host=url.hostname.toLowerCase().replace(/\.$/,'')
  const belongs=domain=>host===domain||host.endsWith('.'+domain)
  const platform=['t.me','telegram.me'].some(belongs)?'Telegram':['vk.ru','vk.com'].some(belongs)?'VK':'сайт'
  return [seller.replace(/\s*·\s*(?:сайт|vk|вк|telegram|тг)\s*$/i,''),platform,offer.dispatch_label||dispatchLabel(offer),offer.shared_choice_label].filter(Boolean).join(' · ')
}
const options=(list,ch)=>list.map((v,i)=>'<option value="'+i+'" '+(i===ch?'selected':'')+'>'+esc(v)+'</option>').join('')
const pick=(map,key)=>Object.entries(map).map(([k,v])=>'<option value="'+esc(k)+'" '+(key==k?'selected':'')+'>'+esc(v)+'</option>').join('')
const money=(v,c='RUB')=>v==null?'Неизвестно':v.toLocaleString('ru-RU',{maximumFractionDigits:2})+' '+({RUB:'₽',USD:'$',EUR:'€',JPY:'JPY',CNY:'CNY'})[c]
const stamp=v=>v?new Date(v).toLocaleString('ru-RU',{day:'numeric',month:'short',year:'numeric',hour:'2-digit',minute:'2-digit',timeZone:'Europe/Moscow'}):'Пока не проверено'
const issues=v=>v?.length?'<details><summary>Что уточнить · '+v.length+'</summary><ul>'+v.map(x=>'<li>'+esc(x)+'</li>').join('')+'</ul></details>':''
const button=(label,id,css='btn')=>'<button class="'+css+'" id="'+id+'">'+esc(label)+'</button>'
const qa=(selector,fn)=>document.querySelectorAll(selector).forEach(fn)
let state, page, timer, observer, serial=0, loading=0, libraryToken, interest=0, search=0, order='', phrase='', statusFilter='',collectionFilter=''
function tell(message){
  clearTimeout(timer)
  const status=$('#status')
  if(window.figuresHub){
    const parent=panel.open?panel:panel.parentNode
    if(status.parentNode!==parent)parent.append(status)
  }
  status.textContent=message
  timer=setTimeout(()=>status.textContent='',3800)
}
function popup(html,big=false){
  panel.onkeydown=null
  panel.className=big?'':'small'
  if(window.figuresHub&&panel.contains($('#status')))panel.parentNode.append($('#status'))
  panel.innerHTML='<div class="panel"><button class="close" aria-label="Закрыть">'+icon('x')+'</button>'+html+'</div>'
  $('.close').onclick=()=>panel.close()
  if(!panel.open)panel.showModal()
  panel.scrollTop=0
}
panel.onclick=e=>{if(e.target===panel)panel.close()}
panel.addEventListener('close',()=>{
  if(window.figuresHub&&$('#status'))panel.parentNode.append($('#status'))
  if(location.hash.startsWith('#figure/'))history.replaceState(null,'','#library')
})
async function api(path,body,background=false){
  if(window.figuresHub)return window.figuresHub.api(path,background?{background:true}:body)
  const options=body?{method:'POST',headers:{'X-Tirazh':'1','Content-Type':'application/json'},body:JSON.stringify(body)}:{}
  if(path==='state'&&background&&state?.library&&libraryToken)options.headers={'X-Figures-Library':libraryToken}
  const res=await fetch('/api/'+path+(path.includes('?')?'&':'?')+'demo='+demo,options)
  const data=await res.json()
  if(!res.ok)throw Error(typeof data.detail==='string'?data.detail:'Проверьте поля и допустимые значения.')
  if(path==='state')data.libraryToken=res.headers.get('X-Figures-Library')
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
function changeCollection(select,key){
  const previous=state.collection[key]?.status
  select.disabled=true
  change('collection',{key,status:select.value}).catch(error=>{
    select.value=previous
    tell(error.message)
  }).finally(()=>{select.disabled=false})
}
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
    (demo?'Учебная база. Попробуйте «Каэдэ», «Соляная обсерватория» или NSFW.':state.config.collectionSources?'Новые предложения поступают из выбранных каналов Telegram и сообществ ВК.':state.config.codex?'Codex проверит написания и открытые площадки.':'Codex выключен. Сейчас поиск идёт только по сохранённым карточкам.')+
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
      aliases:list('#aliases'),height:val('#height'),budget:val('#budget'),minimum:val('#minimum'),scales:list('#scales'),...readPreferences(q),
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
async function showNsfwReviews(review){
  try{
    const data=review&&!window.figuresHub?await api('nsfw/reviews?review='+review):
      await api('nsfw/reviews',review?{review}:undefined)
    if(review&&data.items[0]?.id!==review){await reload();tell('Сверка уже завершена или недоступна');return}
    popup('<h2 id="title">Сверка NSFW · '+data.total+'</h2><p class="sub">Подтвердите категорию только для взрослых персонажей. Если возраст или стилизация неясны, оставьте позицию на проверке.</p>'+
      (data.items.length?data.items.map(v=>'<article class="row"><div class="grow">'+
        (v.priority===0?'<span class="badge s1">Из репоста</span>':v.priority===1?'<span class="badge s2">В избранном</span>':'')+
        '<h3>'+esc(v.name)+'</h3><p class="sub">'+esc([v.character,v.franchise,v.maker,v.variant].filter(Boolean).join(' · '))+'</p><small>'+esc(v.reason)+'</small><p><a class="link" href="'+esc(v.url)+'" target="_blank" rel="noopener noreferrer">Публикация ↗</a></p></div><div class="tools"><button class="btn" data-nsfw-id="'+v.id+'" data-nsfw-choice="adult">Взрослый · NSFW</button><button class="btn" data-nsfw-id="'+v.id+'" data-nsfw-choice="excluded">Исключить</button></div></article>').join(''):'<p>Ожидающих сверки нет.</p>'),true)
    qa('[data-nsfw-id]',b=>b.onclick=async()=>{
      b.disabled=true
      try{
        const id=Number(b.dataset.nsfwId)
        await api('nsfw/review',{id,decision:b.dataset.nsfwChoice,version:data.items.find(v=>v.id===id).version})
        await reload();await showNsfwReviews()
      }catch(e){tell(e.message);b.disabled=false}
    })
  }catch(e){tell(e.message)}
}
function interestsPage(){
  const awaiting=new Set((state.pendingFavorites||[]).filter(r=>r.interest?.status==='local').map(r=>r.interest.id))
  app.innerHTML='<section class="box"><div class="line"><h1>Мои интересы</h1>'+button('+ Добавить интерес','add','btn primary')+'</div>'+
    '<p class="sub">Выберите, что попадёт в библиотеку. Для каждой темы можно задать свою глубину поиска и уведомления.</p>'+
    (!demo&&!state.config.codex?'<p class="meta">Внешний сбор выключен. Пока доступны совпадения по сохранённым карточкам. <a class="link" href="#jobs">Журнал</a></p>':'')+
    (state.interests.length?'':'<p class="inset">Начните с персонажа, игры или категории. Для поиска без подписки откройте <a href="#search" class="link">разовый поиск</a>.</p>')+
    state.interests.map(q=>'<article class="row interest-row">'+interestArt(q)+'<div class="grow"><small>'+esc(q.kind)+' · '+(awaiting.has(q.id)?'Только в библиотеке':q.paused?'На паузе':q.months===null?'Вся история':q.months?q.months+' мес.':'Только новые')+(q.notify?' · Уведомления':'')+'</small>'+
    '<h3><button data-view="'+q.id+'">'+esc(q.query)+' →</button></h3><p class="sub">'+esc(q.franchise||q.aliases.join(' · '))+'</p>'+
    '<small>В библиотеке '+state.library.filter(g=>g.matches.includes(q.id)).length+' · '+stamp(q.checked)+'</small>'+
    (state.config.forum?.bindings?.[q.id]?'<p class="meta">Тема Telegram · '+(state.config.forum.bindings[q.id].url?'<a class="link" href="'+esc(state.config.forum.bindings[q.id].url)+'" target="_blank" rel="noopener noreferrer">'+esc(state.config.forum.bindings[q.id].title)+' ↗</a>':esc(state.config.forum.bindings[q.id].title))+'</p>':'')+issues(q.gaps)+'</div>'+
    '<div class="tools">'+(isNsfwInterest(q)&&!demo?'<button class="btn" data-act="nsfwReview">Сверка · '+(state.config.nsfwReviewCount||0)+'</button>':'')+(q.paused||(!demo&&!state.config.codex)?'':'<button class="btn" data-act="refresh">Обновить</button>'+
    (Object.keys(q.offsets||{}).length?'<button class="btn" data-act="more">Искать глубже</button>':''))+
    '<button class="btn" data-act="edit">Изменить</button>'+(awaiting.has(q.id)?'<a class="link" href="#favorites">К выбору версии</a>':'<button class="link" data-act="pause">'+(q.paused?'Продолжить':'Пауза')+'</button>')+
    '<button class="link red" data-act="remove">Удалить</button></div></article>').join('')+'</section>'
  $('#add').onclick=()=>editor()
  qa('article', (row,i)=>{
    const q=state.interests[i]
    row.querySelector('[data-view]').onclick=()=>{interest=q.id;location.hash='library'}
    row.querySelectorAll('[data-act]').forEach(b=>b.onclick=()=>{
      const op=b.dataset.act
      if(op==='edit')return editor(q)
      if(op==='refresh'||op==='more'){
        const blocked=state.jobs.find(j=>j.target===q.id&&j.initial_search?.manual_retry)
        if(blocked&&(!window.figuresHub||state.config.permissions.includes('jobs')))return offerInitialRetry(blocked)
      }
      if(op==='nsfwReview')return showNsfwReviews()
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
  quoteRange(d)?'≈ '+money(quoteRange(d)[0])+' – '+money(quoteRange(d)[1]):d.costs?.known_minimum?'от ≈ '+money(d.costs.known_minimum):
  d.price?money(d.price,d.currency):d.publication_price?'По тексту объявления · '+money(d.publication_price,d.currency):'Цена по запросу'
const detailCost=d=>d.status==='archive'?'цена из публикации':d.total!=null||quoteRange(d)?'до Москвы':d.costs?.known_minimum?'ориентир до склада, без прочих расходов':d.reference_fx?'≈ '+money(d.reference_fx.amount)+' по ЦБ, без расходов':'без расчёта доставки'
function proof(text){
  const links=[]
  const plain=text.replace(/\[([^\]]+)\]\((https:\/\/[^\s)]+)\)/g,(_,title,url)=>{
    links.push('<a class="link" target="_blank" rel="noopener noreferrer" href="'+esc(url)+'">'+esc(title)+' ↗</a>')
    return title
  })
  return '<p class="sub">'+esc(plain)+'</p>'+links.join(' · ')
}
function showEdition(g,d=g.offers[0],selected='',variants=g.options||[g],allPhotos=null){
  const family=g.family_id||d.family_id,variantKey=v=>v.variant_id||v.key
  const position=panel.open?panel.scrollTop:0
  const sharedAvailable=(g.photoOffers||g.offers).some(v=>v.photo_scope==='shared'||v.shared_photos?.length)
  if(allPhotos===null)allPhotos=!!d.publication_photos?.length||
    !albumFrames(d,g).length&&variants.some(v=>v!==g&&albumFrames(v.offers[0],v).length)
  const photoGroup=allPhotos?{...g,includeShared:true,familyPhotoOffers:variants.filter(v=>variantKey(v)!==variantKey(g)).flatMap(v=>v.photoOffers||v.offers)}:g
  const multipleCharacters=new Set(variants.map(v=>v.offers[0].character).filter(Boolean)).size>1
  const optionPicker=variants.length>1?'<fieldset class="configuration"><legend>Комплектация</legend>'+variants.map((v,i)=>{
    const offer=v.offers[0]
    const option=v.variant_label||offer.variant_label||offer.variant
    const subject=option||(multipleCharacters?offer.character||offer.name:'')
    const label=[subject,offer.scale,offer.height_cm?offer.height_cm+' см':''].filter(Boolean).join(' · ')||offer.name
    return '<label><input type="radio" name="configuration" value="'+i+'" '+(variantKey(v)===variantKey(g)?'checked':'')+'><span>'+esc(label)+'<small>'+esc(cost(offer))+' · '+esc(availability[availabilityKey(offer)])+'</small></span></label>'
  }).join('')+'</fieldset>':''
  const part=(label,value)=>'<div class="pair"><span>'+label+'</span><b>'+esc(value)+'</b></div>'
  const editionKey=d.shared_variant_ids&&d.variant_id!==g.variant_id?g.key:d.key||g.key
  const existing=state.library.find(v=>v.key===editionKey)||state.library.find(v=>v.key===g.key)
  const source=state.library.find(v=>v.key===d.key)||existing
  const category=g.family_nsfw_status||d.family_nsfw_status||'review'
  const categoryLabel='Категория NSFW · '+({adult:'Подтверждена',excluded:'Исключена'}[category]||'Нужна сверка')
  const categoryVersion=state.categoryVersions?.[d.lot]
  const categoryControl=existing&&!demo&&categoryVersion&&state.interests.some(isNsfwInterest)?
    '<details class="coverage"><summary>'+categoryLabel+'</summary><p class="meta">Решение относится ко всем комплектациям выпуска. Подтверждайте NSFW только для взрослых персонажей.</p>'+button('Взрослый · NSFW','markNsfw','btn')+' '+button('Исключить','excludeNsfw','btn')+'</details>':
    category!=='review'||variants.some(v=>v.offers.some(offer=>offer.family_nsfw_status||offer.nsfw_status))?
      '<p class="meta">'+categoryLabel+'</p>':''
  const personal=collectionItem(g)
  const familyFavorite=variants.some(v=>v.favorite)||g.favorite
  const collectionControls=existing?'<div class="collection-controls"><button id="detailFavorite" class="btn" aria-pressed="'+Boolean(familyFavorite)+'">'+(familyFavorite?'В избранном ✓':'В избранное')+'</button>'+
    (personal?'<label class="collection-label">Моя коллекция<select id="detailCollectionStatus">'+pick(collectionStatuses,personal.status)+'</select></label><button id="removeCollection" class="link red">Убрать из коллекции</button>'+(variants.length>1?button(g.members?.includes(personal.edition)||personal.edition===g.key?'Выбранная комплектация ✓':'Выбрать эту комплектацию','chooseCollectionEdition','btn'):''):button('К покупке','detailCollection','btn'))+'</div>':''
  popup('<div class="details"><div class="photo-column"><div class="photo-stage">'+art(d,photoGroup)+'</div><div class="photo-info"><div class="photo-source"></div></div><div class="photo-extra">'+(variants.length>1||sharedAvailable?'<fieldset class="photo-mode"><legend>Галерея</legend><label><input type="radio" name="photoMode" value="variant" '+(!allPhotos?'checked':'')+'>Эта комплектация</label><label><input type="radio" name="photoMode" value="family" '+(allPhotos?'checked':'')+'>Все фото модели</label></fieldset>':'')+'<p class="meta">'+esc(d.franchise)+'</p>'+
    (d.photo_scope==='shared'?'<p class="meta">Фото из общего объявления · принадлежность отдельной позиции не подтверждена. <a class="link" href="'+esc(d.url)+'" target="_blank" rel="noopener noreferrer">Исходный пост ↗</a></p>':'')+
    '<p><a class="link photo-source-link" hidden target="_blank" rel="noopener noreferrer">Источник фотографии ↗</a></p>'+
    (existing?photoAssignment(d):'')+
    (existing?'<form id="notes"><label>Заметка<textarea class="text" maxlength="1200" rows="2">'+esc(existing.note)+'</textarea></label><button class="link">Сохранить заметку</button></form>':'')+
    '</div></div><section>'+badge(d)+'<h2 id="title">'+esc(g.family_name||d.name)+'</h2><div class="sub">'+esc(facts(d))+'</div>'+optionPicker+
    (variants.length===1&&g.variant_label?part('Комплектация',g.variant_label):'')+
    '<p class="meta">'+esc(d.availability?.reason)+'</p><p class="meta">'+esc([d.jan?'JAN '+d.jan:'',d.matched_by,conditions[d.condition],d.defects,d.days!=null?d.days+' дн. до Москвы':''].filter(Boolean).join(' · '))+'</p>'+
    (g.offers.length>1?'<h3>Предложения и источники · '+g.offers.length+'</h3>'+g.offers.map((v,i)=>'<button data-lot="'+i+'" class="seller pair '+(v===d?'active':'')+'" aria-pressed="'+(v===d)+'"><span>'+esc(offerSellerLabel(v))+' · '+availability[availabilityKey(v)]+(v.preorder_bonus?'<small class="offer-bonus">Бонус за предзаказ — '+esc(v.preorder_bonus)+'</small>':'')+'</span><b>'+cost(v)+'</b></button>').join(''):'')+
    (d.price?'<div class="estimate"><strong>'+esc(offerSellerLabel(d))+'</strong><p class="price">'+cost(d)+' <small>'+detailCost(d)+'</small></p>'+
    part('Цена товара',money(d.price,d.currency))+(d.currency!=='RUB'?part('Курс за единицу',money(d.rate)):'')+
    part('Комиссия',money(d.fee))+part('Доставка',money(d.shipping))+(d.deposit!=null?part('В том числе аванс',money(d.deposit)):'')+'</div>':'<h3>'+esc(offerSellerLabel(d)||'Справочная карточка')+'</h3>')+
    (d.preorder_bonus?'<p class="offer-bonus">Бонус за предзаказ — '+esc(d.preorder_bonus)+'</p>':'')+tariffBreakdown(d)+(existing?parcelEditor(d)+listingEditor(d,source)+familyEditor(d,existing):'')+quoteInfo(d,existing)+proof(d.evidence)+'<p class="meta">'+(d.checked?'Проверка · '+stamp(d.checked):'Снимок поиска')+' · '+esc(productionLabels[d.production||'unknown'])+'</p>'+
    (!demo?'<a class="btn primary full" href="'+esc(d.url)+'" target="_blank" rel="noopener noreferrer">'+(d.status==='archive'?'Открыть источник':'Перейти к продавцу')+' ↗</a>':'')+
    (d.repeated_sources||[]).map(source=>'<details><summary>'+esc(source.url===d.url?source.name:offerSellerLabel(source))+'</summary>'+
      (source.url!==d.url&&!demo?'<a class="link" target="_blank" rel="noopener noreferrer" href="'+esc(source.url)+'">Открыть публикацию ↗</a>':'')+
      (existing&&g.photoOffers?.some(v=>v.lot===source.lot&&v.photo_scope==='assigned')?
        '<button class="link" data-assignment="'+esc(source.lot)+'">Открыть привязку фотографий</button>':'')+
      quoteInfo(source,false)+'</details>').join('')+
    collectionControls+categoryControl+(family&&existing?'<button id="copyFigureLink" class="btn full">Скопировать ссылку на карточку</button>':'')+
    (existing&&variants.length>1?button(existing.favorite?'Убрать выбранную комплектацию из избранного':'В избранное выбранную комплектацию','favoriteOption','btn full'):'')+
    coverageDetails(existing)+(page==='search'&&(!existing||existing.archived)?button('Добавить в библиотеку','save','btn full'):'')+'</section></div>',true)
  photoAlbum($('.photo-column'),d,photoGroup,'detail',selected)
  panel.scrollTop=position
  if($('#copyFigureLink'))$('#copyFigureLink').onclick=()=>navigator.clipboard.writeText(location.origin+location.pathname+(demo?'?demo=1':'')+'#figure/'+encodeURIComponent(family)+'?variant='+encodeURIComponent(variantKey(g))).then(()=>tell('Ссылка скопирована')).catch(()=>tell('Не удалось скопировать ссылку'))
  qa('input[name="photoMode"]',input=>input.onchange=()=>{showEdition(g,d,'',variants,input.value==='family');document.querySelector('input[name="photoMode"][value="'+input.value+'"]')?.focus({preventScroll:true})})
  qa('[data-lot]',b=>b.onclick=()=>{const index=b.dataset.lot;showEdition(g,g.offers[index],'',variants,allPhotos);document.querySelector('[data-lot="'+index+'"]')?.focus({preventScroll:true})})
  qa('[data-assignment]',b=>b.onclick=()=>{
    const original=g.photoOffers.find(v=>v.lot===b.dataset.assignment)
    if(original)showEdition(g,original,'',variants,allPhotos)
  })
  qa('input[name="configuration"]',input=>input.onchange=()=>{
    const index=Number(input.value),next=variants[index]
    showEdition(next,next.offers[0],'',variants)
    document.querySelector('input[name="configuration"][value="'+index+'"]').focus({preventScroll:true})
  })
  const decideCategory=decision=>action('nsfw/listing',{lot:d.lot,scope:'family',decision,version:categoryVersion})
  if($('#markNsfw'))$('#markNsfw').onclick=()=>decideCategory('adult')
  if($('#excludeNsfw'))$('#excludeNsfw').onclick=()=>decideCategory('excluded')
  if($('#favoriteOption'))$('#favoriteOption').onclick=()=>action('edition',{key:editionKey})
  if($('#detailFavorite'))$('#detailFavorite').onclick=()=>action(family?'family/favorite':'edition',{key:editionKey})
  if($('#detailCollection'))$('#detailCollection').onclick=()=>action('collection',{key:family||g.key,status:'add'})
  if($('#detailCollectionStatus'))$('#detailCollectionStatus').onchange=e=>changeCollection(e.target,family||g.key)
  if($('#chooseCollectionEdition'))$('#chooseCollectionEdition').onclick=()=>action('collection',{key:family||g.key,status:personal.status,edition:editionKey})
  if($('#removeCollection'))$('#removeCollection').onclick=()=>action('collection',{key:family||g.key,status:'remove'})
  if($('#assignPhotos'))$('#assignPhotos').onsubmit=e=>{
    e.preventDefault()
    const positions=[...e.currentTarget.querySelectorAll('input:checked')].map(input=>Number(input.value))
    action('listing/photos',{lot:d.lot,version:d.album_version,positions})
  }
  if($('#compare'))$('#compare').onclick=()=>action('compare',{key:editionKey})
  if($('#verify'))$('#verify').onclick=()=>action('verify',{lot:d.lot,version:d.version,verified:d.price_confidence!=='confirmed'})
  if($('#save'))$('#save').onclick=()=>action('save',{id:search,key:editionKey})
  if($('#moveListing'))$('#moveListing').onsubmit=e=>{
    e.preventDefault()
    const target=$('#moveTarget').value
    if(!confirm(target?'Перенести предложение в выбранную модель?':'Создать отдельную модель для этого предложения?'))return
    action('listing/move',{lot:d.lot,target})
  }
  if($('#notes'))$('#notes').onsubmit=e=>{e.preventDefault();action('edition',{key:editionKey,note:$('#notes textarea').value})}
  if($('#familyMove'))$('#familyMove').onsubmit=e=>{e.preventDefault();const selection=$('#familyTarget').value,single=selection==='__edition__',target=single?'':selection;if(!confirm(target?'Объединить семейства с сохранением предложений и вариантов?':'Отделить выбранную запись от семейства?'))return;action('family/move',{edition:editionKey,target,whole_family:Boolean(target),single_edition:single})}
}
function photoAssignment(d){
  if(!d.album_version)return ''
  const all=d.shared_photos||(d.photos?.length?d.photos:d.gallery_urls?.length?d.gallery_urls:d.image?[d.image]:[])
  const confirmed=new Set(d.photo_scope==='assigned'?d.photos:[])
  return '<details class="listingDetails"><summary>Уточнить принадлежность фото · '+all.length+'</summary>'+
    '<form id="assignPhotos" class="stack"><p>Общий альбом источника. Выберите только снимки, которые относятся к выбранной позиции. Снимите все отметки, чтобы отменить привязку.</p>'+
    '<div class="photo-assignment">'+all.map((url,i)=>'<label><img loading="lazy" alt="" '+photoAttribute(url)+'><span><input type="checkbox" value="'+(i+1)+'" '+(confirmed.has(url)?'checked':'')+'> Фото '+(i+1)+'</span></label>').join('')+'</div>'+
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
function familyEditor(d,g){
  if(!g.family_id)return ''
  const choices=new Map()
  for(const v of state.library)if(v.family_id&&v.family_id!==g.family_id&&v.matches.some(id=>g.matches.includes(id)))choices.set(v.family_id,v.family_name||v.offers[0].name)
  const variants=new Set(state.library.filter(v=>v.family_id===g.family_id).map(v=>v.variant_id))
  const sameVariant=state.library.filter(v=>v.family_id===g.family_id&&v.variant_id===g.variant_id).length>1
  if(variants.size<2&&!choices.size&&!sameVariant)return ''
  return '<details class="listingDetails"><summary>Исправить семейство</summary><form id="familyMove" class="stack"><p>Комплектации, предложения, избранное, фото и история цены сохраняются.</p><label>Действие<select id="familyTarget">'+(variants.size>1?'<option value="">Отделить эту комплектацию</option>':'')+(sameVariant?'<option value="__edition__">Отделить запись этого продавца</option>':'')+
    [...choices].map(([key,name])=>'<option value="'+esc(key)+'">Объединить с '+esc(name)+'</option>').join('')+'</select></label><button class="btn">Применить</button></form></details>'
}
function results(q){
  const rows=new Map()
  for(const d of q.results){
    if(!rows.has(d.key))rows.set(d.key,{key:d.key,offers:[],rank:0,family_id:d.family_id,variant_id:d.variant_id,family_name:d.family_name,family_cover:d.family_cover,family_cover_kind:d.family_cover_kind,variant_label:d.variant_label})
    const g=rows.get(d.key)
    g.offers.push(d)
    g.rank=Math.max(g.rank,d.rank)
  }
  return [...rows.values()]
}
function repostCard(row){
  const node=document.createElement('article')
  node.className='card repost'
  const review=row.state==='Нужна проверка'
  const composition=row.composition||{}
  const status=({choice:'Выбор версии',recovering:'Проверяем состав',incomplete:'Неполный состав',
    category:'Сверка категории',unavailable:'Нужны данные'})[composition.status]||(review?'Нужна сверка':'На обработке')
  const choices=review&&(!composition.status||composition.status==='choice')?row.choices||[]:[]
  const reason=composition.reason||(review?row.error||'Проверьте исходную публикацию.':'Репост сохранён. Уточняем данные фигурки.')
  const blocks=(composition.blocks||[]).filter(b=>b.status!=='ignored')
  const interestStatus=({local:'Пока ищем только в библиотеке. После выбора включим поиск и уведомления.',
    active:'Интерес уже активен.',removed:'Интерес удалён.',paused:'Интерес остаётся на паузе.',
    changed:'Сохранены ваши настройки интереса.'})[row.interest?.status]
  const details=blocks.map(block=>{
    const label=[block.title||'Вариант',block.price!=null?money(block.price,block.currency):'Цена уточняется',
      block.deposit!=null?'депозит '+money(block.deposit,block.currency):''].filter(Boolean).join(' · ')
    return '<small>'+esc(label)+'</small>'
  }).join('')
  const link=/^https:\/\/t\.me\/(?:[a-z0-9_]+|c\/\d+)\/\d+$/i.test(row.url)?row.url:''
  const label=link&&!link.includes('/c/')?'@'+link.split('/')[3]+' · № '+link.split('/').pop():'Репост № '+row.id
  const can=permission=>!window.figuresHub||state.config.permissions.includes(permission)
  const photos=row.photos||[]
  const image=photos.length?'<img alt="" loading="lazy" '+photoAttribute(photos[0])+'>':'<span class="imprint">Telegram</span>'
  node.innerHTML='<span class="art">'+image+'</span><span class="badge '+(review?'s1':'s2')+'">'+status+'</span>'+
    '<span class="name">'+esc(label)+'</span>'+
    '<small>'+esc(reason)+'</small>'+details+
    (interestStatus?'<small>'+esc(row.interest.query)+' · '+interestStatus+'</small>':'')+
    (link?'<a class="link" href="'+esc(link)+'" target="_blank" rel="noopener noreferrer">Открыть пост ↗</a>':'')+
    (can('write')?'<button class="heart" aria-pressed="true" aria-label="Избранное · '+esc(label)+'">'+icon('heart')+'</button>':'')+
    (choices.length&&can('jobs')?'<button class="btn full choose-repost">Выбрать версию</button>':'')+
    (row.categoryReview&&can('write')?'<button class="btn full review-repost">Сверить категорию</button>':'')
  const category=node.querySelector('.review-repost')
  if(category)category.onclick=()=>showNsfwReviews(row.categoryReview)
  const heart=node.querySelector('.heart')
  if(heart)heart.onclick=()=>action('repost/dismiss',{id:row.id})
  const choose=node.querySelector('.choose-repost')
  if(choose)choose.onclick=()=>{
    popup('<h2 id="title">Какую версию сохранить?</h2><p class="sub">Выбранная версия попадёт в избранное. '+(interestStatus||'')+'</p>'+
      '<div class="stack">'+choices.map((v,i)=>'<button class="btn" data-choice="'+i+'">'+esc(v.label)+'</button>').join('')+
      '<button class="btn" id="laterRepost">Решу позже</button></div>')
    $('#laterRepost').onclick=()=>panel.close()
    qa('[data-choice]',b=>b.onclick=async()=>{
      qa('[data-choice]',button=>button.disabled=true)
      try{
        await change('repost/choose',{id:row.id,key:choices[+b.dataset.choice].key})
      }catch(error){
        if(panel.contains(b))panel.close()
        try{await reload()}catch{tell('Не удалось обновить избранное. Проверьте соединение.');return}
        tell(error.message)
      }
    })
  }
  return node
}
// Complete variants are needed only for cards that reach the grid. Keep the
// index for the lifetime of the source snapshot, including across navigation.
let familyIndexes=new WeakMap(), searchTerms=new WeakMap(), photoRanks=new WeakMap()
const cardData=new WeakMap()
function familyIndex(source,compare){
  if(!familyIndexes.has(source)){
    const groups=new Map(), complete=new Map()
    for(const g of source){
      if(!g.family_id)continue
      if(!groups.has(g.family_id))groups.set(g.family_id,[])
      groups.get(g.family_id).push(g)
    }
    familyIndexes.set(source,id=>{
      if(!groups.has(id))return
      if(!complete.has(id)){
        const rows=groups.get(id).map(g=>({...g,offers:[...g.offers].sort(compare)}))
        complete.set(id,modelOptions(rows)[0])
      }
      return complete.get(id)
    })
  }
  return familyIndexes.get(source)
}
function matchesPhrase(d,query){
  if(!query)return true
  if(!searchTerms.has(d))searchTerms.set(d,[d.name,d.character,d.maker,d.franchise,d.vendor,d.jan,...d.tags].join(' ').toLowerCase())
  return searchTerms.get(d).includes(query)
}
const pendingCount=data=>data.jobs.filter(job=>['В очереди','В работе'].includes(job.state)).length
function updatePending(){
  const count=pendingCount(state)
  $('#pendingJobs').innerHTML=count?' <a href="#jobs" class="link">Заданий в работе · '+count+'</a>':''
}
function gallery(background=false,mediaChanged=false){
  const once=page==='search', library=page==='library'
  let q=once?(state.searches.find(q=>q.id===search)||state.searches[0]):state.interests.find(q=>q.id===interest)
  if(once)search=q?.id
  if(!order)order=q?.sort||'relevance'
  const title=page==='archive'?'Архив':pages[page]
  const actionBtn=once?button('+ Новый поиск','new','btn primary'):library?button('+ Добавить интерес','new','btn primary'):''
  let sources=once?q?results(q):[]:state.library.filter(g=>page==='collection'?Boolean(collectionItem(g)):page==='archive'?g.archived:page==='favorites'?g.favorite:!g.archived && (!interest||g.matches.includes(interest)))
  const categoryInterest=library&&interest&&(q?.sfw_only||isNsfwInterest(q))
  if(categoryInterest){
    const category=q.sfw_only?'excluded':'adult'
    sources=sources.map(g=>({...g,offers:g.offers.filter(d=>d.matches?.includes(interest)&&d.family_nsfw_status===category)}))
      .filter(g=>g.offers.length)
    if(q.sfw_only)sources=ordinaryGallery(sources,state.sfwMedia)
  }
  const previous=new Map()
  if(background)for(const node of app.querySelectorAll('.grid .card')){
    const info=cardData.get(node)
    if(info)previous.set(info.key,{node,...info})
  }
  const intro=once?'Поиск сохраняется в истории. Добавьте выбранные модели в библиотеку или создайте интерес.':
    page==='collection'?'Фигурки к покупке, заказанные и уже в коллекции. Статус относится к выбранной вами модели.':page==='archive'?'Модели без активной привязки. Сердце вернёт издание в библиотеку.':
    library?'По вашим интересам и вручную. Цены с доставкой до Москвы отмечены знаком ≈.':'Ваши сохранённые модели.'
  const filters=library?'<select id="interest" aria-label="Интерес"><option value="0">Все интересы</option>'+interestOptions()+'</select>':''
  app.innerHTML='<div class="line"><h1>'+title+' <span class="number" id="count"></span></h1><div class="tools">'+(library?'<a href="#archive" class="btn">Архив · '+state.library.filter(g=>g.archived).length+'</a>':page==='archive'?'<a href="#library" class="btn">В библиотеку</a>':'')+actionBtn+'</div></div>'+
    '<div class="meta">'+intro+'<span id="pendingJobs"></span></div>'+
    (once&&q?'<div class="line section"><select class="history" id="history" aria-label="История поиска">'+pick(Object.fromEntries(state.searches.map(v=>[v.id,v.query+' · '+stamp(v.created)])),search)+'</select>'+button('Создать интерес','copy')+'</div>'+issues(q.gaps):'')+
    '<div class="toolbar"><label class="field">'+icon('search')+'<input id="phrase" type="search" aria-label="Фильтр по карточкам" placeholder="Название, серия, студия" value="'+esc(phrase)+'"></label>'+filters+
    (page==='collection'?'<select id="collectionFilter" aria-label="Статус коллекции"><option value="">Все статусы коллекции</option>'+pick(collectionStatuses,collectionFilter)+'</select>':'<select id="availability" aria-label="Доступность"><option value="">Все статусы</option>'+pick(availability,statusFilter)+'</select>')+
    '<select id="sort" aria-label="Сортировка">'+pick(sorts,order)+'</select></div>'+
    (q&&!demo?'<details id="manual"></details>':'')+'<div class="grid"></div><div id="end"></div>'
  updatePending()
  manualLinks(q)
  if($('#new'))$('#new').onclick=()=>editor({},once)
  if($('#copy'))$('#copy').onclick=()=>editor(q,false,true)
  if($('#history'))$('#history').onchange=e=>{search=+e.target.value;reset();gallery()}
  if($('#interest'))$('#interest').onchange=e=>{interest=+e.target.value;reset();gallery()}
  $('#sort').onchange=e=>{order=e.target.value;fill()}
  $('#phrase').oninput=e=>{phrase=e.target.value;fill()}
  if($('#availability'))$('#availability').onchange=e=>{statusFilter=e.target.value;fill()}
  if($('#collectionFilter'))$('#collectionFilter').onchange=e=>{collectionFilter=e.target.value;fill()}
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
    // The same edition can be compared many times during a sort.
    function hasPhoto(g){
      const offer=g.offers[0]
      if(!photoRanks.has(offer))photoRanks.set(offer,Boolean(albumFrames(offer,g).length))
      return photoRanks.get(offer)
    }
    const query=phrase.trim().toLowerCase()
    const editions=sources.filter(g=>page!=='collection'||!collectionFilter||collectionItem(g)?.status===collectionFilter).map(g=>({...g,photoOffers:g.offers,offers:g.offers.filter(d=>(!library||!interest||d.matches?.includes(interest))&&(!statusFilter||statusFilter===availabilityKey(d))&&
      matchesPhrase(d,query)).sort(compare)}))
      .filter(g=>g.offers.length).sort((a,b)=>(a.offers[0].status==='archive')-(b.offers[0].status==='archive')||byOrder(a,b)||hasPhoto(b)-hasPhoto(a)||compare(a.offers[0],b.offers[0]))
    const fullFamily=familyIndex(once||categoryInterest?sources:state.library,compare)
    const matches=modelOptions(editions).map(g=>{
      const choices=g.options||[g]
      const selectedEdition=page==='collection'?collectionItem(g)?.edition:null
      const best=choices.find(v=>selectedEdition&&(v.key===selectedEdition||v.members?.includes(selectedEdition)||v.offers.some(d=>d.key===selectedEdition)))||[...choices].sort((a,b)=>compare(a.offers[0],b.offers[0]))[0]
      return {...best,favorite:g.favorite,options:g.options}
    }).sort((a,b)=>(a.offers[0].status==='archive')-(b.offers[0].status==='archive')||byOrder(a,b)||compare(a.offers[0],b.offers[0]))
    $('.grid').innerHTML=''
    const reposts=page==='favorites'&&!statusFilter?(state.pendingFavorites||[]).filter(r=>
      [r.url,r.state,r.id,'Telegram',...r.choices.map(v=>v.label)].join(' ').toLowerCase().includes(query)):[]
    for(const r of reposts)$('.grid').append(repostCard(r))
    const count=matches.length+reposts.length
    $('#count').textContent=count
    $('#end').innerHTML=count?'':'<div class="inset">'+(phrase||statusFilter?button('Сбросить фильтры','reset','link'):once&&!q?'Запустите первый разовый поиск.':pendingCount(state)?'Идёт проверка источников…':library&&!interest?'Добавьте интерес или откройте <a class="link" href="#search">поиск</a>.':'Подходящих карточек пока нет.')+'</div>'
    if($('#reset'))$('#reset').onclick=()=>{reset();gallery()}
    let n=0
    function more(size=20){
      const batch=matches.slice(n,n+size)
      for(const best of batch){
        const full=fullFamily(best.family_id)
        const variants=full?.options||(full?[full]:best.options)
        const selected=variants?.find(v=>(v.variant_id||v.key)===(best.variant_id||best.key))
        const g={...best,family_nsfw_status:full?.family_nsfw_status??best.family_nsfw_status,
          favorite:full?.favorite??best.favorite,detailGroup:selected||best,options:variants?.length>1?variants:undefined}
        const key=g.family_id||g.key, old=previous.get(key)
        const signature=JSON.stringify([g,collectionItem(g)])
        if(old&&!mediaChanged&&old.signature===signature){
          $('.grid').append(old.node)
          continue
        }
        const d=g.offers[0]
        const node=document.createElement('article')
        node.className='card'+(!once?' has-collection-action':'')
        const gridPhotos={...g,includeShared:true,includeFamilyCover:true,familyPhotoOffers:(g.options||[]).filter(v=>(v.variant_id||v.key)!==(g.variant_id||g.key)).flatMap(v=>v.photoOffers||v.offers)}
        node.innerHTML='<button class="item">'+art(d,gridPhotos)+badge(d)+'<span class="name">'+esc(g.family_name||d.name)+'</span><small>'+esc(facts(d))+'</small>'+
          (g.family_nsfw_status==='adult'?'<small>NSFW</small>':'')+
          (g.options?'<small class="configuration-count">Комплектаций · '+g.options.length+'</small>':'')+
          (d.status==='archive'&&!d.price?'':'<span class="price">'+cost(d)+'<small>'+detailCost(d)+'</small></span>')+
          '<small>'+esc([d.vendor?offerSellerLabel(d):'',g.offers.length>1?'Источников · '+g.offers.length:'',d.condition==='used'?'Б/у':d.condition==='open'?'Распакована':'',d.defects?'См. состояние':''].filter(Boolean).join(' · '))+'</small></button>'+
          (once?'':'<button class="heart" aria-pressed="'+g.favorite+'" aria-label="Избранное · '+esc([d.name,d.maker,d.scale].filter(Boolean).join(' · '))+'">'+icon('heart')+'</button>'+
           '<div class="card-collection">'+(page==='collection'?'<select aria-label="Статус в коллекции · '+esc(d.name)+'" class="collection-card-status">'+pick(collectionStatuses,collectionItem(g)?.status)+'</select>':
           '<button class="btn card-buy" '+(collectionItem(g)?'disabled':'')+'>'+esc(collectionItem(g)?collectionStatuses[collectionItem(g).status]+' ✓':'К покупке')+'</button>')+'</div>')
        const current=photoAlbum(node,d,gridPhotos,'grid',old?.current?.())
        cardData.set(node,{key,signature,current})
        node.querySelector('.item').onclick=()=>showEdition(g.detailGroup||g,d,current?.(),g.options||[g.detailGroup||g])
        if(!once)node.querySelector('.heart').onclick=()=>action(g.family_id?'family/favorite':'edition',{key:d.key||g.key})
        if(node.querySelector('.card-buy'))node.querySelector('.card-buy').onclick=()=>action('collection',{key:g.family_id||g.key,status:'add'})
        if(node.querySelector('.collection-card-status'))node.querySelector('.collection-card-status').onchange=e=>changeCollection(e.target,g.family_id||g.key)
        $('.grid').append(node)
      }
      n+=batch.length
      if(n>=matches.length)observer.disconnect()
    }
    const pagination=new IntersectionObserver(entries=>{if(observer===pagination&&entries[0].isIntersecting)more()},{rootMargin:'500px'})
    observer=pagination
    observer.observe($('#end'))
    more(Math.max(20,previous.size))
    previous.clear()
  }
  fill()
}
function reset(){phrase='';statusFilter='';collectionFilter='';order=''}
function render(background=false,mediaChanged=false){
  journal.screen?.abort()
  observer?.disconnect()
  const raw=location.hash.slice(1)
  const deep=raw.startsWith('figure/')?raw.slice(7):null
  page=Object.hasOwn(pages,raw)||raw==='archive'?raw:'library'
  document.title='Figures Hub · '+(pages[page]||'Архив')
  $('nav').innerHTML=Object.entries(pages).map(([k,v])=>'<a href="#'+k+'" '+(page===k?'aria-current="page"':'')+'>'+v+'</a>').join('')
  $('.demo').textContent=demo?'Учебная база':state.config.codex?'Codex включён':'Локально'
  if(page==='shops')shopsPage()
  else if(page==='interests')interestsPage()
  else if(page==='jobs'){journal.screen=new AbortController();jobsPage()}
  else gallery(background,mediaChanged)
  if(deep!=null){
    const [id,query='']=deep.split('?');const target=state.familyRedirects?.[id]||id
    const group=modelOptions(state.library).find(g=>g.family_id===target||g.key===target)
    if(group){const variants=group.options||[group],requested=new URLSearchParams(query).get('variant');const v=variants.find(v=>v.variant_id===requested||v.key===requested||v.members?.includes(requested))||variants[0];showEdition(v,v.offers[0],'',variants)}
    else popup('<h2 id="title">Карточка не найдена</h2><p>Ссылка устарела или фигурка ещё не добавлена.</p><a href="#library" class="btn primary">Открыть библиотеку</a>')
  }
}
function screenChanged(next){
  const changed=(...keys)=>keys.some(key=>state[key]!==next[key]&&JSON.stringify(state[key])!==JSON.stringify(next[key]))
  const config=(...keys)=>keys.some(key=>JSON.stringify(state.config[key])!==JSON.stringify(next.config[key]))
  if(page==='jobs')return changed('jobs','jobCounts','notices','watchpilot','config','library','interests')
  if(page==='shops')return changed('shops','reports')||config('telegram','codex','collectionSources','qr','bot','botTest','alerts','vk','vkBrowserMonitor','vkBrowser','vkHistory','vkHistoryPlan','vkVerifiedPending','vkHistoryPaused','vkHistoryReady')
  if(page==='interests')return changed('interests','library')||config('codex','forum','nsfwReviewCount')
  if(config('codex','permissions')||!Number($('#count')?.textContent)&&pendingCount(state)!==pendingCount(next))return true
  if(page==='search')return changed('searches')
  return changed('library','collection','categoryVersions','sfwMedia')||page==='favorites'&&changed('pendingFavorites')||page==='library'&&changed('interests')
}
async function reload(background=false){
  // Slow state responses must not be superseded by the polling timer.
  if(background&&loading)return
  const ticket=++serial
  loading++
  try{
    let data=await api('state',undefined,background)
    if(!data||ticket!==serial)return
    if(data.reuseLibrary===true){
      if(state?.library){
        data.library=state.library
        delete data.reuseLibrary
      }else{
        data=await api('state')
        if(!data||ticket!==serial)return
      }
    }
    if(background&&(panel.open||document.activeElement.matches('input,textarea,select')))return
    let mediaChanged=false
    if(window.figuresHub){
      if(!background)$('#status').textContent=''
      mediaChanged=window.figuresHub.acceptState(data)
      if(mediaChanged)photoRanks=new WeakMap()
    }else{
      libraryToken=data.libraryToken
      delete data.libraryToken
    }
    const redraw=!background||!state||mediaChanged||screenChanged(data)
    const updateJobs=!redraw&&$('#pendingJobs')&&pendingCount(state)!==pendingCount(data)
    state=data
    if(redraw){
      const position=scrollY
      render(background,mediaChanged)
      if(background&&$('.grid'))scrollTo(0,position)
    }else if(updateJobs)updatePending()
  }catch(error){
    if(ticket===serial)throw error
  }finally{loading--}
}
window.onhashchange=()=>{
  if(panel.open)panel.close()
  reset()
  if(location.hash!=='#library')interest=0
  if(state)render()
  scrollTo(0,0)
}
if(window.figuresHub){
  window.figuresHub.ready=()=>Boolean(state)
  window.figuresHub.dispose=()=>{
    serial++
    state=undefined
    libraryToken=undefined
    familyIndexes=new WeakMap()
    searchTerms=new WeakMap()
    photoRanks=new WeakMap()
    reset()
    journal.query=''
    observer?.disconnect()
    observer=undefined
    journal.screen?.abort()
    panel.onkeydown=null
    panel.replaceChildren()
    app.replaceChildren()
    clearTimeout(timer)
    clearInterval(poll)
    window.onhashchange=null
  }
  window.figuresHub.reload=()=>reload().catch(()=>{
    if(!window.figuresHub)return
    if(state)return tell('Сервис недоступен')
    const retry=document.createElement('button')
    retry.className='btn'
    retry.textContent='Повторить загрузку'
    retry.onclick=window.figuresHub.reload
    app.replaceChildren(retry)
  })
}
if(window.figuresHub)window.figuresHub.reload()
else reload().catch(()=>tell('Сервис недоступен'))
const poll=setInterval(()=>{
  if(!document.hidden&&!panel.open&&(!window.figuresHub||window.figuresHub.active()&&!document.activeElement.matches('input,textarea,select')))
    reload(true).catch(()=>{if($('#status')&&(!window.figuresHub||window.figuresHub.active()))tell('Нет связи с сервисом')})
},2500)
