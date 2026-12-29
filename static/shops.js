// При добавлении магазина в API уходят только подтверждённые адреса и их роли.
function shopsPage() {
  const roles = ['Все данные', 'Наличие', 'Предзаказы', 'Правила', 'Отзывы', 'Все товары']
  const networks = ['Telegram', 'ВКонтакте', 'Сайт магазина']
  const config = state.config

  function source(raw, network) {
    let value = raw.trim()
    if (network === 0 && value.startsWith('@')) value = 't.me/' + value.slice(1)
    if (!/^https?:\/\//i.test(value)) value = 'https://' + value
    if (/[\s\\]/.test(value) || value.includes('..')) throw Error()
    const u = new URL(value)
    const host = u.hostname.replace(/^(www|m)\./, '')
    const path = u.pathname.replace(/^\/|\/$/g, '').toLowerCase()
    if (u.port || u.username || u.password) throw Error()
    if (network === 0) {
      if (!['t.me', 'telegram.me'].includes(host)) throw Error()
      const match = path.match(/^(?:s\/)?([a-z][a-z0-9_]{2,31})(?:\/([1-9]\d*))?$/)
      if (!match || /^(share|joinchat|proxy|login|addstickers|socks|iv|contact|addlist)$/.test(match[1])) throw Error()
      return {url: 'https://t.me/' + match[1] + (match[2] ? '/' + match[2] : ''),
              kind: match[2] ? 'Публикация' : 'Канал'}
    }
    if(network===2){
      if(u.protocol!=='https:'||path||u.search||u.hash||!/[a-z0-9]\.[a-z]{2,}$/i.test(u.hostname)||
         ['vk.ru','vk.com','t.me','telegram.me'].includes(host))throw Error()
      return {url:'https://'+u.hostname,kind:'Сайт'}
    }
    if (!['vk.com', 'vk.ru'].includes(host)) throw Error()
    // Ссылки на стену и обсуждения иногда приходят в параметре w.
    const item = u.searchParams.get('w') || u.searchParams.get('z') || ''
    const target = item.match(/^(?:wall|topic|album|product)-?\d+_\d+(?=\/|$)/i)?.[0].toLowerCase() || path
    if (target.length > 236 || !/^[a-z0-9_][a-z0-9_.-]*$/.test(target) ||
        /^(login|im|away\.php|feed|id\d+|join|settings)$/.test(target)) throw Error()
    const kind = /^topic-?\d+_\d+/.test(target) ? 'Обсуждение'
      : /^wall-?\d+_/.test(target) ? 'Запись'
      : /^(market|product)/.test(target) ? 'Товары'
      : /^album/.test(target) ? 'Альбом' : 'Сообщество'
    return {url: 'https://vk.ru/' + target, kind}
  }

  const platform = url => /^https:\/\/t\.me\//i.test(url) ? 0 : /^https:\/\/vk\.ru\//i.test(url)?1:2
  const counts = sources => networks.map((name, i) =>
    name + ' — ' + sources.filter(s => platform(s.url) === i).length).join(' · ')
  function evidence(url) {
    try {
      const u = new URL(url)
      if (u.protocol !== 'https:' || u.username || u.password) throw Error()
      return '<a target="_blank" class="link" rel="noopener noreferrer" href="' + esc(u.href) + '">' +
        esc(u.host + u.pathname) + ' ↗</a>'
    } catch {
      return '<small>Ссылка на источник недоступна</small>'
    }
  }
  function show(content) {
    popup(content, true)
    panel.className = 'shopPanel'
  }
  async function submit(form, path, payload) {
    const error = form.querySelector('[role="alert"]')
    error.textContent = ''
    const controls = form.querySelectorAll('button,select')
    controls.forEach(control => { control.disabled = true })
    try {
      await change(path, payload)
    } catch (err) {
      error.textContent = err.message || 'Не удалось выполнить запрос. Попробуйте ещё раз.'
    } finally {
      controls.forEach(control => { control.disabled = false })
    }
  }

  function edit(shop = {id: 0, name: '', sources: []}) {
    const inputs = networks.map((label, i) => {
      const addresses = shop.sources.filter(s => platform(s.url) === i).map(s => s.url).join('\n')
      const hint = i===2?'https://example.org':i ? 'vk.ru/shop_name&#10;vk.ru/topic-12345_67890' : '@channel_name&#10;t.me/second_channel'
      return '<label>' + label + '<textarea id="net' + i + '" rows="4" spellcheck="false" placeholder="' +
        hint + '">' + esc(addresses) + '</textarea></label>'
    }).join('')
    show('<h2 id="title">' + (shop.id ? 'Изменить магазин' : 'Добавить магазин') + '</h2>' +
      '<form class="shopform" id="storeForm"><label>Название магазина' +
      '<input class="text" id="storeName" required maxlength="100" placeholder="Название для каталога"></label>' +
      '<fieldset><legend>Ссылки магазина</legend><p class="sub">Вставьте по одной ссылке на строку. Достаточно одной площадки.</p>' +
      '<div class="networks">' + inputs + '</div></fieldset>' +
      '<small>Подойдут публичные адреса каналов, групп и обсуждений. Не вставляйте ключи доступа или приглашения.</small>' +
      '<p id="storeError" class="red" role="alert"></p>' +
      '<button class="btn primary">Разобрать ссылки →</button></form>')
    const name = $('#storeName')
    name.value = shop.name
    name.focus()
    $('#storeForm').onsubmit = event => {
      event.preventDefault()
      const sources = new Map(), errors = []
      let duplicates = 0
      if (!name.value.trim()) errors.push('Укажите название магазина.')
      networks.forEach((label, i) => {
        $('#net' + i).value.split(/\r?\n/).forEach((row, n) => {
          if (!row.trim()) return
          try {
            const s = source(row, i)
            if (sources.has(s.url)) { duplicates++; return }
            const prior = shop.sources.find(v => v.url === s.url)
            s.role = prior?.role || (s.kind === 'Товары' ? 'Все товары' : 'Все данные')
            sources.set(s.url, s)
          } catch {
            errors.push(label + ', строка ' + (n + 1) + ' — проверьте публичный адрес.')
          }
        })
      })
      if (!errors.length && !sources.size) errors.push('Добавьте хотя бы одну ссылку.')
      if (sources.size > 50) errors.push('Для одного магазина можно добавить до 50 источников.')
      if (errors.length) {
        $('#storeError').textContent = errors.join(' ')
        return
      }
      review({id: shop.id, name: name.value.trim(), sources: [...sources.values()]}, duplicates)
    }
  }

  function review(shop, duplicates) {
    const entries = shop.sources.map((s, i) =>
      '<label class="row"><span class="grow"><b>' + esc(s.url.slice(8)) + '</b><br><small>' +
      networks[platform(s.url)] + ' · ' + s.kind + '</small></span><select id="role' + i + '">' +
      options(roles, roles.indexOf(s.role)) + '</select></label>').join('')
    show('<h2 id="title">' + esc(shop.name) + '</h2><p class="meta">' + counts(shop.sources) +
      (duplicates ? ' · Повторов убрано — ' + duplicates : '') + '</p>' +
      '<form id="reviewLinks"><p class="inset">При исследовании проверим правила, отзывы и примеры цен. ' +
      'Фигурки в библиотеку не добавятся. Для источников с разными типами публикаций оставьте «Все данные».</p>' +
      entries + '<p class="meta">Проверен только формат адресов. ' +
      (config.codex ? 'Сводка появится после исследования.' : 'Codex выключен. После подключения можно повторить исследование.') +
      '</p><p class="red" role="alert"></p><div class="line actions">' +
      '<button type="button" class="link" id="backLinks">← Изменить ссылки</button>' +
      '<button class="btn primary">' + (config.codex ? 'Сохранить и исследовать' : 'Сохранить магазин') + '</button></div></form>')
    function readForm() {
      const sources = shop.sources.map((s, i) => ({url: s.url, role: roles[$('#role' + i).selectedIndex]}))
      return {id: shop.id, name: shop.name, sources}
    }
    $('#backLinks').onclick = () => edit(readForm())
    $('#reviewLinks').onsubmit = event => {
      event.preventDefault()
      submit(event.currentTarget, 'shops', readForm())
    }
  }

  function report(shop) {
    const active = config.collectionSources
    const sources = shop.sources.map(s => '<div class="row"><div class="grow">' +
      evidence(s.url) + '<br><small>' + networks[platform(s.url)] + '</small></div><strong>' +
      esc(active && !active.includes(s.url) ? 'Сбор отключён' : s.role) + '</strong></div>').join('')
    const rules = (shop.rules || []).map(r => '<li>' + esc(r.text) + '<br>' + evidence(r.url) + '</li>').join('')
    const gaps = (shop.gaps || []).map(g => '<li>' + esc(g) + '</li>').join('')
    show('<h2 id="title">' + esc(shop.name) + '</h2><section class="shopResult">' +
      '<h3>Источники</h3>' + sources + '<h3>Исследование магазина</h3><p>' +
      esc(shop.summary || 'Сводки пока нет. Проверьте настройки сбора и состояние задания.') + '</p>' +
      (rules ? '<h3>Условия и подтверждения</h3><ul>' + rules + '</ul>' : '') +
      (gaps ? '<h3 class="red">Что уточнить</h3><ul>' + gaps + '</ul>' : '') +
      '</section>'+renderShopRules(shop)+'<form id="shopActions"><p role="alert" class="red"></p><div class="line actions">' +
      '<button type="button" class="btn" id="editShop">Изменить источники</button>' +
      '<button class="btn primary">Повторить исследование</button></div></form>')
    $('#editShop').onclick = () => edit(shop)
    bindShopRules(shop)
    $('#shopActions').onsubmit = event => {
      event.preventDefault()
      submit(event.currentTarget, 'research', {id: shop.id})
    }
  }

  const shops = state.shops
  const rows = shops.map((shop, i) => {
    const gaps = shop.gaps?.length
    const result = shop.summary ? 'Условия · '+shop.rules.length : 'Сводки пока нет'
    return '<button class="row" data-shop="' + i + '"><span class="grow"><strong>' + esc(shop.name) +
      '</strong><br><small>' + counts(shop.sources.filter(s=>!config.collectionSources||config.collectionSources.includes(s.url))) + '</small>'+(shop.purchase_note?'<p class="purchase">'+esc(shop.purchase_note)+'</p>':'')+'</span><span class="shopState">' +
      result + ' →'+(gaps?'<br><small>Требует уточнения · '+gaps+'</small>':'')+'</span></button>'
  }).join('')
  app.innerHTML = '<section class="box stores"><div class="line"><h1>Магазины</h1>' +
    '<button class="btn primary" id="addShop">+ Добавить магазин</button></div>' +
    '<p class="sub">Условия покупки и доставки до Москвы по каждому источнику.</p>' +
    '<div class="shopConnections"><span>Telegram · ' + (config.telegram ? 'сессия настроена' : 'нет сессии') +
    '</span><span>Codex · ' + (config.codex ? 'включён' : 'выключен') +
    '</span><span>ВК · ' + (config.codex ? 'проверка через Codex' : 'нужен Codex') + '</span></div>' +
    (rows || '<div class="inset"><h3>Начните с одного магазина</h3>' +
      '<p>Соберите каналы Telegram, группу ВК и обсуждения в одной карточке. ' +
      'Сначала исследуем условия. Товары ищем только по вашим интересам или разовому запросу.</p></div>') +
    '</section>'
  mountConnections()
  $('#addShop').onclick = () => edit()
  app.querySelectorAll('[data-shop]').forEach(el => { el.onclick = () => report(shops[el.dataset.shop]) })
}

