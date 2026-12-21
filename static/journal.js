'use strict'

const journal={view:'',query:'',filter:''}
const journalFailed=s=>/ошиб|неизвест|отклон|сбой/i.test(s)
function journalLine(title,status,meta,extra=''){
  return '<article class="jr-line"><div class="jr-headline"><h3>'+esc(title)+'</h3><strong class="'+
    (journalFailed(status)?'jr-fail':/Готово|Отправлено|Доставлено/.test(status)?'jr-ok':'')+'">'+esc(status)+
    '</strong></div><small>'+esc(meta)+'</small>'+extra+'</article>'
}
function taskLine(j){
  const label=({pilot:'Первый поиск',daily:'Ежедневная проверка',feed:'Telegram',refresh:'Обновление'})[j.mode]||
    ({interests:'Интерес',shops:'Условия магазина',searches:'Поиск'})[j.kind]||'Проверка'
  const failed=journalFailed(j.state)
  const gaps=failed?j.gaps?.slice(1):j.gaps
  return journalLine(j.label,j.state,label+' · '+stamp(j.created)+
    (j.count!=null&&j.kind!=='shops'?' · Внешних предложений '+j.count:''),
    (failed&&j.gaps?.length?'<p>'+esc(j.gaps[0])+'</p>':'')+
    issues(gaps).replace('<details>','<details id="job-'+esc(j.id)+'">')+
    (j.decisions?.length?'<details id="decision-'+esc(j.id)+'"><summary>Решения по публикациям · '+j.decisions.length+'</summary>'+
      j.decisions.map(v=>'<p>'+esc(v.state)+' · <a class="link" target="_blank" rel="noopener noreferrer" href="'+esc(v.url)+'">Публикация ↗</a></p>').join('')+'</details>':''))
}
function deliveryRows(p,events){
  const rows=state.notices.map(n=>({title:n.item.name,source:n.item.vendor,status:n.status,at:n.created}))
  if(p?.delivery){
    const d=p.delivery
    const post=events.find(v=>v.event.id===d.event)
    rows.push({title:post?.title||'Тестовое сообщение',source:'Разовая отправка'+(post?' · '+post.shop:''),
      status:d.status,at:d.at,url:post?.event.url})
  }
  return rows.sort((a,b)=>Date.parse(b.at)-Date.parse(a.at))
}
function journalInfo(p,c){
  const active=c.codex&&c.schedule.active
  const stats=c.stats
  const status=demo?'Учебная база. Внешних запросов нет.':!c.codex?'Codex выключен':
    !active?'Проверки Codex на паузе':'Проверки Codex с '+c.schedule.hour+':00 МСК · Telegram каждые '+c.schedule.interval+' с'
  return '<div class="jr-info">'+monitorPanel(p,c)+
    '<section><h3>Источники и отправка</h3><p>Telegram '+(c.telegram?'подключён':'без сессии')+
    ' · Бот '+(c.bot?'настроен':'не настроен')+'</p><small>Автоотправка '+(c.alerts?'включена':'выключена')+'</small>'+
    coverageSummary()+'</section><section><h3>'+esc(status)+'</h3>'+
    '<p>Дневной счётчик · '+c.used+'<br>Текущий лимит в день · '+c.limit+'</p>'+
    (stats?'<small>В журнале Codex · '+stats.count+' из '+stats.cap+' запусков</small>':'')+
    (stats?.unloggedToday?'<small>Попыток без записи сегодня · '+stats.unloggedToday+'. Они учтены в дневном ограничении.</small>':'')+'</section></div>'
}
function journalFeed(p,events,sent){
  const feed=journal.view==='feed',jobs=journal.view==='tasks'
  if(journal.view==='usage'){
    $('#jrPane').innerHTML='<div id="jrList">'+(usagePanel(state.config.stats)||'<p class="jr-empty">Запусков Codex пока нет.</p>')+'</div>'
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
      journalLine(r.title,r.status,r.source+' · '+stamp(r.at),r.url?
        '<a class="link" href="'+esc(r.url)+'" target="_blank" rel="noopener noreferrer">Пост магазина ↗</a>':'')
    ).join('')||'<div class="jr-empty" role="status">'+(rows.length?
      'Ничего не найдено. '+button('Сбросить фильтры','jrReset','link'):empty)+'</div>'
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
  const views=[...(p?[['feed','Посты',events.length]]:[]),['tasks','Задания',state.jobs.length],
    ['sent','Отправки',sent.length],['usage','Codex',c.stats?.count||0]]
  if(!views.some(([id])=>id===journal.view))journal.view=views[0][0]
  const opened=[...app.querySelectorAll('details[open][id]')].map(v=>v.id)
  const usageClosed=$('#jrUsage')?.open===false
  const focus=document.activeElement
  const active=focus.id||focus.closest('details')?.id
  const link=focus.getAttribute('href')
  const oldTop=focus.getBoundingClientRect().top
  const failures=p?.channels.filter(v=>v.error).length||0
  app.innerHTML='<section class="journal"><div class="line"><h1>Журнал</h1>'+
    '<button id="schedule" class="btn">Расписание и лимиты</button></div>'+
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
  info.insertAdjacentHTML('beforeend','<a class="link" href="'+(demo?'/':'/?demo=1')+'">'+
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
  const show=()=>journalFeed(p,events,sent)
  qa('[data-journal]',b=>b.onclick=()=>{
    if(b.dataset.journal===journal.view)return
    journal.view=b.dataset.journal
    journal.filter=journal.query=''
    qa('[data-journal]',v=>v.setAttribute('aria-pressed',v===b))
    show()
  })
  show()
  if(usageClosed&&$('#jrUsage'))$('#jrUsage').open=false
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
