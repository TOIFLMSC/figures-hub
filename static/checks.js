'use strict'
const interestKinds={'Персонаж':'Персонажи','Тайтл':'Тайтлы','Игра':'Игры','Стиль':'Стили','Категория':'Категории','Производитель':'Производители','Тема':'Темы','NSFW':'NSFW'}
function interestOptions(){
  return Object.entries(interestKinds).map(([kind,label])=>{
    const rows=state.interests.filter(q=>q.kind===kind).sort((a,b)=>a.query.localeCompare(b.query,'ru'))
    if(!rows.length)return ''
    return '<optgroup label="'+label+'">'+rows.map(q=>'<option value="'+q.id+'" '+(interest===q.id?'selected':'')+'>'+esc(q.query)+'</option>').join('')+'</optgroup>'
  }).join('')
}
function interestArt(q){
  const offer=state.library.filter(g=>g.matches.includes(q.id)).flatMap(g=>g.offers)
    .find(d=>d.photo_scope!=='shared'&&(d.photos?.length||d.cover!=null||d.image))
  const image=q.portrait||offer?.photos?.[0]||(offer?.cover!=null?'/cover/'+offer.cover:offer?.image)
  const extra=(q.kind==='Персонаж'||q.focus)?' portrait':''
  const focus=q.focus?' style="left:50%;top:50%;height:auto;max-width:none;width:'+q.focus.zoom*100+'%;transform:translate(-'+Number(q.focus.x)+'%,-'+Number(q.focus.y)+'%)"':''
  return '<span class="interest-art'+extra+'" aria-hidden="true">'+esc(q.query.slice(0,1))+
    (image?'<img alt="" referrerpolicy="no-referrer" loading="lazy"'+focus+' '+photoAttribute(image)+'>':'')+'</span>'
}
const checkLabels={pending:'В очереди',blocked:'Нет доступа',untried:'Не проверяли',empty:'Совпадений нет',review:'Нужна сверка',partial:'Проверено частично',found:'Найдено',saved:'Есть запись'}
function coverageRows(g){
  if(!window.figuresHub)return g?.coverage||[]
  const checked=new Map((g?.coverage||[]).map(row=>[row.url,row]))
  return Object.entries(state.config.coverageSources).map(([url,shop])=>({url,shop,state:'untried',...checked.get(url)}))
}
function coverageDetails(g){
  if(!g||demo)return ''
  const coverage=coverageRows(g)
  if(!coverage.length)return ''
  const checked=coverage.filter(v=>['empty','review','partial','found'].includes(v.state)).length
  return '<details class="coverage"><summary>Проверено источников · '+checked+' из '+coverage.length+'</summary>'+
    coverage.map(row=>'<div class="check-row"><a class="link" href="'+esc(row.url)+'" target="_blank" rel="noopener noreferrer">'+
      esc(row.shop+' · '+(row.url.includes('t.me/')?'@'+row.url.split('/')[3]:row.url.includes('vk.ru/')?'ВК':'Сайт'))+' ↗</a> <strong>'+esc(checkLabels[row.state])+'</strong>'+
      '<small>'+esc([row.checked?stamp(row.checked):'',row.known?'В карточке · '+row.known:'',row.detail].filter(Boolean).join(' · '))+'</small>'+
      (row.links||[]).map((link,i)=>'<a class="link" href="'+esc(link)+'" target="_blank" rel="noopener noreferrer">Сверить пост '+(i+1)+' ↗</a>').join(' ')+'</div>').join('')+
    (g.favorite&&!g.queued?button('Проверить Telegram повторно','compare','btn full'):'')+'</details>'
}
function coverageSummary(){
  const fav=state.library.filter(g=>g.favorite)
  if(!fav.length||demo)return ''
  const rows=new Map()
  for(const group of fav)for(const row of coverageRows(group)){
    if(!rows.has(row.url))rows.set(row.url,{shop:row.shop,done:0,known:0,review:0,blocked:0})
    const value=rows.get(row.url)
    if(['found','empty','review','partial'].includes(row.state))value.done++
    if(row.state==='review')value.review++
    if(row.state==='blocked')value.blocked++
    if(row.known)value.known++
    if(row.checked && (!value.at||row.checked>value.at))value.at=row.checked
  }
  return '<details class="coverage"><summary>Проверки избранного · '+fav.length+' моделей</summary>'+
    [...rows].map(([url,v])=>'<div class="check-row"><strong>'+esc(v.shop+' · '+(url.includes('t.me/')?'@'+url.split('/')[3]:url.includes('vk.ru/')?'ВК':'Сайт'))+'</strong><small>'+
      esc([stamp(v.at),'Проверено '+v.done+' из '+fav.length,'Сохранено '+v.known,v.review?'На сверке '+v.review:'',v.blocked?'Без доступа '+v.blocked:''].filter(Boolean).join(' · '))+'</small></div>').join('')+'</details>'
}
