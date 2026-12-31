'use strict'

const journal={view:'',query:'',filter:'',usageRange:7}
const journalFailed=s=>/ошиб|неизвест|отклон|сбой/i.test(s)
function journalLine(title,status,meta,extra=''){
  return '<article class="jr-line"><div class="jr-headline"><h3>'+esc(title)+'</h3><strong class="'+
    (journalFailed(status)?'jr-fail':/Готово|Отправлено|Доставлено/.test(status)?'jr-ok':'')+'">'+esc(status)+
    '</strong></div><small>'+esc(meta)+'</small>'+extra+'</article>'
}
function taskLine(j){
  const info=j.initial_search
  const label=(info?'Первый поиск':null)||({pilot:'Первый поиск',daily:'Ежедневная проверка',feed:'Публикации',refresh:'Обновление'})[j.mode]||
    ({interests:'Интерес',shops:'Условия магазина',searches:'Поиск'})[j.kind]||'Проверка'
  const failed=journalFailed(j.state)
  const gaps=failed?j.gaps?.slice(1):j.gaps
  const detail=info?({prepare:'Подготовка',expand:'Уточнение запроса',discover:'Поиск',extract:'Разбор предложений',
    apply:'Сохранение',complete:'Завершение'})[info.stage]:''
  const scheduled=info&&j.state==='В очереди'&&j.retry>Date.now()/1000
  const retry=info?.manual_retry&&(!window.figuresHub||state.config.permissions.includes('jobs'))
  return journalLine(j.label,scheduled?'Повтор назначен':j.state,label+' · '+stamp(j.created)+
    (j.count!=null&&j.kind!=='shops'?' · Предложений '+j.count:''),
    (j.kind==='feed'?'<p class="jr-batch">'+(j.post_count??0)+' публикаций · '+(j.interest_count??0)+' интересов · '+(j.historical?'История':'Новые посты')+'</p>':'')+
    (info?'<p>'+esc([detail,info.attempt?'Попытка '+info.attempt:'',info.external_success===true?'Ответ получен':'',
      scheduled?'Повтор '+stamp(j.retry*1000):''].filter(Boolean).join(' · '))+'</p>':'')+
    (failed&&j.gaps?.length?'<p>'+esc(j.gaps[0])+'</p>':'')+
    (retry?'<button class="btn" data-initial="'+esc(j.id)+'">'+(info.may_charge?'Условия повтора':'Продолжить сохранение')+'</button>':'')+
    issues(gaps).replace('<details>','<details id="job-'+esc(j.id)+'">')+
    (j.decisions?.length?'<details id="decision-'+esc(j.id)+'"><summary>Решения по публикациям · '+j.decisions.length+'</summary>'+
      j.decisions.map(v=>'<p>'+esc(v.state)+' · <a class="link" target="_blank" rel="noopener noreferrer" href="'+esc(v.url)+'">Публикация ↗</a></p>').join('')+'</details>':''))
}
function offerInitialRetry(job){
  const info=job.initial_search
  const warning=info.may_charge?'Результат предыдущего запроса не подтверждён. Повторный запрос может ещё раз потратить лимит подписки.':
    'Продолжим с сохранённого результата. Повторно запрашивать его не потребуется.'
  popup('<h2 id="title">Первый поиск</h2><p>'+esc(job.label)+'</p><p>'+warning+'</p>'+
    '<button class="btn primary full" id="confirmInitial">'+(info.may_charge?'Повторить поиск':'Продолжить сохранение')+'</button>')
  $('#confirmInitial').onclick=async event=>{
    event.currentTarget.disabled=true
    try{
      await change('jobs/retry-initial',{id:job.id,revision:info.revision,version:info.version,confirm_charge:info.may_charge})
    }catch(error){
      if(panel.open&&$('#confirmInitial'))panel.close()
      tell(error.message)
      await reload()
    }
  }
}
function deliveryRows(p,events){
  const rows=state.notices.map(n=>({title:n.item.name,source:[n.item.vendor,n.deliveryKind].filter(Boolean).join(' · '),status:n.status,at:n.created,card:n.family,telegram:n.telegramUrl,url:n.item.url,error:n.error}))
  for(const event of state.config.forum?.events||[])rows.push(event)
  if(p?.delivery){
    const d=p.delivery
    const post=events.find(v=>v.event.id===d.event)
    rows.push({title:post?.title||'Тестовое сообщение',source:'Разовая отправка'+(post?' · '+post.shop:''),
      status:d.status,at:d.at,url:post?.event.url})
  }
  return rows.sort((a,b)=>Date.parse(b.at)-Date.parse(a.at))
}
function forumSummary(f){
  if(!f)return ''
  const total=f.topics.filter(t=>t.state==='ready').length
  const received=f.inbox.reduce((sum,r)=>sum+r.count,0)
  return '<section><h3>Telegram · Figures Hub</h3><p>'+total+' тем · '+f.pending+' карточек ожидают публикации</p>'+
    '<a class="link" href="'+esc(f.url)+'" target="_blank" rel="noopener noreferrer">Открыть группу ↗</a>'+(f.invite?' · <a class="link" href="'+esc(f.invite)+'" target="_blank" rel="noopener noreferrer">Вступить ↗</a>':'')+
    '<details id="forumTopics"><summary>Темы и доставка</summary>'+f.topics.map(t=>'<p><a class="link" href="'+esc(t.url||'#')+'" target="_blank" rel="noopener noreferrer">'+esc(t.title)+'</a> · '+t.sent+' / '+t.total+(t.state==='closed'?' · закрыта':t.state!=='ready'?' · ожидает':'')+(t.error?'<br><small class="red">'+esc(t.error)+'</small>':'')+'</p>').join('')+'</details>'+
    '<details id="forumInbox"><summary>Входящие репосты · '+received+'</summary>'+(f.intake===false?'<p>Подключение старого канала ожидает подтверждения.</p>':'')+(f.inbox.length?f.inbox.map(v=>'<p>'+esc(v.state)+' · '+v.count+'</p>').join(''):'<p>Новые объявления пока не поступили.</p>')+(f.reviews||[]).map(v=>'<p><a class="link" target="_blank" rel="noopener noreferrer" href="'+esc(v.url)+'">Репост ↗</a> · '+esc(v.state)+'<br><small>'+esc(v.error)+'</small></p>').join('')+'</details></section>'
}
function tgHistorySummary(h){
  if(!h?.sources)return ''
  return '<section><h3>История Telegram</h3><p>'+esc(h.active?'Сбор выполняется или ожидает очередь':'Чтение завершено')+' · с '+esc(h.cutoff||'начала истории')+'</p>'+
    Object.entries(h.sources).map(([url,v])=>'<p>'+esc('@'+url.split('/')[3])+' · '+esc(v.posts||0)+' публикаций · '+esc(v.oldest||'ещё не проверено')+(v.state==='boundary'?' · завершено':'')+(v.error?' · '+esc(v.error):'')+'</p>').join('')+'</section>'
}
function journalInfo(p,c){
  const active=c.codex&&c.schedule.active
  const stats=c.stats
  const status=demo?'Учебная база. Внешних запросов нет.':!c.codex?'Codex выключен':
    !active?'Проверки Codex на паузе':'Проверки Codex с '+c.schedule.hour+':00 МСК · Telegram каждые '+c.schedule.interval+' с'
  return '<div class="jr-info">'+monitorPanel(p,c)+tgHistorySummary(c.tgHistory)+forumSummary(c.forum)+
    '<section><h3>Источники и отправка</h3><p>Telegram '+(c.telegram?'подключён':'без сессии')+
    ' · Бот '+(c.bot?'настроен':'не настроен')+'</p><small>Автоотправка '+(c.notificationsHeld?'на паузе':c.alerts?'включена':'выключена')+'</small>'+
    (c.notificationSettings?'<p class="jr-note">'+(c.notificationsHeld?'Сбор продолжается. ':'')+'Ожидают отправки · '+(c.notificationSettings.counts['Ожидает']||0)+' семейств'+(c.notificationSettings.counts['Нужна привязка']?' · Нужна привязка '+c.notificationSettings.counts['Нужна привязка']:'')+'</p><button id="notifySettings" class="btn">Настройки рассылки</button>':'')+coverageSummary()+'</section><section><h3>'+esc(status)+'</h3>'+
    '<p>Сегодня · '+c.used+' запросов<br>'+ (c.limit==null?'Дневной лимит отключён':'Дневной лимит · '+c.limit)+'</p>'+
    (c.feedModel?'<small>Разбор публикаций · '+esc(c.feedModel.model)+' · '+esc(c.feedModel.effort)+'</small>':'')+
    (stats?'<small>Всего '+stats.count+' запусков'+(stats.cap==null?'':' / '+stats.cap)+'</small>':'')+
    (stats?.unloggedToday?'<small>Попыток без записи сегодня · '+stats.unloggedToday+'. Они учтены в дневном ограничении.</small>':'')+'</section></div>'
}
function journalFeed(p,events,sent){
  const feed=journal.view==='feed',jobs=journal.view==='tasks'
  if(journal.view==='usage'){
    $('#jrPane').innerHTML='<div id="jrList">'+usagePanel(state.config.stats,journal.usageRange)+'</div>'
    const range=$('#usageRange')
    if(range)range.onchange=e=>{journal.usageRange=Number(e.target.value);journalFeed(p,events,sent);$('#usageRange')?.focus()}
    return
  }
  const rows=feed?events:jobs?state.jobs:sent
  const facet=r=>feed?r.shop:jobs?r.state:r.status
  const values=[...new Set(rows.map(facet))].sort((a,b)=>a.localeCompare(b,'ru'))
  if(!values.includes(journal.filter))journal.filter=''
  const label=feed?'Все магазины':'Все статусы'
  const prompt=feed?'Фигурка, интерес или магазин':jobs?'Поиск по заданиям':'Поиск по уведомлениям'
  $('#jrPane').innerHTML=(rows.length?'<div class="jr-search"><label class="field">'+icon('search')+
    '<input type="search" id="jrSearch" aria-label="'+prompt+'" placeholder="'+prompt+'" value="'+esc(journal.query)+'"></label>'+
    '<select id="jrFilter" aria-label="'+label+'"><option value="">'+label+'</option>'+
    values.map(v=>'<option '+(journal.filter===v?'selected':'')+'>'+esc(v)+'</option>').join('')+'</select></div>':'')+
    (feed?'<p class="jr-note">Цены из публикаций. Наличие и доставка до Москвы требуют проверки.</p>':'')+
    (jobs?'<div class="jr-queue-summary">'+['В очереди','В работе','Ошибка'].map(status=>'<span>'+status+' <strong>'+(state.jobCounts?.[status]??rows.filter(r=>r.state===status).length)+'</strong></span>').join('')+'</div>':'')+
    '<div id="jrList"></div>'
  function fill(){
    const normalize=text=>text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu,' ').trim()
    const term=normalize(journal.query)
    const result=rows.filter(r=>{
      const text=feed?r.event.text:jobs?[r.label,r.state,...(r.gaps||[])].join(' '):[r.title,r.status,r.source].join(' ')
      return (!journal.filter||journal.filter===facet(r))&&normalize(text).includes(term)
    })
    const empty=feed?(!p.active?'Тестовое наблюдение на паузе.':p.channels.some(r=>r.error)?
      'Часть каналов недоступна. Проверьте состояние мониторинга.':!state.config.telegram||!p.channels.length||!p.interests?
      'Настройте подключение Telegram, каналы и интересы.':p.channels.some(r=>r.pending)?'Проверяем каналы…':'Совпадений пока нет.'):
      jobs?'Заданий пока нет.':'Уведомлений пока нет.'
    $('#jrList').innerHTML=result.map(r=>feed?publicationRow(r):jobs?taskLine(r):
      journalLine(r.title,r.status,r.source+' · '+stamp(r.at),(r.error?'<p class="jr-fail">'+esc(r.error)+'</p>':'')+(r.url?'<a class="link" href="'+esc(r.url)+'" target="_blank" rel="noopener noreferrer">Пост магазина ↗</a> ':'')+
      (r.card?'<a class="link" href="#figure/'+esc(r.card)+'">Карточка</a> ':'')+
      (r.telegram?'<a class="link" href="'+esc(r.telegram)+'" target="_blank" rel="noopener noreferrer">Telegram ↗</a>':''))
    ).join('')||'<div class="jr-empty" role="status">'+(rows.length?
      'Ничего не найдено. '+button('Сбросить фильтры','jrReset','link'):empty)+'</div>'
    if(jobs)qa('[data-initial]',b=>b.onclick=()=>offerInitialRetry(rows.find(j=>j.id===+b.dataset.initial)))
    if($('#jrReset'))$('#jrReset').onclick=()=>{
      journal.filter=journal.query=$('#jrFilter').value=$('#jrSearch').value=''
      fill()
      $('#jrSearch').focus()
    }
  }
  if(rows.length){
    $('#jrSearch').oninput=e=>{journal.query=e.target.value;fill()}
    $('#jrFilter').onchange=e=>{journal.filter=e.target.value;fill()}
  }
  fill()
}

function jobsPage(){
  const c=state.config,p=demo?null:state.watchpilot
  const events=(p?.events||[]).map(publication).sort((a,b)=>Date.parse(b.event.posted)-Date.parse(a.event.posted))
  const sent=deliveryRows(p,events)
  const views=[...(p?[['feed','Посты',events.length]]:[]),['tasks','Задания',state.jobCounts?Object.values(state.jobCounts).reduce((a,b)=>a+b,0):state.jobs.length],
    ['sent','Отправки',sent.length],['usage','Codex',c.stats?.count||0]]
  if(!views.some(([id])=>id===journal.view))journal.view=views[0][0]
  const opened=[...app.querySelectorAll('details[open][id]')].map(v=>v.id)
  const defaultClosed=['jrUsage','usageModels'].filter(id=>$('#'+id)?.open===false)
  const focus=document.activeElement
  const active=focus.id||focus.closest('details')?.id
  const link=focus.getAttribute('href')
  const oldTop=focus.getBoundingClientRect().top
  const failures=p?.channels.filter(v=>v.error).length||0
  app.innerHTML='<section class="journal"><div class="line"><h1>Журнал</h1>'+
    '<button id="schedule" class="btn">Расписание</button></div>'+
    (c.error?'<p class="jr-fail">'+esc(c.error)+'</p>':'')+
    '<div class="jr-layout"><details id="jrRail"><summary>'+
    (p?'Мониторинг · '+(failures?'Ошибок '+failures:journalStatus(p,c)):'Состояние сервиса')+
    '</summary></details><div class="jr-main"><div class="jr-switch" role="group" aria-label="Раздел журнала">'+
    views.map(([id,label,count])=>'<button id="view-'+id+'" data-journal="'+id+'" aria-pressed="'+
      (journal.view===id)+'">'+label+
      ' <span class="jr-count">'+count+'</span></button>').join('')+
    '</div><div id="jrPane"></div></div></div></section>'
  // Move a single set of controls between the desktop column and the mobile disclosure.
  const rail=$('#jrRail')
  rail.insertAdjacentHTML('afterend',journalInfo(p,c))
  const info=$('.jr-info')
  if(!window.figuresHub)info.insertAdjacentHTML('beforeend','<a class="link" href="'+(demo?'/':'/?demo=1')+'">'+
    (demo?'В личную библиотеку':'Учебная база')+' ↗</a>')
  const narrow=matchMedia('(max-width:960px)')
  function arrange(){
    if(narrow.matches)rail.append(info)
    else rail.after(info)
  }
  arrange()
  narrow.addEventListener('change',arrange,{signal:journal.screen.signal})
  const coverage=info.querySelector('details.coverage')
  if(coverage)coverage.id='jrCoverage'
  for(const mode of ['start','stop','poll','replay']){
    const btn=$('#watch'+mode[0].toUpperCase()+mode.slice(1))
    if(btn)btn.onclick=()=>mode==='stop'&&c.schedule?.monitor?change('schedule',{...c.schedule,monitor:false}).catch(e=>tell(e.message)):action('watchpilot',{mode})
  }
  $('#schedule').onclick=scheduleDialog
  if($('#notifySettings'))$('#notifySettings').onclick=notificationDialog
  const show=()=>journalFeed(p,events,sent)
  qa('[data-journal]',b=>b.onclick=()=>{
    if(b.dataset.journal===journal.view)return
    journal.view=b.dataset.journal
    journal.filter=journal.query=''
    qa('[data-journal]',v=>v.setAttribute('aria-pressed',v===b))
    show()
  })
  show()
  for(const id of defaultClosed)if($('#'+id))$('#'+id).open=false
  for(const id of opened){
    const el=document.getElementById(id)
    if(el?.tagName==='DETAILS')el.open=true
  }
  const node=active&&document.getElementById(active)
  const target=link?[...document.links].find(a=>a.getAttribute('href')===link):
    node?.tagName==='DETAILS'?node.querySelector('summary'):node
  if(target){
    target.focus({preventScroll:true})
    window.scrollBy(0,target.getBoundingClientRect().top-oldTop)
  }
}


function notificationDialog(){
  const n=state.config.notificationSettings,s=n.settings
  const events={new:'Новая фигурка',seller:'Новый продавец или комплектация',best:'Новый лучший итог',price:'Значимая смена цены',availability:'Изменение наличия или релиза'}
  popup('<h2 id="title">Настройки рассылки</h2><form id="notificationForm" class="stack">'+
    '<label class="choice"><input name="hold" type="checkbox" '+(n.held?'checked':'')+'>Приостановить только отправку</label><small>Сбор продолжается. Ожидающие события сохраняются.</small>'+
    '<fieldset class="choices"><legend>О чём сообщать</legend>'+Object.entries(events).map(([key,label])=>'<label class="choice"><input name="'+key+'" type="checkbox" '+(s[key]?'checked':'')+'>'+label+'</label>').join('')+'</fieldset>'+
    '<label>Минимальное изменение цены, ₽<input name="price_rub" type="number" min="0" max="1000000" value="'+s.price_rub+'"></label>'+
    '<label>Минимальное изменение цены, %<input name="price_percent" type="number" min="0" max="100" step=".1" value="'+s.price_percent+'"></label>'+
    '<label>Объединять новые предложения за, с<input name="coalesce_seconds" type="number" min="0" max="3600" value="'+s.coalesce_seconds+'"></label>'+
    '<label>Пауза между публикациями, с<input name="delivery_interval" type="number" min="0" max="3600" value="'+(s.delivery_interval??15)+'"></label>'+
    '<small>Если заданы оба порога цены, учитываются оба. Новый продавец и новый лучший итог имеют отдельные настройки.</small>'+
    '<p class="red" role="alert"></p><button class="btn primary">Сохранить</button></form>'+
    (!demo&&!state.config.forum?'<button class="btn" id="reconcileNotices">Сверить ранее отправленные посты</button><p class="meta" id="reconcileResult"></p>':''))
  $('#notificationForm').onsubmit=async e=>{
    e.preventDefault()
    const form=new FormData(e.currentTarget)
    const data=Object.fromEntries(['hold',...Object.keys(events)].map(k=>[k,form.has(k)]))
    for(const k of ['price_rub','price_percent','coalesce_seconds','delivery_interval'])data[k]=Number(form.get(k))
    try{await change('notifications/settings',data)}catch(err){$('#notificationForm [role=alert]').textContent=err.message}
  }
  if($('#reconcileNotices'))$('#reconcileNotices').onclick=async()=>{
    const b=$('#reconcileNotices');b.disabled=true
    $('#reconcileResult').textContent='Проверяем выбранный чат…'
    try{const r=await api('notifications/reconcile',{});$('#reconcileResult').textContent='Привязано семейств: '+r.families+'.'}catch(e){$('#reconcileResult').textContent=e.message}finally{b.disabled=false}
  }
}
