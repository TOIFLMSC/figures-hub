'use strict'
const productionLabels={official:'Официальная',studio:'Студийная',replica:'Реплика',unknown:'Тип не указан'}
const alertLabels={new:'Новое предложение',price:'Любая смена цены',drop:'Снижение итога',stock:'Появление в наличии',preorder:'Открытие предзаказа',change:'Любое изменение'}
const tokens=n=>n==null?'—':n.toLocaleString('ru-RU')
const taskLabels={shop:'Магазин',shop_local:'Условия Telegram',extract:'Публикации',extract_feed:'Общий разбор',expand:'Синонимы',discover:'Веб-поиск'}
function usagePanel(stats,range=30){
  if(!stats?.count)return '<p class="jr-empty">Запусков Codex пока нет.</p>'
  const days=new Map((stats.days||[]).map(d=>[d.date,d]))
  const end=new Date((stats.today||new Date().toISOString().slice(0,10))+'T00:00:00Z')
  const period=Array.from({length:range},(_,i)=>{
    const date=new Date(end.getTime()-(range-1-i)*86400000).toISOString().slice(0,10)
    return days.get(date)||{date,count:0,withoutUsage:0,usage:{},states:{}}
  })
  const total=k=>period.some(d=>d.usage[k]!=null)?period.reduce((n,d)=>n+(d.usage[k]||0),0):null
  const count=period.reduce((n,d)=>n+d.count,0),missing=period.reduce((n,d)=>n+d.withoutUsage,0)
  const input=total('input_tokens'),cached=total('cached_input_tokens'),output=total('output_tokens')
  const dayLabel=date=>date.slice(8,10)+'.'+date.slice(5,7)
  function chart(title,values,legend){
    const max=Math.max(1,...values.map(v=>v.parts.reduce((a,b)=>a+b,0)))
    return '<section class="usage-chart"><h3>'+title+'</h3><div class="chart-legend">'+legend+'</div>'+
      '<div class="chart-grid" aria-hidden="true"><div class="chart-axis"><span>'+tokens(max)+'</span><span>0</span></div>'+
      '<div class="chart-body"><div class="chart-bars">'+values.map((v,i)=>{
        const sum=v.parts.reduce((a,b)=>a+b,0)
        return '<div class="chart-slot" title="'+esc(v.tip)+'">'+
          '<div class="chart-bar" style="height:'+100*sum/max+'%">'+v.parts.map((n,k)=>
            '<i class="chart-segment seg-'+k+'" style="flex:'+n+'"></i>').join('')+'</div></div>'
      }).join('')+'</div><div class="chart-dates">'+
      [period[0],period[Math.floor(range/2)],period[range-1]].map(d=>'<span>'+dayLabel(d.date)+'</span>').join('')+
      '</div></div></div></section>'
  }
  const callChart=chart('Запросы по дням',period.map(d=>({parts:[d.count],tip:dayLabel(d.date)+' · '+d.count+' запросов'})),
    '<span class="legend-key seg-0">Все попытки</span>')
  const tokenChart=chart('Токены по дням',period.map(d=>({parts:[Math.max(0,(d.usage.input_tokens||0)-(d.usage.cached_input_tokens||0)),d.usage.cached_input_tokens||0,d.usage.output_tokens||0],
    tip:dayLabel(d.date)+' · вход '+tokens(d.usage.input_tokens)+' · кеш '+tokens(d.usage.cached_input_tokens)+' · выход '+tokens(d.usage.output_tokens)+(d.withoutUsage?' · без данных '+d.withoutUsage:'')})),
    '<span class="legend-key seg-0">Вход без кеша</span><span class="legend-key seg-1">Кеш</span><span class="legend-key seg-2">Выход</span>')
  const models=new Map()
  for(const day of period)for(const row of day.models||[]){
    const key=JSON.stringify([row.model,row.effort])
    const value=models.get(key)||{model:row.model,effort:row.effort,count:0,withoutUsage:0,usage:{}}
    value.count+=row.count;value.withoutUsage+=row.withoutUsage
    for(const [key,n] of Object.entries(row.usage||{}))value.usage[key]=(value.usage[key]||0)+n
    models.set(key,value)
  }
  const modelTable=models.size?'<details id="usageModels" open><summary>Расход по моделям за период</summary><div class="usage-table"><table><thead><tr><th>Модель / reasoning</th><th>Запросы</th><th>Вход</th><th>Кеш</th><th>Выход</th><th>Без данных</th></tr></thead><tbody>'+
    [...models.values()].sort((a,b)=>b.count-a.count).map(m=>'<tr><th scope="row">'+esc(m.model)+(m.effort?' · '+esc(m.effort):'')+'</th><td>'+m.count+'</td><td>'+tokens(m.usage.input_tokens)+'</td><td>'+tokens(m.usage.cached_input_tokens)+'</td><td>'+tokens(m.usage.output_tokens)+'</td><td>'+m.withoutUsage+'</td></tr>').join('')+
    '</tbody></table></div></details>':''
  const calls=stats.calls.filter(v=>v.created.slice(0,10)>=period[0].date)
  return '<section class="stats usage-dashboard"><div class="usage-heading"><div><h2>Расход Codex</h2><small>'+dayLabel(period[0].date)+' – '+dayLabel(period.at(-1).date)+' · МСК</small></div>'+
    '<label class="usage-range">Период <select id="usageRange" aria-label="Период статистики">'+[7,30,90].map(n=>'<option value="'+n+'" '+(n===range?'selected':'')+'>'+n+' дней</option>').join('')+'</select></label></div>'+
    '<div class="measures">'+[['Запросы',count],['Входные токены',count===missing?null:input],['В том числе кеш',count===missing?null:cached],['Выходные токены',count===missing?null:output]]
      .map(([label,n])=>'<div><small>'+label+'</small><strong>'+tokens(n)+'</strong></div>').join('')+'</div>'+
    (missing?'<p class="jr-note" role="status">У '+tokens(missing)+' запросов нет данных о токенах. График учитывает только измеренные значения.</p>':'')+
    callChart+tokenChart+modelTable+
    '<details id="usageDays"><summary>Точные значения по дням</summary><div class="usage-table"><table><thead><tr><th>Дата</th><th>Запросы</th><th>Вход</th><th>Кеш</th><th>Выход</th><th>Без данных</th></tr></thead><tbody>'+
    [...period].reverse().map(d=>'<tr><th scope="row">'+dayLabel(d.date)+'</th><td>'+d.count+'</td><td>'+tokens(d.usage.input_tokens)+'</td><td>'+tokens(d.usage.cached_input_tokens)+'</td><td>'+tokens(d.usage.output_tokens)+'</td><td>'+d.withoutUsage+'</td></tr>').join('')+
    '</tbody></table></div></details>'+
    '<details id="jrUsage" open><summary>Последние запросы · '+calls.length+'</summary><p class="sub">Учитываются все попытки, включая ошибки. Кеш уже входит во входные токены.</p>'+
    calls.map(v=>'<div class="usage-call"><div><strong>'+esc(v.label)+'</strong><small>'+esc(taskLabels[v.kind]||v.kind)+' · '+stamp(v.created)+' · '+esc(v.model)+(v.effort?' · '+esc(v.effort):'')+'</small><small>'+esc(v.state)+(v.seconds!=null?' · '+v.seconds+' с':'')+'</small></div>'+
    '<div class="usage-call-values"><small>Вход '+tokens(v.usage?.input_tokens)+'</small><small>Кеш '+tokens(v.usage?.cached_input_tokens)+'</small><small>Выход '+tokens(v.usage?.output_tokens)+'</small></div></div>').join('')+'</details></section>'
}
function checks(key,legend,values,selected=[]){
  if(!Object.keys(values).length)return ''
  return '<fieldset class="choices"><legend>'+esc(legend)+'</legend>'+Object.entries(values).map(([v,label])=>
    '<label class="choice"><input type="checkbox" name="'+key+'" value="'+esc(v)+'" '+(selected.map(String).includes(v)?'checked':'')+'>'+esc(label)+'</label>').join('')+'</fieldset>'
}
function preferences(q,once){
  return '<details><summary>Состояние и происхождение</summary>'+checks('conditions','Состояние',conditions,q.conditions)+
    checks('types','Тип производства',productionLabels,q.types)+'</details>'+
    '<details><summary>Где искать</summary><small>'+(state.config.collectionSources?'Без отметок поиск охватывает все разрешённые источники.':'Без отметок доступны все источники. Если выбраны конкретные магазины, в результатах останутся только их подтверждённые адреса.')+'</small>'+
    checks('shop_ids','Мои магазины',Object.fromEntries(state.shops.map(s=>[s.id,s.name])),q.shop_ids)+
    '<label class="choice"><input type="checkbox" id="web" '+(q.web===false?'':'checked')+'>'+(state.config.collectionSources?'Проверять названия и синонимы в интернете':'Включать веб-поиск')+'</label>'+
    (state.config.collectionSources?'':[...new Set((state.config.markets||[]).map(m=>m.group))].map(group=>checks('markets',group,Object.fromEntries(state.config.markets.filter(m=>m.group===group).map(m=>[m.id,m.label])),q.markets)).join(''))+'</details>'+
    (once?'':'<details><summary>События для уведомлений</summary><small>Если ничего не выбрать, сообщим обо всех изменениях и новых предложениях.</small>'+checks('alerts','Сообщать о событиях',alertLabels,q.alerts)+'</details>')
}
function readPreferences(q){
  const values=n=>[...panel.querySelectorAll('input[name="'+n+'"]:checked')].map(el=>el.value)
  return {shop_ids:values('shop_ids').map(Number),conditions:values('conditions'),types:values('types'),alerts:values('alerts'),markets:state.config.collectionSources?(q.markets||[]):values('markets'),web:$('#web').checked}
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
    const query=q.canonical||q.query
    const all=window.figuresHub?await api('markets',{query}):
      await fetch('/api/markets?query='+encodeURIComponent(query)).then(res=>res.json())
    box.innerHTML='<summary>Проверить на площадках вручную</summary><p class="meta">Это ссылки поиска. Они не подтверждают наличие и доставку.</p><div class="tools">'+
       all.filter(m=>!q.markets?.length||q.markets.includes(m.id)).map(m=>'<a class="link" href="'+esc(m.url)+'" target="_blank" rel="noopener noreferrer">'+esc(m.label)+' ↗</a>').join('')+'</div>'
  }catch{box.textContent='Не удалось загрузить ссылки площадок.'}
}
function scheduleDialog(){
  const cfg=state.config
  const settings=cfg.schedule
  const field=(name,title,min,max)=>'<label>'+title+'<input type="number" min="'+min+'" max="'+max+'" required name="'+name+'" value="'+(settings[name]??(name==='daily_limit'?max:''))+'"></label>'
  popup('<h2 id="title">Расписание</h2><form class="stack" id="hours">'+
    '<label class="choice"><input type="checkbox" name="active" '+(settings.active?'checked':'')+'>Проверять по расписанию</label>'+
      '<label class="choice"><input type="checkbox" name="monitor" '+(settings.monitor?'checked':'')+'>Собирать новые публикации в библиотеку</label>'+
    '<small>'+(cfg.codex?'При выключении остаются ручные запросы.':'Запуски Codex отключены на сервере. Расписание сохранится для следующего запуска с подключённой моделью.')+'</small>'+
    field('hour','Ежедневная проверка с этого часа по Москве',0,23)+
      field('interval','Интервал Telegram в секундах',60,3600)+field('vk_interval','Интервал VK в секундах',900,86400)+field('store_days','Проверять правила каждые N дней, 0 — вручную',0,365)+
    (cfg.ceiling!=null?field('daily_limit','Вызовов Codex за сутки, не более '+cfg.ceiling,0,cfg.ceiling):
      '<label>Дневной лимит (по желанию)<input type="number" min="0" max="10000" name="daily_limit" placeholder="Без ограничений" value="'+(settings.daily_limit??'')+'"></label>')+
    '<small>'+(cfg.stats.cap==null?'Общий лимит отключён. Настройте дневное ограничение при необходимости.':'Общий лимит базы — '+cfg.stats.cap+' вызовов.')+'</small>'+
    '<p class="red" role="alert"></p><button class="btn primary">Сохранить</button></form>')
  $('#hours').onsubmit=async e=>{
    e.preventDefault()
    const form=new FormData(e.currentTarget)
      const data=Object.fromEntries(['hour','interval','vk_interval','store_days'].map(k=>[k,Number(form.get(k))]))
      data.daily_limit=form.get('daily_limit')===''?null:Number(form.get('daily_limit'))
      try{await change('schedule',{...data,active:form.has('active'),monitor:form.has('monitor')})}catch(err){$('#hours [role=alert]').textContent=err.message}
  }
}
