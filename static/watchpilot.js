'use strict'

function renderWatchpilot(){
  const box=$('#watchpilot'), pilot=state.watchpilot
  if(!box || !pilot || demo)return
  const ready=state.config.telegram && pilot.interests && pilot.channels.length
  const pending=pilot.active && pilot.channels.filter(row=>row.pending).length
  const label=!pilot.active?'На паузе':!ready?'Ожидает настройки':
    pending?'Осталось проверить каналов · '+pending:'Включено'
  const enabled=pilot.active && ready && !pending
  const eventHtml=e=>'<article class="row"><div class="grow"><small>'+
    (e.sample?'Из недавних публикаций':'Новое сообщение')+' · '+stamp(e.posted)+'</small>'+
    '<p>'+e.text.split('\n').slice(1,-1).map(esc).join('<br>')+'</p>'+
    '<a class="link" rel="noopener noreferrer" target="_blank" href="'+esc(e.url)+'">'+
    esc(e.text.split('\n')[0].replace(/^Figures Hub · /,''))+' ↗</a></div></article>'
  box.innerHTML='<h3 class="section">Тестовое наблюдение в Telegram</h3>'+
    '<div class="meta">'+label+' · Интересов '+pilot.interests+' · Каналов '+pilot.channels.length+'</div>'+
    '<p class="sub">Сверяем названия и другие написания до проверки цены, размера и наличия. '+
    'Первые совпадения ищем среди последних 100 сообщений каждого канала, затем проверяем новые каждые '+
    (pilot.interval/60)+' мин. Примеры остаются в журнале. Рассылка и вызовы Codex для теста отключены.</p>'+
    '<div class="tools">'+(pilot.active?button('Приостановить тест','watchStop','btn'):
      ready?button('Запустить тест','watchStart','btn'):'')+
    (enabled?button('Проверить новые','watchPoll','link')+button('Повторить выборку','watchReplay','link'):'')+
    (!ready?'<span class="sub">Нужны подключённый Telegram, канал магазина и активный интерес.</span>':'')+'</div>'+
    '<details><summary>Проверки каналов · '+pilot.channels.length+'</summary>'+
    pilot.channels.map(row=>'<div class="row"><div class="grow">'+esc(row.shop)+' · '+esc(row.url.split('/').pop())+
       '<br><small>'+stamp(row.checked)+' · '+(row.error?esc(row.error):
         row.checked?(row.sample?'Выборка':'Новые сообщения')+' · Подписей '+row.captions+' · Новых совпадений '+row.hits:'Без данных')+
       '</small></div></div>').join('')+'</details>'+
    (pilot.delivery?'<p class="meta">Разовая отправка · '+stamp(pilot.delivery.at)+' · '+esc(pilot.delivery.status)+'</p>':'')+
    (pilot.events.length?'<h3>Примеры уведомлений</h3>'+eventHtml(pilot.events[0])+
      (pilot.events.length>1?'<details><summary>Ещё совпадений · '+(pilot.events.length-1)+'</summary>'+
        pilot.events.slice(1).map(eventHtml).join('')+'</details>':''):
      '<p class="meta">Совпадений пока нет.</p>')
  for(const mode of ['start','stop','poll','replay']){
    const btn=$('#watch'+mode[0].toUpperCase()+mode.slice(1))
    if(btn)btn.onclick=()=>action('watchpilot',{mode})
  }
}
