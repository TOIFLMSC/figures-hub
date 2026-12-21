'use strict'
const productionLabels={official:'Официальная',studio:'Студийная',replica:'Реплика',unknown:'Тип не указан'}
const alertLabels={new:'Новое предложение',price:'Любая смена цены',drop:'Снижение итога',stock:'Появление в наличии',preorder:'Открытие предзаказа',change:'Любое изменение'}
const tokens=n=>n==null?'—':n.toLocaleString('ru-RU')
function usagePanel(stats){
  if(!stats?.count)return ''
  const u=stats.usage
  return '<section class="stats"><h3>Использование Codex</h3><div class="measures">'+
    [['Запуски',stats.count+' / '+stats.cap],['Вход',u.input_tokens],['Из них из кеша',u.cached_input_tokens],['Ответ',u.output_tokens]]
      .map(([label,n])=>'<div><small>'+label+'</small><strong>'+tokens(n)+'</strong></div>').join('')+'</div>'+
    '<details id="jrUsage" open><summary>Задачи и расход токенов</summary><p class="sub">Кеш входит во входные токены. Статистика недоступна для '+stats.withoutUsage+' запусков, включая незавершённые.</p>'+
    stats.calls.map(v=>'<div class="row"><div class="grow"><strong>'+esc(v.label)+'</strong> · '+esc(({shop:'Магазин',shop_local:'Условия Telegram',extract:'Посты',expand:'Синонимы',discover:'Веб-поиск'})[v.kind])+
    '<br><small>'+stamp(v.created)+' · '+esc(v.model)+' · '+esc(v.state)+(v.seconds!=null?' · '+v.seconds+' с':'')+'</small></div>'+
    '<div><small>Вход '+tokens(v.usage?.input_tokens)+' · кеш '+tokens(v.usage?.cached_input_tokens)+' · ответ '+tokens(v.usage?.output_tokens)+'</small></div></div>').join('')+'</details></section>'
}
function checks(key,legend,values,selected=[]){
  if(!Object.keys(values).length)return ''
  return '<fieldset class="choices"><legend>'+esc(legend)+'</legend>'+Object.entries(values).map(([v,label])=>
    '<label class="choice"><input type="checkbox" name="'+key+'" value="'+esc(v)+'" '+(selected.map(String).includes(v)?'checked':'')+'>'+esc(label)+'</label>').join('')+'</fieldset>'
}
function preferences(q,once){
  return '<details><summary>Состояние и происхождение</summary>'+checks('conditions','Состояние',conditions,q.conditions)+
    checks('types','Тип производства',productionLabels,q.types)+'</details>'+
    '<details><summary>Где искать</summary><small>Без отметок доступны все источники. Если выбраны конкретные магазины, в результатах останутся только их подтверждённые адреса.</small>'+
    checks('shop_ids','Мои магазины',Object.fromEntries(state.shops.map(s=>[s.id,s.name])),q.shop_ids)+
    '<label class="choice"><input type="checkbox" id="web" '+(q.web===false?'':'checked')+'>Включать веб-поиск</label>'+
    [...new Set((state.config.markets||[]).map(m=>m.group))].map(group=>checks('markets',group,Object.fromEntries(state.config.markets.filter(m=>m.group===group).map(m=>[m.id,m.label])),q.markets)).join('')+'</details>'+
    (once?'':'<details><summary>События для уведомлений</summary><small>Если ничего не выбрать, сообщим обо всех изменениях и новых предложениях.</small>'+checks('alerts','Сообщать о событиях',alertLabels,q.alerts)+'</details>')
}
function readPreferences(){
  const values=n=>[...panel.querySelectorAll('input[name="'+n+'"]:checked')].map(el=>el.value)
  return {shop_ids:values('shop_ids').map(Number),conditions:values('conditions'),types:values('types'),alerts:values('alerts'),markets:values('markets'),web:$('#web').checked}
}
function quoteInfo(d,existing){
  const level={confirmed:'Расчёт проверен',estimate:'Расчёт по условиям',incomplete:'Итог пока неизвестен'}
  const titles={rate:'курс',shipping:'доставка',fee:'комиссия',price:'цена'}
  const missing=(d.missing_costs||[]).map(k=>titles[k])
  return (d.price?'<div class="meta">'+esc(level[d.price_confidence])+(missing.length?' · Требуется '+esc(missing.join(', ')):'')+
    (existing&&d.total!=null&&d.evidence&&page!=='search'?button(d.price_confidence==='confirmed'?'Снять отметку':'Я проверил цену','verify','link'):'')+'</div>':'')+
   (d.history?.length?'<details><summary>История предложения · '+d.history_count+'</summary>'+d.history.map(p=>'<p class="row"><span class="grow">'+stamp(p.checked)+'<br><small>'+(availability[p.status]||'Архивная запись')+'</small></span><strong>'+esc(p.total!=null?money(p.total):p.price?money(p.price,p.currency):'—')+'</strong></p>').join('')+
    (d.history_count>d.history.length?'<small>Показаны последние десять изменений.</small>':'')+'</details>':'')
}
async function manualLinks(q){
  const box=$('#manual')
  if(!box||!q)return
  try{
    const res=await fetch('/api/markets?query='+encodeURIComponent(q.canonical||q.query))
    const all=await res.json()
    box.innerHTML='<summary>Проверить на площадках вручную</summary><p class="meta">Это ссылки поиска. Они не подтверждают наличие и доставку.</p><div class="tools">'+
       all.filter(m=>!q.markets?.length||q.markets.includes(m.id)).map(m=>'<a class="link" href="'+esc(m.url)+'" target="_blank" rel="noopener noreferrer">'+esc(m.label)+' ↗</a>').join('')+'</div>'
  }catch{box.textContent='Не удалось загрузить ссылки площадок.'}
}
function scheduleDialog(){
  const cfg=state.config
  const settings=cfg.schedule
  const field=(name,title,min,max)=>'<label>'+title+'<input type="number" min="'+min+'" max="'+max+'" required name="'+name+'" value="'+settings[name]+'"></label>'
  popup('<h2 id="title">Расписание и лимиты</h2><form class="stack" id="hours">'+
    '<label class="choice"><input type="checkbox" name="active" '+(settings.active?'checked':'')+'>Проверять по расписанию</label>'+
      '<label class="choice"><input type="checkbox" name="monitor" '+(settings.monitor?'checked':'')+'>Собирать новые публикации в библиотеку</label>'+
    '<small>'+(cfg.codex?'При выключении остаются ручные запросы.':'Запуски Codex отключены на сервере. Расписание сохранится для следующего запуска с подключённой моделью.')+'</small>'+
    field('hour','Ежедневная проверка с этого часа по Москве',0,23)+
      field('interval','Интервал Telegram в секундах',60,3600)+field('vk_interval','Интервал VK в секундах',900,86400)+field('store_days','Проверять правила каждые N дней, 0 — вручную',0,365)+
    field('daily_limit','Вызовов Codex за сутки, не более '+cfg.ceiling,0,cfg.ceiling)+
    '<small>Общий лимит базы — '+cfg.stats.cap+' вызовов. Кешированные ответы и ошибки тоже расходуют попытку. Настройки вступят в силу со следующего цикла.</small>'+
    '<p class="red" role="alert"></p><button class="btn primary">Сохранить</button></form>')
  $('#hours').onsubmit=async e=>{
    e.preventDefault()
    const form=new FormData(e.currentTarget)
      const data=Object.fromEntries(['hour','interval','vk_interval','store_days','daily_limit'].map(k=>[k,Number(form.get(k))]))
      try{await change('schedule',{...data,active:form.has('active'),monitor:form.has('monitor')})}catch(err){$('#hours [role=alert]').textContent=err.message}
  }
}
