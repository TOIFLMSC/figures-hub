'use strict'
document.addEventListener('error',e=>{if(e.target.tagName==='IMG')e.target.hidden=true},true)
function mountConnections(){
  const c=state.config
  if(c.demo)return
  const bar=$('.shopConnections')
  bar.innerHTML='<div class="grow"><b>Telegram</b><br>'+ (c.telegram?'Сессия сохранена':c.qr?'Ожидает входа':'Нужны настройки приложения')+'</div>'+
    (!c.telegram&&c.qr?button('Войти по QR','login','btn'):'')+
    '<div class="grow"><b>Уведомления</b><br>'+(c.bot?(c.alerts?'Бот настроен':'Автоотправка выключена'):'Только журнал')+'</div>'+
    button(c.bot?'Настройки бота':'Подключить бота','bot','btn')+
    '<div class="grow"><b>ВК и сайты</b><br><a class="link" href="#jobs">'+(c.codex?'Codex включён':'Codex выключен')+'</a></div>'
  if($('#login'))$('#login').onclick=loginDialog
  $('#bot').onclick=botDialog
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
  popup('<h2 id="title">Бот уведомлений</h2><p class="meta">Токен хранится на этом компьютере. Укажите ID личного чата или @имя канала, где бот может публиковать. В личном чате сначала нажмите «Старт».</p>'+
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
      $('#botStatus').textContent=r.message
    }catch(err){if($('#botStatus'))$('#botStatus').textContent=err.message}
  }
}
