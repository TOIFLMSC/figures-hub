'use strict'

function journalStatus(p,c){
  if(c.schedule?.monitor&&c.schedule.active)return 'Сбор включён'
  if(!p.active)return 'На паузе'
  if(!c.telegram||!p.interests||!p.channels.length)return 'Нужна настройка'
  const waiting=p.channels.filter(r=>r.pending).length
  return waiting?'Осталось проверить · '+waiting:'Включён'
}

function browserMonitor(c){
  const m=c.vkBrowserMonitor
  if(!m?.heartbeat)return ''
  const fresh=Date.now()-Date.parse(m.heartbeat)<180000
  const states={waiting:'В очереди',loading:'Чтение страницы',success:'Проверено',error:'Ошибка · будет повтор',permission:'Нужно разрешение',removed:'Источник отключён',paused:'На паузе'}
  const label=!m.enabled?'Выключен':!fresh?'Нет связи с браузером':m.error?m.error:'Каждые '+m.interval+' мин'
  return '<details><summary>Автосбор VK · '+esc(label)+'</summary><p>Связь с браузером · '+stamp(m.heartbeat)+'</p>'+
    m.sources.map(v=>'<div class="check-row"><strong>'+esc(v.source.split('/').pop())+'</strong><small>'+
      esc(fresh?(states[v.state]||v.state):'Данные последнего сеанса')+'</small>'+
      (v.last_attempt?'<small>Попытка · '+stamp(v.last_attempt)+'</small>':'')+
      (v.last_success?'Последнее чтение '+stamp(v.last_success)+' · Записей '+v.posts+' · Заданий '+v.jobs+' · Пропущено '+v.skipped:'Чтение ещё не подтверждено')+
      (v.photos!=null?'<small>С фотографиями '+v.with_photos+' · Фото '+v.photos+' · С датой '+v.dated+'</small>':'')+
      (v.details?'<small>'+esc(v.details)+'</small>':'')+
      (v.error?'<p class="jr-fail">'+esc(v.error)+'</p>':'')+
      (fresh&&m.enabled&&v.due&&!['paused','removed'].includes(v.state)?'<small>Следующая проверка · '+stamp(v.due)+'</small>':'')+'</div>').join('')+'</details>'
}

function monitorPanel(p,c){
  if(!p||demo)return ''
  const ready=c.telegram&&p.interests&&p.channels.length
  const latest=p.channels.map(v=>v.checked).filter(Boolean).sort().pop()
  const errors=p.channels.filter(r=>r.error)
  const status=journalStatus(p,c)
  const live=!!(c.schedule?.monitor&&c.schedule.active)
  const control=live?button('Приостановить сбор','watchStop'):p.active?button('Приостановить тест','watchStop'):
    ready?button('Запустить тест','watchStart'):''
  const run=!live&&p.active&&ready&&!p.channels.some(r=>r.pending)
  return '<div id="watchpilot"><div class="jr-heading"><h3>Мониторинг магазинов</h3>'+
    '<strong class="'+(status==='Включён'?'jr-ok':'')+'">'+status+'</strong></div>'+
    '<p>Интересов '+p.interests+' · Источников '+p.channels.length+' · Telegram каждые '+(live?c.schedule.interval:p.interval)/60+' мин</p>'+
    (live?'<p>VK '+(c.vk?'API каждые '+c.schedule.vk_interval/60+' мин':c.vkBrowserChecks?.length?'через браузер · последняя передача '+stamp(c.vkBrowserChecks.map(v=>v.checked).sort().pop()):c.vkBrowser?'ожидает первое чтение расширением':'ожидает подключения')+'</p>':'')+
    browserMonitor(c)+
    '<small>'+(latest?'Последняя проверка · '+stamp(latest):'Проверок ещё не было')+'</small>'+
    '<p>'+(live?'Новые совпадения разбираются и добавляются в библиотеку. Отправка зависит от настроек интересов.':'Тестовый режим. Совпадения остаются в журнале.')+'</p>'+
    (!ready?'<p>Нужны <a class="link" href="#shops">Telegram и канал магазина</a>, а также <a class="link" href="#interests">активный интерес</a>.</p>':'')+
    errors.map(r=>'<p class="jr-fail">'+esc(r.shop+' · '+r.error)+'</p>').join('')+
    '<div class="jr-actions">'+(run?button('Проверить новые','watchPoll','btn primary'):'')+control+
    (run?button('Повторить выборку','watchReplay','link'):'')+'</div>'+
    '<details id="jrChannels"><summary>Проверки каналов · '+p.channels.length+'</summary>'+
    '<p>'+(live?'Проверяются новые сообщения. Сложные публикации остаются в очереди при исчерпании лимита Codex.':'Первый просмотр охватывает до 100 последних сообщений на канал. Затем проверяем новые посты без вызовов Codex.')+'</p>'+
    p.channels.map(r=>'<div class="check-row"><strong>'+esc(r.shop+' · @'+r.url.split('/').pop())+'</strong>'+
      '<small>'+stamp(r.checked)+'</small>'+ (r.error?esc(r.error):r.checked?
        (r.sample?'Выборка':'Новые сообщения')+' · Подписей '+r.captions+' · Совпадений '+r.hits:'')+'</div>').join('')+
    '</details></div>'
}

// Only use an explicit full price or price. A deposit alone is never the offer price.
function publication(event){
  const lines=event.text.split('\n')
  const shop=lines[0].replace(/^Figures Hub · /,'')
  const title=lines[1]||'Публикация магазина'
  const facts=lines.slice(2,-1)
  const hit=facts.find(line=>line.startsWith('Совпало · '))||''
  const subject=hit.slice('Совпало · '.length)
  const prices=facts.filter(line=>/^(полная (стоимость|цена)|цена)\s*[:—\d]/i.test(line))
  const quote=prices.length===1?prices[0].replace(/^(полная (стоимость|цена)|цена)\s*[:—]?\s*/i,''):''
  const rollup=prices.length>1||facts.some(v=>v.includes('несколько комплектаций'))
  const amount=quote.match(/^(\d[\d\s]*)\s*(₽|руб(?:лей|ля|ль)?\.?|юан(?:ей|ь|я)|CNY|RUB)$/i)
  const price=rollup?'Несколько версий':amount?
    money(Number(amount[1].replace(/\s/g,'')),/^(юан|CNY)/i.test(amount[2])?'CNY':'RUB'):quote
  return {event,shop,title,facts,subject,price}
}

function publicationRow({event,shop,title,facts,subject,price}){
  const matches=state.interests.filter(q=>subject.split(', ').includes(q.query))
  const interest=matches.find(q=>q.kind==='Персонаж')||matches[0]
  const offer=state.library.flatMap(g=>g.offers).find(d=>d.url===event.url&&d.photos?.length)
  const photo=offer?'<img class="jr-photo" alt="" '+photoAttribute(offer.photos[0])+' loading="lazy">':
    interest?.portrait?'<span title="'+esc('Интерес · '+interest.query)+'">'+interestArt(interest)+'</span>':''
  const receipt=state.watchpilot.delivery
  return '<article class="jr-event">'+photo+'<div class="jr-body">'+
    '<small>'+esc(shop)+' · '+(event.posted?stamp(event.posted):'Найдено '+stamp(event.found))+(event.sample?' · Выборка':' · Новый пост')+'</small>'+
    '<div class="jr-headline"><h3>'+esc(title)+'</h3>'+
    (price?'<strong class="jr-price">'+esc(price)+'</strong>':'<small>Цена не указана</small>')+'</div>'+
    (subject?'<p class="jr-subject">'+esc(subject)+'</p>':'')+
    (receipt?.event===event.id?'<p class="jr-receipt">Разовая отправка · '+esc(receipt.status)+'</p>':'')+
    '<div class="jr-more"><details id="post-'+esc(event.id)+'"><summary>Подробности</summary>'+
    '<div>'+facts.map(esc).join('<br>')+'</div></details>'+
    '<a href="'+esc(event.url)+'" target="_blank" rel="noopener noreferrer" aria-label="Открыть пост · '+esc(title)+'">'+(event.url.startsWith('https://vk.ru/')?'В VK':'В Telegram')+' ↗</a></div></div></article>'
}
