// The outer shop dialog owns focus and Escape. Keep the draft inside that dialog.
;(() => {
  const currencies = {RUB:'Рубли · RUB', CNY:'Юани · CNY', JPY:'Иены · JPY', USD:'Доллары · USD', EUR:'Евро · EUR'}
  const numeric = ['rate','fee_percent','fee_fixed','shipping_fixed','per_kg','surcharge','volume_divisor']
  const saleSources = shop => shop.sources.filter(s => !['Правила','Отзывы'].includes(s.role))
  const date = day => day.split('-').reverse().join('.')
  const term = t => [t.valid_from && 'с '+date(t.valid_from), t.valid_until && 'по '+date(t.valid_until)]
    .filter(Boolean).join(' ') || 'Без ограничения по дате'

  function evidence(url) {
    try {
      const u = new URL(url)
      if (u.protocol === 'https:' && !u.username && !u.password) {
        return '<a class="link" target="_blank" rel="noopener noreferrer" href="'+esc(u.href)+'">'+
          esc(u.host+u.pathname)+' ↗</a>'
      }
    } catch { /* Keep the archived text visible even if its URL is missing. */ }
    return '<small>Нет ссылки на источник</small>'
  }

  function previousTerms(t) {
    const amount = (value, unit) => value == null ? 'неизвестно' : esc(value)+' '+unit
    return '<p class="oldTariff"><strong>'+esc(t.currency)+' · '+esc(t.source.slice(8))+'</strong><br>'+
      esc(term(t))+'<br>Курс '+amount(t.rate,'₽')+' · Комиссия '+amount(t.fee_percent,'%')+' + '+amount(t.fee_fixed,'₽')+
      '<br>Доставка '+amount(t.shipping_fixed,'₽')+' + '+amount(t.per_kg,'₽/кг')+' · Доплата '+amount(t.surcharge,'₽')+
      (t.volume_divisor != null?'<br>Делитель '+amount(t.volume_divisor,'см³/кг'):'')+
      '<br><small>'+esc(t.evidence)+'</small></p>'
  }

  function history(shop) {
    const entries = (state.reports || []).filter(r => r.shop === shop.id)
    if (!entries.length) return ''
    return '<details id="ruleHistory"><summary>История условий · '+entries.length+'</summary>'+
      entries.map(r => '<details><summary>'+esc(stamp(r.checked))+' · Правил '+(r.rules || []).length+
        ' · Тарифов '+(r.tariffs || []).length+'</summary>'+
        '<p>'+esc(r.summary)+'</p><ul>'+(r.rules || []).map(rule => '<li>'+esc(rule.text)+'<br>'+
          evidence(rule.url)+'</li>').join('')+'</ul>'+
        (r.tariffs || []).map(previousTerms).join('')+
        (r.sources || []).map(s => '<div>'+evidence(s.url)+' · '+esc(s.role)+'</div>').join('')+
        issues(r.gaps)+'</details>').join('')+'</details>'
  }

  function overview(shop) {
    const rows = (shop.tariffs || []).map((t,i) =>
      '<button type="button" class="tariffRow" data-edit-tariff="'+i+'"><span><strong>'+
      esc(t.currency)+' · '+esc(t.source.slice(8))+'</strong><small>'+esc(term(t))+
      (t.rate != null && t.currency !== 'RUB' ? ' · Курс '+esc(t.rate)+' ₽' : '')+
      '</small></span><span class="link">Изменить</span></button>').join('')
    return '<h3>Тарифы до Москвы</h3><p class="sub">При сохранении пересчитаем подходящие предложения. Данные из самой карточки имеют приоритет.</p>'+
      rows+(saleSources(shop).length
        ? '<button type="button" class="btn" id="addTariff">+ Добавить тариф</button>'
        : '<p class="meta">Добавьте канал или группу с товарами, чтобы настроить расчёт.</p>')
  }

  window.renderShopRules = shop => '<section class="shopRules">'+history(shop)+
    '<div id="shopTariffs">'+overview(shop)+'</div></section>'

  function editor(shop, t, editing) {
    const number = (key, label, min=0, max=1000000000) =>
      '<label>'+label+'<input type="number" inputmode="decimal" step="any" name="'+key+
      '" min="'+min+'" max="'+max+'" value="'+esc(t[key])+'" placeholder="Неизвестно"></label>'
    const calendar = (key, label) => '<label>'+label+'<input type="date" class="text" name="'+key+
      '" value="'+esc(t[key])+'"></label>'
    const sources = saleSources(shop)
    const options = sources.map(s => '<option value="'+esc(s.url)+'" '+(t.source===s.url?'selected':'')+'>'+
      esc(s.url.slice(8))+' · '+esc(s.role)+'</option>').join('')
    return '<form id="tariffForm"><h3>'+(editing?'Изменить тариф':'Новый тариф')+'</h3>'+
      '<label>Источник предложения<select name="source" required><option value="">Выберите канал или группу</option>'+
      options+'</select></label>'+
      '<div class="two"><label>Валюта<select name="currency">'+pick(currencies,t.currency || 'RUB')+'</select></label>'+
      number('rate','Курс, ₽ за единицу',0.00000001,100000)+'</div>'+
      '<div class="two">'+calendar('valid_from','Действует с')+calendar('valid_until','По включительно')+'</div>'+
      '<small>Оставьте даты пустыми для бессрочного тарифа. Если задан период, нужна дата публикации.</small>'+
      '<fieldset><legend>Комиссия</legend><div class="two">'+number('fee_percent','Процент от цены, %',0,1000)+
      number('fee_fixed','Фиксированная часть, ₽')+'</div></fieldset>'+
      '<fieldset><legend>Доставка до Москвы</legend><div class="two">'+number('shipping_fixed','Базовая сумма, ₽')+
      number('surcharge','Доплата, ₽')+number('per_kg','Ставка, ₽/кг')+
      number('volume_divisor','Делитель, см³/кг',1)+'</div></fieldset>'+
      '<small>Заполняйте обе части комиссии и все три суммы доставки. Ноль означает, что расхода нет. Пустое поле оставит сумму неизвестной.</small>'+
      '<small>При оплате за килограмм берём больший из двух весов посылки. Для расчёта объёмного веса по габаритам нужен делитель перевозчика.</small>'+
      '<label>Основание расчёта<textarea class="text" required maxlength="1000" rows="2" name="evidence" placeholder="Ссылка или описание условий магазина">'+esc(t.evidence)+'</textarea></label>'+
      '<p class="red" role="alert" tabindex="-1"></p><div class="tariffActions">'+
      '<button type="button" class="link" id="cancelTariff">Отмена</button>'+
      '<button type="submit" class="btn primary">Сохранить тариф</button></div>'+
      (editing?'<button type="button" class="link red" id="deleteTariff">Удалить тариф</button>'+
      '<div id="confirmTariff" hidden><p>Удалить этот тариф для '+esc(t.source.slice(8))+'?</p>'+
      '<div class="tariffActions"><button type="button" class="link" id="keepTariff">Оставить</button>'+
      '<button type="button" class="btn red" id="confirmTariffDelete">Подтвердить удаление</button></div></div>':'')+'</form>'
  }

  function overlaps(a,b) {
    return a.source === b.source && a.currency === b.currency &&
      (!a.valid_from || !b.valid_until || a.valid_from <= b.valid_until) &&
      (!b.valid_from || !a.valid_until || b.valid_from <= a.valid_until)
  }

  window.bindShopRules = shop => {
    const area = panel.querySelector('#shopTariffs')
    const actions = panel.querySelector('#shopActions')
    const saved = shop.tariffs || []
    function edit(index) {
      const editing = index >= 0
      const original = editing ? saved[index] : {}
      area.innerHTML = editor(shop, original, editing)
      if (actions) actions.hidden = true
      const form = area.querySelector('#tariffForm')
      const field = key => form.elements.namedItem(key)
      const error = form.querySelector('[role=alert]')
      const showError = message => {
        error.textContent = message
        error.focus()
      }
      function setCurrency() {
        const rate = field('rate')
        rate.disabled = field('currency').value === 'RUB'
        rate.value = rate.disabled ? 1 : original.currency === field('currency').value ? original.rate ?? '' : ''
      }
      field('currency').onchange = setCurrency
      setCurrency()
      if (!editing && saleSources(shop).length===1) field('source').selectedIndex=1
      field('source').focus()
      area.scrollIntoView({block:'start'})
      form.querySelector('#cancelTariff').onclick = () => {
        area.innerHTML = overview(shop)
        if (actions) actions.hidden = false
        bind()
        area.querySelector(editing?'[data-edit-tariff="'+index+'"]':'#addTariff').focus()
      }

      async function save(tariffs) {
        error.textContent = ''
        const controls = Array.from(form.elements).filter(el => !el.disabled)
        controls.forEach(el => { el.disabled=true })
        try {
          await change('tariffs',{id:shop.id,tariffs})
          tell('Тарифы сохранены')
        } catch (err) {
          showError(err.message || 'Сохранить тарифы не удалось.')
        } finally {
          controls.forEach(el => { el.disabled=false })
        }
      }
      form.onsubmit = event => {
        event.preventDefault()
        const draft = {}
        for (const key of ['source','currency','evidence','valid_from','valid_until']) {
          draft[key]=field(key).value.trim() || null
        }
        for (const key of numeric) {
          draft[key]=field(key).value==='' ? null : field(key).valueAsNumber
        }
        if (!draft.evidence) return showError('Укажите ссылку или описание условий магазина.')
        if (draft.valid_from && draft.valid_until && draft.valid_from > draft.valid_until) {
          return showError('Дата окончания раньше даты начала тарифа.')
        }
        if (saved.some((t,i) => i!==index && overlaps(t,draft))) {
          return showError('На эти даты уже есть тариф для выбранного источника и валюты. Измените период или существующий тариф.')
        }
        const next = saved.slice()
        next[editing?index:next.length]=draft
        save(next)
      }
      if (editing) {
        const remove = form.querySelector('#deleteTariff')
        const confirm = form.querySelector('#confirmTariff')
        const keep = form.querySelector('#keepTariff')
        remove.onclick = () => {
          remove.hidden = true
          confirm.hidden = false
          keep.focus()
        }
        keep.onclick = () => {
          confirm.hidden = true
          remove.hidden = false
          remove.focus()
        }
        form.querySelector('#confirmTariffDelete').onclick = () => save(saved.filter((_,i)=>i!==index))
      }
    }
    function bind() {
      const add = area.querySelector('#addTariff')
      if (add) add.onclick = () => edit(-1)
      area.querySelectorAll('[data-edit-tariff]').forEach(el => {
        el.onclick = () => edit(Number(el.dataset.editTariff))
      })
    }
    bind()
  }
})()
