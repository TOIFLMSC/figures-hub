// The outer shop dialog owns focus and Escape. Keep the draft inside that dialog.
;(() => {
  const currencies = {RUB:'Рубли · RUB', CNY:'Юани · CNY', JPY:'Иены · JPY', USD:'Доллары · USD', EUR:'Евро · EUR'}
  const numeric = ['rate','fee_percent','fee_fixed','shipping_fixed','per_kg','per_kg_max',
                   'surcharge','volume_divisor','local_shipping','weight_step','minimum_weight']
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
      '<br>Доставка '+amount(t.shipping_fixed,'₽')+' + '+amount(t.per_kg,'₽/кг')+
      (t.per_kg_max!=null?' — '+amount(t.per_kg_max,'₽/кг'):'')+' · Доплата '+amount(t.surcharge,'₽')+
      (t.shipping_mode==='split'?' · По Москве '+amount(t.local_shipping,'₽'):'')+
      (t.reference_only?'<br>Только для оценки':'')+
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
      (t.per_kg!=null?' · '+esc(t.per_kg)+(t.per_kg_max!=null?'–'+esc(t.per_kg_max):'')+' ₽/кг':'')+
      (t.reference_only?' · Только для оценки':'')+
      '</small></span><span class="link">Изменить</span></button>').join('')
    return '<h3>Тарифы до Москвы</h3><p class="sub">При сохранении пересчитаем подходящие предложения. Данные из самой карточки имеют приоритет.</p>'+
      rows+(saleSources(shop).length
        ? '<button type="button" class="btn" id="addTariff">+ Добавить тариф</button>'
        : '<p class="meta">Добавьте канал или группу с товарами, чтобы настроить расчёт.</p>')
  }

  const reasons = {
    missing:'Тариф для этого источника не задан.',
    source:'У магазина есть тарифы только для других каналов.',
    currency:'Для валюты публикации нет подходящего тарифа.',
    date:'Дата публикации неизвестна или вне периода тарифа.',
    conflict:'Совпало несколько тарифов. Уточните периоды и источники в магазине.',
    reference:'У магазина есть ориентир по доставке. Проверьте, подходит ли он для этого заказа.',
    matched:'Применён тариф источника.'
  }
  const range = values => values[0]===values[1]?money(values[0]):money(values[0])+' – '+money(values[1])
  function amounts(c){
    const rows=[
      c.weight!=null && 'Расчётный вес '+Number(c.weight.toFixed(3)).toLocaleString('ru-RU')+' кг',
      c.fee!=null && 'Комиссия '+money(c.fee),
      c.linehaul && (c.split?'До склада ':'Доставка ')+range(c.linehaul),
      c.local!=null && 'По Москве '+money(c.local),
      c.shipping && (c.split || !c.linehaul) && 'Вся доставка '+range(c.shipping),
      c.scale_minimum!=null && 'Ориентир магазина за перевозку от '+money(c.scale_minimum)
      ,c.physical_shipping && 'По физическому весу '+range(c.physical_shipping)+'; объём и доплаты могут увеличить сумму',
      c.analog_shipping && 'По массе коробок аналогов '+range(c.analog_shipping)+'; фактическая упаковка и объём могут отличаться'
    ].filter(Boolean)
    return (rows.length?'<p>'+esc(rows.join(' · '))+'</p>':'')+
      (c.total?'<strong>Ориентир до Москвы · '+esc(range(c.total))+'</strong>':
        (c.known_minimum?'<strong>Ориентир от '+money(c.known_minimum)+' · при применимости маршрута</strong>':'')+
        '<p>Осталось уточнить '+esc(c.missing.join(', '))+'.</p>')
  }
  window.tariffBreakdown = d => {
    const c=d.costs
    if(!c || !d.price)return ''
    const rule=c.rule
    const needShipping=!c.shipping
    const input=(key,label,min=0,max=1000000000)=>'<label>'+label+
      '<input type="number" inputmode="decimal" step="any" name="'+key+'" min="'+min+'" max="'+max+'"></label>'
    const controls=[]
    if(d.currency!=='RUB' && c.rate==null)controls.push(input('rate','₽ за 1 '+esc(d.currency),0.00000001,100000))
    if(c.fee==null)controls.push(input('fee','Вся комиссия, ₽'))
    const byWeight=rule && (rule.per_kg_max || rule.per_kg)
    if(needShipping && byWeight && !c.linehaul){
      if(!d.weight_kg)controls.push(input('weight_kg','С упаковкой, кг',0.00001,10000))
      if(!d.volume_weight_kg){
        controls.push(input('volume_weight_kg','Объёмный вес, кг',0.00001,10000))
        if(!d.dimensions_cm){
          for(const [i,name] of ['Длина','Ширина','Высота'].entries()){
            controls.push(input('dim'+i,name+' коробки, см',0.00001,10000))
          }
        }
        if(!rule.volume_divisor)controls.push(input('volume_divisor','Делитель, см³/кг',1))
      }
      if(rule.surcharge==null)controls.push(input('surcharge','Доплата, ₽'))
    }
    if(needShipping && (!rule || !byWeight && !c.linehaul)){
      controls.push(input('linehaul','До склада, ₽'))
    }
    if(needShipping && (rule?.local_shipping==null && (!rule || rule.shipping_mode==='split' || !byWeight && !c.linehaul))){
      controls.push(input('local_shipping','По Москве, ₽'))
    }
    const reference=c.state==='reference'
    const rate=rule?.per_kg!=null?esc(rule.per_kg)+(rule.per_kg_max!=null?'–'+esc(rule.per_kg_max):'')+' ₽/кг':''
    const summary=c.total && c.total[0]!==c.total[1]?'Ориентир · '+range(c.total):
      reference && rate?'Ориентир · '+rate:d.total!=null?'Из чего сложился итог':'Оценить стоимость до Москвы'
    return '<details class="costDetails"><summary>'+summary+'</summary>'+
      (d.reference_fx?'<p>Ориентир курса ЦБ на '+esc(d.reference_fx.date)+' · '+money(d.reference_fx.rate)+' за единицу. Курс продавца уточняется.</p>':'')+
      (c.state==='missing' && d.total!=null?'':'<p>'+esc(reasons[c.state])+'</p>')+
      (rule?'<p>'+esc(rule.source.slice(8))+(rate?' · '+rate:'')+'<br>'+esc(rule.evidence)+'</p>':'')+
      amounts(c)+((controls.length||reference)?
        '<form class="costEstimate" data-lot-id="'+esc(d.lot)+'">'+
        (reference?'<label><input name="use_reference" type="checkbox" required> Этот ориентир подходит для моего заказа</label>':'')+
        '<small>Для примерного расчёта. Ноль означает, что расхода нет. Значения не сохраняются.</small>'+
        (byWeight && needShipping && !c.linehaul?'<small>Берём больший вес. Вместо объёмного веса можно указать размеры коробки и делитель перевозчика.</small>':'')+
        '<div class="two">'+controls.join('')+'</div><button class="btn">Посчитать</button>'+
        '<div role="status" aria-live="polite"></div></form>':'')+'</details>'
  }
  document.addEventListener('input',event=>{
    const form=event.target.closest('.costEstimate')
    if(form){
      form.querySelector('[role=status]').textContent=''
      form.dataset.changed='1'
    }
  })
  document.addEventListener('submit',async event=>{
    const form=event.target
    if(!form.matches('.costEstimate'))return
    event.preventDefault()
    const output=form.querySelector('[role=status]')
    const values={lot:form.dataset.lotId}
    for(const [k,v] of new FormData(form)){
      if(v==='')continue
      if(k==='use_reference')values[k]=true
      else if(k.startsWith('dim')){
        if(!values.dimensions_cm)values.dimensions_cm=[]
        values.dimensions_cm.push(Number(v))
      }else values[k]=Number(v)
    }
    if(values.dimensions_cm && values.dimensions_cm.length!==3){
      output.textContent='Укажите все три размера упаковки.'
      return
    }
    const button=form.querySelector('button')
    delete form.dataset.changed
    button.disabled=true
    try{
      const result=await api('estimate',values)
      if(!form.dataset.changed)output.innerHTML=amounts(result)
    }catch(err){
      if(!form.dataset.changed)output.textContent=err.message
    }finally{
      button.disabled=false
    }
  })

  window.renderShopRules = shop => '<section class="shopRules">'+history(shop)+
    '<div id="shopTariffs">'+overview(shop)+'</div></section>'

  window.parcelEditor=d=>{
    const field=(name,title,value)=>'<label>'+title+'<input type="number" name="'+name+'" min=".001" max="10000" step="any" value="'+esc(value)+'"></label>'
    const p=d.parcel_reference
    const examples=d.parcel_examples||[]
    return '<details class="parcelDetails"><summary>Параметры упаковки</summary>'+
      (p?'<p>По данным другого продавца того же JAN · '+esc(p.weight_kg)+' кг, '+esc(p.dimensions_cm.join(' × '))+' см. '+esc(p.note)+' <a class="link" href="'+esc(p.source)+'" target="_blank" rel="noopener noreferrer">Источник ↗</a></p>':'')+
      (examples.length?'<details><summary>Примеры коробок того же производителя и масштаба</summary>'+
      examples.map(x=>'<p>'+esc(x.name)+' · '+esc(x.weight_kg)+' кг · '+esc(x.dimensions_cm.join(' × '))+
       ' см <a class="link" target="_blank" rel="noopener noreferrer" href="'+esc(x.source)+'">↗</a></p>').join('')+
       '<small>Это коробки других моделей, внешняя упаковка может отличаться.</small></details>':'')+
      (d.parcel_evidence?'<p>'+esc(d.parcel_evidence)+'</p>':'')+
      '<form class="parcelSave stack" data-parcel-lot="'+esc(d.lot)+'"><div class="two">'+
      field('weight_kg','Вес с упаковкой, кг',d.weight_kg)+field('volume_weight_kg','Объёмный вес, кг',d.volume_weight_kg)+
      ['Длина','Ширина','Высота'].map((n,i)=>field('dim'+i,n+' коробки, см',d.dimensions_cm?.[i])).join('')+
      '</div><label>Источник параметров<textarea class="text" name="evidence" required maxlength="1000" rows="2">'+esc(d.parcel_evidence)+'</textarea></label>'+
      '<button class="btn">Сохранить и пересчитать</button><div role="status"></div></form></details>'
  }
  document.addEventListener('submit',async e=>{
    const form=e.target
    if(!form.matches('.parcelSave'))return
    e.preventDefault()
    const raw=new FormData(form),payload={lot:form.dataset.parcelLot,evidence:raw.get('evidence')}
    for(const k of ['weight_kg','volume_weight_kg'])if(raw.get(k)!=='')payload[k]=Number(raw.get(k))
    const sizes=['dim0','dim1','dim2'].map(k=>raw.get(k))
    if(sizes.some(v=>v!==''))payload.dimensions_cm=sizes.map(Number)
    if(sizes.some(v=>v!=='')&&sizes.some(v=>v==='')){
      form.querySelector('[role=status]').textContent='Укажите все три размера.';return
    }
    const btn=form.querySelector('button');btn.disabled=true
    try{await change('parcel',payload);tell('Параметры сохранены, стоимость пересчитана')}
    catch(err){form.querySelector('[role=status]').textContent=err.message}
    finally{btn.disabled=false}
  })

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
      '<label>Тип заказа<select name="order_status">'+pick({any:'Любой',preorder:'Предзаказ',stock:'В наличии',order:'Под заказ'},t.order_status||'any')+'</select></label>'+
      '<div class="two">'+calendar('valid_from','Действует с')+calendar('valid_until','По включительно')+'</div>'+
      '<small>Оставьте даты пустыми для бессрочного тарифа. Если задан период, нужна дата публикации.</small>'+
      '<fieldset><legend>Комиссия</legend><div class="two">'+number('fee_percent','Процент от цены, %',0,1000)+
      number('fee_fixed','Фиксированная часть, ₽')+'</div>'+
      '<label class="choice"><input name="fee_included" type="checkbox" '+(t.fee_included?'checked':'')+'>Комиссия уже включена в цену</label></fieldset>'+
      '<fieldset><legend>Доставка до Москвы</legend><label>Участки перевозки<select name="shipping_mode">'+
      pick({combined:'Одна сумма до получателя',split:'До склада и отдельно по Москве'},t.shipping_mode||'combined')+
      '</select></label><div class="two">'+number('shipping_fixed','Базовая сумма, ₽')+
      number('surcharge','Доплата, ₽')+number('per_kg','Ставка, ₽/кг')+
      number('per_kg_max','До, ₽/кг · для диапазона')+
      number('volume_divisor','Делитель, см³/кг',1)+number('local_shipping','По Москве, ₽')+'</div></fieldset>'+
      '<label>Расчётный вес<select name="weight_mode">'+pick({max:'Больший из двух',physical:'Фактический',volumetric:'Объёмный'},t.weight_mode||'max')+'</select></label>'+
      '<div class="two">'+number('weight_step','Округление вверх, кг',0.00001,1000)+number('minimum_weight','Минимальный вес, кг',0,10000)+'</div>'+
      '<label>Ориентиры доставки по масштабу<textarea class="text" name="scale_minimums" rows="2" placeholder="1/6=4700">'+
      esc(Object.entries(t.scale_minimums||{}).map(([k,v])=>k+'='+v).join('\n'))+'</textarea></label>'+
      '<small>Укажите обе части комиссии, базовую сумму, доплату и ставку за кг. Если доставка по Москве считается отдельно, укажите и её. Ноль означает отсутствие расхода, пустое поле — неизвестную сумму.</small>'+
      '<small>При оплате за килограмм берём больший из двух весов посылки. Для расчёта объёмного веса по габаритам нужен делитель перевозчика.</small>'+
      '<label class="choice"><input name="reference_only" type="checkbox" '+(t.reference_only?'checked':'')+'>Только для оценки в карточке</label>'+
      '<small>Ориентир по масштабу отображается отдельно. Полный диапазон участвует в сравнении по верхней границе.</small>'+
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
      (!a.order_status||a.order_status==='any'||!b.order_status||b.order_status==='any'||a.order_status===b.order_status)&&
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
      function setMode(){
        const local=field('local_shipping')
        local.disabled=field('shipping_mode').value!=='split'
        local.parentElement.hidden=local.disabled
      }
      field('shipping_mode').onchange=setMode
      setMode()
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
        draft.shipping_mode=field('shipping_mode').value
        draft.order_status=field('order_status').value
        draft.weight_mode=field('weight_mode').value
        draft.scale_minimums={}
        for(const line of field('scale_minimums').value.split(/\r?\n/).filter(v=>v.trim())){
          const m=line.trim().match(/^(1\/[1-9]\d*)\s*=\s*(\d+(?:[.,]\d+)?)$/)
          if(!m)return showError('Укажите масштаб и цену в формате 1/6=4700')
          draft.scale_minimums[m[1]]=Number(m[2].replace(',','.'))
        }
        draft.reference_only=field('reference_only').checked
        draft.fee_included=field('fee_included').checked
        if(draft.shipping_mode!=='split')draft.local_shipping=null
        if(draft.per_kg_max!=null && (draft.per_kg==null || draft.per_kg>draft.per_kg_max)){
          return showError('Укажите ставку и верхнюю границу в порядке возрастания.')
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
