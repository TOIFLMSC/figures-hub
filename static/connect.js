'use strict'
document.addEventListener('error',e=>{if(e.target.tagName==='IMG')e.target.hidden=true},true)
function mountConnections(){
  const c=state.config
  if(c.demo)return
  const bar=$('.shopConnections')
  bar.innerHTML='<div><span><b>Telegram</b><br>'+ (c.telegram?'Сессия сохранена':c.qr?'Ожидает входа':'Нужны настройки приложения')+'</span>'+
    (!c.telegram&&c.qr?button('Войти по QR','login','btn'):'')+'</div>'+
    '<div><span><b>Уведомления</b><br>'+(c.bot?((c.botTest?.state==='Доставлено в Telegram'?'Тест доставлен':'Бот настроен')+(c.alerts?' · автоотправка':' · только журнал')):'Только журнал')+'</span>'+
    button(c.bot?'Настройки бота':'Подключить бота','bot','btn')+'</div>'+
    '<div><span><b>VK API</b><br>'+(c.vk?'Ключ сохранён':'Нужен ключ приложения')+'</span>'+
    button(c.vk?'Настройки VK':'Подключить VK','vkConnect','btn')+button('Импорт JSON','vkImport','link')+'</div>'+
    '<div><span><b>VK через браузер</b><br>'+(c.vkBrowserMonitor?.enabled?
      (Date.now()-Date.parse(c.vkBrowserMonitor.heartbeat)<180000?'Автосбор · '+c.vkBrowserMonitor.sources.length+' сообществ':'Автосбор · браузер не на связи'):c.vkBrowser?'Код подключения создан · включите автосбор в расширении':'Подключите расширение')+'</span>'+
    button('Связать расширение','vkPair','btn')+button('История VK','vkHistory','link')+'</div>'+
    '<div><span><b>Веб-поиск</b><br>'+(c.codex?'Codex включён':'Codex выключен')+'</span><a class="link" href="#jobs">Журнал →</a></div>'
  if($('#login'))$('#login').onclick=loginDialog
  $('#bot').onclick=botDialog
  $('#vkConnect').onclick=()=>{
    popup('<h2 id="title">Подключить VK API</h2><p>Создайте приложение в кабинете VK и скопируйте сервисный ключ. '+
      '<a class="link" href="https://dev.vk.ru/ru/api/access-token/service-token" target="_blank" rel="noopener noreferrer">Инструкция VK ↗</a></p>'+
      '<form id="vkForm" class="stack"><label>Сервисный ключ или токен<input type="password" required minlength="10" maxlength="512" id="vkKey" class="text" autocomplete="off"></label>'+
      '<button class="btn primary">Проверить и сохранить</button><div id="vkResult" role="status"></div></form>')
    $('#vkForm').onsubmit=async e=>{
      e.preventDefault()
      const form=e.currentTarget,btn=form.querySelector('button'),output=$('#vkResult')
      btn.disabled=true;output.textContent='Проверяем доступ к магазинам…'
      try{
        const result=await api('vk/connect',{token:$('#vkKey').value})
        $('#vkKey').value=''
        output.textContent=(result.connected?'Ключ сохранён. ':'Ключ не сохранён. ')+
          result.sources.map(v=>v.source+' · '+v.state).join('\n')
      }catch(err){output.textContent=err.message}
      finally{btn.disabled=false}
    }
  }
  $('#vkImport').onclick=()=>{
    const choices=state.shops.flatMap(shop=>shop.sources.filter(s=>s.url.startsWith('https://vk.ru/')&&!['Правила','Отзывы'].includes(s.role)&&(!c.collectionSources||c.collectionSources.includes(s.url))).map(s=>[s.url,shop.name+' · '+s.url]))
    popup('<h2 id="title">Импорт публикаций VK</h2><p>Загрузите JSON с публичными публикациями выбранного сообщества. Подходящие посты попадут в очередь, исторические уведомления не отправляются.</p>'+
      '<form id="vkImportForm" class="stack"><label>Сообщество<select id="vkSource">'+pick(Object.fromEntries(choices),'')+'</select></label>'+
      '<label>Файл JSON<input type="file" id="vkFile" accept=".json,application/json" required></label>'+
      '<button class="btn primary">Импортировать</button><p role="status"></p></form>')
    $('#vkImportForm').onsubmit=async e=>{
      e.preventDefault()
      const f=e.currentTarget,output=f.querySelector('[role=status]'),button=f.querySelector('button')
      button.disabled=true
      try{
        const file=$('#vkFile').files[0]
        if(file.size>8000000)throw Error('Разделите файл на части.')
        const records=JSON.parse(await file.text())
        if(!Array.isArray(records)||records.length>200)throw Error('Загрузите массив до 200 записей.')
        const result=await api('vk/import',{source:$('#vkSource').value,records})
        output.textContent='Публикаций '+result.posts+' · Заданий '+result.jobs+' · Отклонено '+result.rejected
      }catch(err){output.textContent=err.message}
      finally{button.disabled=false}
    }
  }
  $('#vkHistory').onclick=()=>{
    const history=c.vkHistory||{}, entries=Object.entries(history.sources||c.vkHistoryPlan||{})
    const states={waiting:'Ожидает браузер',scanning:'Собирается',visibility:'Ожидает видимости окна',boundary:'Граница периода достигнута',stalled:'Сбор неполный',removed:'Источник отключён'}
    const windowStates={waiting:'Ожидается выделенное окно',visible:'Окно видно, сбор активен',hidden:'Окно перекрыто или свёрнуто. Разместите его в свободной части экрана.',
      closed:'Окно закрыто',changed:'Окно изменено пользователем, сбор остановлен',error:'Ошибка открытия или чтения окна',completed:'Сбор завершён',stopped:'Сбор остановлен',incomplete:'Сбор неполный'}
    const coverageLabels={browser_error:'ошибка браузера или связи',unknown_card:'карточка без подтверждённой разметки',unidentified_disappeared:'неопознанная область исчезла до чтения',server_coverage_check:'сервер не подтвердил непрерывность',photo_limit:'слишком много изображений',loading_wall:'загрузка стены',loading_card:'загрузка карточки',collapsed_text:'свёрнутый текст',pending_media:'загрузка ссылки на фото',no_text:'текст не найден',media_only_pending:'публикация без подписи',lost_viewport_overlap:'разрыв перекрытия',disappeared_before_read:'карточка исчезла до чтения',no_wall_cards:'карточки не отрисованы',unstable_viewport:'область меняется',wall_not_advancing:'стена не подгружается'}
    const coverageText=v=>{
      if(!history.verified)return v.missing?'<br>Непрочитанные карточки за пакет (макс.) '+esc(v.missing):''
      const blocked=(v.coverage_blocked||[]).map(x=>coverageLabels[x.reason]||x.reason)
      return '<br>Проверенных областей: '+esc(v.verified_viewports||0)+' · Без подписи: '+esc(v.media_only||0)+(v.window?'<br>Окно: '+esc(windowStates[v.window.state]||v.window.state):'')+(v.window?.detail?'<br>'+esc(v.window.detail):'')+(blocked.length?'<br>Остановка на непрочитанной области · '+esc([...new Set(blocked)].join(', ')):'')
    }
    popup('<h2 id="title">Исторический сбор VK</h2><p>Сбор по активным интересам с их глубиной. Старые предложения попадают в библиотеку без рассылки. Автосбор свежих публикаций продолжается.</p>'+
      (history.mode==='visible'&&history.window?'<p role="status"><b>'+esc(windowStates[history.window.state]||'')+'</b></p>':'')+
      (c.vkVerifiedPending?'<p role="status">Проверенный проход ожидает подключения VK Reader 1.5.4.</p>':'')+
      (c.vkHistoryPaused?'<p class="meta">Сбор приостановлен до разбора очереди. Свежие публикации имеют приоритет.</p>':'')+
      entries.map(([source,v])=>'<div class="pair"><span><b>'+esc(source.split('/').at(-1))+'</b><br>'+esc(history.active?(c.vkHistoryPlan?.[source]?.interests||0):v.interests)+' интересов · '+(v.cutoff?'с '+esc(v.cutoff):history.policy?.stop_on_past_estimate?'до 30 просроченных релизов подряд':'вся история')+
        '<br>'+esc(v.state==='waiting'&&!c.vkHistoryReady?.includes(source)?'Ожидается первый автосбор':states[v.state]||'Ожидает запуска')+' · '+esc(v.posts||0)+' записей, '+esc(v.dated||0)+' с датой'+(v.replay_checked!=null?' · Повторно прочитано '+esc(v.replay_checked):'')+' · '+esc(v.jobs||0)+' заданий'+
        (v.oldest?'<br>Самая ранняя дата '+esc(v.oldest):'')+(v.date_hints?.length?'<br>Нераспознанные даты: '+esc(v.date_hints.join(' · ')):'')+
        (v.early_release?'<br>Подряд старых релизов: '+esc(v.early_release.confirmed)+' подтверждённых, '+esc(v.early_release.past)+' с истёкшим сроком'+(v.early_release.advisory?' · требуется сверка актуальности':''):'')+
        (v.boundary_reason==='release'?'<br>Сбор завершён по серии подтверждённых давних релизов.':v.boundary_reason==='release_estimate'?'<br>Сбор завершён по 30 подряд истёкшим срокам релиза.':'')+(v.scroll?'<br>Прокрутка '+esc(v.scroll.position)+' / '+esc(Math.max(0,v.scroll.extent-v.scroll.viewport))+' px · карточек на стене '+esc(v.scroll.rendered):'')+coverageText(v)+'</span></div>').join('')+
      '<p class="meta">Для работы нужен открытый браузер с обновлённым расширением VK Reader 1.5.4. Проверенный проход ожидает готовность карточек, сохраняет область до прокрутки и останавливается при разрыве. Записи без подписи требуют отдельной сверки. Лимиты Codex действуют и для исторических заданий.</p>'+
      button(history.active?'Остановить сбор':'Начать / продолжить в отдельном окне','historyRun','btn primary')+button('Обновить','historyRefresh','btn')+(history.verified&&history.parallel!==3?button('Проверить три окна','historyParallel','btn'):'')+(history.verified&&history.parallel===3?button('Вернуть одно окно','historySequential','btn'):'')+(!history.verified?button('Начать проверенный проход с начала','historyVerified','btn'):'')+(entries.some(([,v])=>v.state==='stalled')&&(!history.mode||history.active||history.verified)?button('Повторить неполный сбор','historyRetry','btn'):'')+'<p id="historyStatus" role="status"></p>')
    $('#historyRefresh').onclick=async()=>{
      await reload()
      $('#vkHistory').click()
    }
    for(const [id,parallel] of [['historyParallel',3],['historySequential',1]])if($('#'+id))$('#'+id).onclick=async()=>{
      $('#'+id).disabled=true
      try{await change('vk/history/verified?parallel='+parallel,{});$('#vkHistory').click();tell(parallel===3?'Разместите три окна так, чтобы каждое было видно.':'Последовательный режим включён.')}catch(error){$('#historyStatus').textContent=error.message}
    }
    if($('#historyVerified'))$('#historyVerified').onclick=async()=>{
      $('#historyVerified').disabled=true
      try{await change('vk/history/verified',{});$('#vkHistory').click();tell('Проверенный проход начат. Собранные данные сохранены.')}catch(error){$('#historyStatus').textContent=error.message}
    }
    if($('#historyRetry'))$('#historyRetry').onclick=async()=>{
      $('#historyRetry').disabled=true
      try{
        await change('vk/history/retry',{})
        $('#vkHistory').click()
        tell('Неполные стены возвращены в очередь.')
      }catch(error){$('#historyStatus').textContent=error.message}
    }
    $('#historyRun').onclick=async()=>{
      $('#historyRun').disabled=true
      try{
        await change('vk/history/'+(history.active?'stop':'visible'),{})
        $('#vkHistory').click()
        tell(history.active?'Сбор остановлен.':'Исторический сбор поставлен в очередь браузера.')
      }catch(error){$('#historyStatus').textContent=error.message}
    }
  }
  $('#vkPair').onclick=()=>{
    popup('<h2 id="title">Связать расширение VK</h2><p>В Chrome или Edge откройте список расширений, включите режим разработчика и загрузите папку <code>extensions/vk-reader</code> из Figures Hub. Создайте локальный код и вставьте его в расширение. Новый код отменит прежний.</p>'+
      '<p>После подключения откройте расширение, отметьте сообщества и нажмите «Включить автосбор». Текущий код сохраняется при обновлении расширения.</p>'+
      '<button class="btn primary" id="makePair">Создать код</button><div id="pairCode" class="stack"></div>')
    $('#makePair').onclick=async ()=>{
      const btn=$('#makePair');btn.disabled=true
      try{
        const response=await api('vk/pair',{})
        $('#pairCode').innerHTML='<label>Код подключения<input class="text" id="extensionKey" readonly></label><button class="btn" id="copyPair">Скопировать</button>'
        $('#extensionKey').value=response.token
        $('#copyPair').onclick=async()=>{
          try{await navigator.clipboard.writeText($('#extensionKey').value);tell('Код скопирован')}
          catch{$('#extensionKey').select()}
        }
      }catch(e){tell(e.message)}
      finally{btn.disabled=false}
    }
  }
}
function loginDialog(){
  popup('<h2 id="title">Вход в Telegram</h2><p class="meta">На телефоне откройте Настройки → Устройства → Подключить устройство. Наведите камеру на код и подтвердите вход в Figures Hub.</p><div id="loginBody" class="stack" role="status"></div>')
  const area=$('#loginBody')
  let id,timeout,closed=false,previous=''
  const cancel=()=>{if(id)api('telegram/cancel',{id}).catch(()=>{})}
  panel.addEventListener('close',()=>{closed=true;clearTimeout(timeout);cancel();area.replaceChildren()},{once:true})
  function retry(text){
    area.innerHTML='<p>'+esc(text)+'</p>'+button('Получить новый код','retry','btn')
    $('#retry').onclick=start
  }
  async function request(mode,extra={}){
    try{
      const r=await api('telegram/'+mode,{id,...extra})
      id=r.id
      if(closed){cancel();return}
      if(r.status==='connected'){
        id=null
        panel.close()
        await reload()
        $('#bot')?.focus()
        tell('Telegram подключён')
        return
      }
      if(['expired','error','cancelled'].includes(r.status)){id=null;retry(r.message||'Вход отменён');return}
      if(r.status==='password'){
        area.innerHTML='<p>'+esc(r.message)+'</p><form id="cloud" class="stack"><label>Облачный пароль Telegram<input class="text" type="password" maxlength="1024" required autocomplete="off"></label><button class="btn primary">Подтвердить вход</button></form>'
        const field=$('#cloud input')
        field.focus()
        $('#cloud').onsubmit=e=>{
          e.preventDefault()
          clearTimeout(timeout)
          const password=field.value
          field.value=''
          area.textContent='Проверяем пароль…'
          request('password',{password})
        }
        timeout=setTimeout(()=>{if(!closed&&$('#cloud'))request('status')},Math.max(1000,Date.parse(r.expires)-Date.now()+500))
        return
      }
      if(previous!==r.status){
        previous=r.status
        if(r.status==='qr'){
          area.innerHTML='<img class="qr" alt="Код для подключения устройства"><p class="sub">Ожидаем подтверждение на телефоне. Не пересылайте код.</p>'
          $('.qr').src=r.qr
        }else area.textContent=r.status==='connecting'?'Получаем код…':'Подтверждаем вход…'
      }
      timeout=setTimeout(()=>request('status'),1000)
    }catch(e){if(!closed){cancel();retry(e.message)}}
  }
  function start(){previous='';area.textContent='Запрашиваем код…';request('start')}
  start()
}
function botDialog(){
  const c=state.config
  popup('<h2 id="title">Бот уведомлений</h2><p class="meta">'+(c.bot?'Настройки сохранены на этом компьютере. Заполняйте поля только для замены бота или получателя.':'Укажите ID чата, числовой ID закрытого канала или @имя публичного канала. В личном чате сначала нажмите «Старт». В канале разрешите боту публикацию.')+'</p>'+
    '<form class="stack" id="botForm"><label>Токен от BotFather<input type="password" autocomplete="off" required class="text" id="botKey"></label>'+
    '<label>Получатель<input class="text" required id="recipient" autocomplete="off" placeholder="ID чата или @канал"></label>'+
    '<button class="btn primary">Сохранить без отправки</button></form><p class="meta" role="status" id="botStatus">'+esc(c.botTest?.state||'')+'</p>'+
    (c.bot&&!c.botTest?button('Отправить одно тестовое сообщение','botTest','btn full'):''))
  $('#botForm').onsubmit=async e=>{
    e.preventDefault()
    const token=$('#botKey').value.trim()
    $('#botKey').value=''
    try{
      await api('bot/save',{token,chat:$('#recipient').value.trim()})
      await reload()
      botDialog()
      $('#botStatus').textContent='Настройки сохранены. '+(state.config.botTest?.state||'')
    }catch(err){$('#botStatus').textContent=err.message}
  }
  if($('#botTest'))$('#botTest').onclick=async e=>{
    e.target.disabled=true
    try{
      const r=await api('bot/test',{})
      if($('#botStatus'))$('#botStatus').textContent=r.message
      await reload()
    }catch(err){if($('#botStatus'))$('#botStatus').textContent=err.message}
  }
}
