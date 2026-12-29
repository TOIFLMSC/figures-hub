/* Content collection only from rendered top-level wall cards in the current page. */
(() => {
  'use strict'
  const wallId=value=>{
    const m=String(value||'').match(/(?:wall|post)?(-[1-9]\d*)_([1-9]\d*)$/)
    return m?{owner:Number(m[1]),id:Number(m[2])}:null
  }
  const sameId=(a,b)=>a&&b&&a.owner===b.owner&&a.id===b.id
  const directId=node=>wallId(node.getAttribute('data-post-id'))||wallId(node.getAttribute('data-postid'))||wallId(node.id)
  const visible=node=>!!(node&&node.getClientRects().length&&getComputedStyle(node).visibility!=='hidden')
  const cardSelector='article,[role="article"],[data-testid="post"],[data-testid="wall-post"],[data-testid="wall_post"],div[data-post-id],section[data-post-id],div[data-postid],[id^="post-"],.post,._post,.feed_row,[data-task-click="wall_post_click"]'
  const semanticSelector='article,[role="article"],[data-testid="post"],[data-testid="wall-post"],[data-testid="wall_post"],.post,._post,.feed_row'
  const textSelector='.wall_post_text,[data-testid="post-text"],[data-testid="post_text"],[class*="vkitPostText__text"],[class*="PostText__content"]'
  const fallbackText='[class*="PostText"],[class*="postText"]'
  const mediaSelector='a[href*="photo"] img,[data-testid*="photo"] img,[class*="PostAttachment"] img,[class*="vkitFeedItem__content"] img,.wall_post_cont img'
  const dateSelector='a.post_link,[data-testid*="post-date"],[data-testid*="post_date"],[data-testid*="post_header_date"],[class*="PostDate"],[class*="PostHeader"] a'
  const controls='button,[role="button"],a,.wall_post_more,[class*="PostTextMore"],[class*="showMore"]'
  const more=node=>/^(показать полностью|читать далее|читать полностью|show more)(?:\s*(?:…|\.{3}))?$/i.test(String(node.innerText||'').trim())

  function permalink(a){
    try{
      const url=new URL(a.getAttribute('href')||'',location.href)
      if(!['https://vk.ru','https://vk.com'].includes(url.origin))return null
      return wallId(url.pathname.replace(/^\//,''))||wallId(url.searchParams.get('w'))||wallId(url.searchParams.get('z'))
    }catch{return null}
  }
  function wallMatches(source,owner=''){
    const page=new URL(location.href),selected=new URL(source)
    const path=page.pathname.replace(/\/$/,'').toLowerCase()
    return ['https://vk.ru','https://vk.com'].includes(page.origin)&&
      (path===selected.pathname.replace(/\/$/,'').toLowerCase()||(/^-[1-9]\d*$/.test(owner)&&path==='/wall'+owner))
  }
  function closedWall(){
    return [...document.querySelectorAll('header,[data-testid*="group-header"],[data-testid*="community-header"],.page_top')]
      .filter(visible).some(v=>/(?:закрытая|частная)\s+группа|(?:закрытое|частное)\s+сообщество|private community|closed group/i.test(v.innerText))
  }
  function wrapper(root){
    const children=[...root.children].filter(v=>v.matches('div,section')&&!v.matches('[role="article"]')&&directId(v))
    return children.length===1?children[0]:null
  }
  function markerIdentity(root){
    const ids=new Map()
    for(const n of root.querySelectorAll('[data-post-id],[data-postid],[id^="post-"]')){
      const nested=n.closest(semanticSelector)
      if(nested&&nested!==root&&root.contains(nested))continue
      const id=directId(n)
      if(id)ids.set(id.owner+'_'+id.id,id)
    }
    return ids.size===1?[...ids.values()][0]:null
  }
  const identityOf=root=>directId(root)||(wrapper(root)&&directId(wrapper(root)))||markerIdentity(root)
  // Modern VK renders article > [data-post-id]. Both wrappers may describe
  // the same post; only a distinct post identity forms a nested boundary.
  function own(root,selector,id){
    return [...root.querySelectorAll(selector)].filter(node=>{
      for(let p=node;p&&p!==root;p=p.parentElement){
        const nested=directId(p)
        if(nested&&!sameId(nested,id))return false
        if(p.matches(cardSelector)&&!nested){
          if(!sameId(identityOf(p),id))return false
        }
      }
      return true
    })
  }
  function candidateCards(){
    const roots=[...document.querySelectorAll(cardSelector)].filter(visible)
    const candidates=new Map()
    const rejected=[]
    for(const root of roots){
      if(root.matches('a,img,button')||rejected.some(v=>v.contains(root))||[...candidates.values()].some(v=>v.root.contains(root)))continue
      const parent=root.parentElement?.closest(semanticSelector)
      if(parent&&[...parent.querySelectorAll(textSelector)].some(v=>visible(v)&&v.closest(cardSelector)===parent&&!root.contains(v)))continue
      const child=wrapper(root),childId=child&&directId(child)
      const links=[...root.querySelectorAll(dateSelector+',a[href*="wall-"]:has(time)')]
          .filter(v=>v.closest(cardSelector)===root&&visible(v)).map(permalink).filter(Boolean)
      const explicit=directId(root),link=links[0]
      if((link&&links.some(v=>!sameId(v,link)))||
         (explicit&&link&&!sameId(explicit,link))||
         (childId&&(explicit||link)&&!sameId(childId,explicit||link))){
        rejected.push(root);continue
      }
      const semantic=root.matches(semanticSelector)
      const id=explicit||link||childId||(semantic?markerIdentity(root):null)
      if(!id)continue
      if(own(root,dateSelector+',a[href*="wall-"]:has(time)',id).filter(v=>visible(v)&&!commentArea(root,v))
        .map(permalink).filter(Boolean).some(v=>!sameId(v,id))){
        rejected.push(root);continue
      }
      if(!explicit&&!link&&child&&[...root.querySelectorAll(textSelector)].some(v=>visible(v)&&v.closest(cardSelector)===root&&!child.contains(v))){
        rejected.push(root);continue
      }
      const key=id.owner+'_'+id.id
      if(!candidates.has(key))candidates.set(key,{root,id})
    }
    return {roots,cards:[...candidates.values()],rejected}
  }
  const commentSelector='[class*="Comment"],[data-testid*="comment"],[class*="Reply"],[data-testid*="reply"]'
  const chromeSelector='header,footer,nav,[role="toolbar"],[role="menu"],[class*="ContextMenu"],[class*="PostHeader"],[class*="PostFooter"],[class*="Avatar"],[class*="Author"],[class*="PostActions"],'+commentSelector
  function commentArea(root,node){
    const parent=node.closest(commentSelector)
    return parent&&root.contains(parent)
  }
  function bodyElement(root,element){
    const excluded=element.closest(chromeSelector)
    return !excluded||!root.contains(excluded)
  }
  function textNode(root,id){
    const valid=v=>visible(v)&&bodyElement(root,v)&&!v.matches('a,button,[role="button"]')&&!more(v)&&
      ![...v.querySelectorAll(cardSelector)].some(n=>!sameId(identityOf(n),id))
    const known=own(root,textSelector,id).find(valid)||own(root,fallbackText,id).find(valid)
    if(known)return known
    // VK's current SPA may use unlabelled typography components. Find a
    // substantial visible body inside the verified post, excluding headers,
    // action menus and comments. Never infer identity from that text.
    return own(root,'div,p,span,section',id).filter(v=>{
      if(!valid(v)||!bodyElement(root,v)||v.querySelector(chromeSelector))return false
      return String(v.innerText||'').trim().length>=40
    }).sort((a,b)=>String(b.innerText||'').length-String(a.innerText||'').length)[0]
  }
  function postMedia(root,id){
    const known=own(root,mediaSelector,id)
    const images=own(root,'img',id).filter(v=>{
      const rect=v.getBoundingClientRect()
      return bodyElement(root,v)&&rect.width>=90&&rect.height>=90&&photoUrl(v.currentSrc||v.src)
    })
    return [...new Set([...known,...images])].filter(v=>visible(v)&&bodyElement(root,v))
  }
  function textControls(root,id,node){
    return own(root,controls,id).filter(control=>visible(control)&&bodyElement(root,control)&&more(control)&&
      (node.contains(control)||control.previousElementSibling===node||control.parentElement===node.parentElement||
        control.matches('.wall_post_more,[class*="PostTextMore"],[class*="showMore"]')))
  }
  // VK may render the wall inside a scrollable SPA container. Choose an
  // ancestor shared by verified wall cards rather than an arbitrary scroller.
  function wallScroller(cards){
    const counts=new Map()
    for(const {root} of cards){
      for(let node=root.parentElement;node&&node!==document.documentElement;node=node.parentElement){
        if(node===document.scrollingElement||!node.clientHeight||node.scrollHeight<=node.clientHeight+1)continue
        if(/^(auto|scroll|overlay)$/.test(getComputedStyle(node).overflowY))
          counts.set(node,(counts.get(node)||0)+1)
      }
    }
    return [...counts].sort((a,b)=>b[1]-a[1])[0]?.[0]||document.scrollingElement
  }
  function historyMetrics(cards){
    const target=wallScroller(cards)
    return {position:Math.round(target.scrollTop),extent:Math.round(target.scrollHeight),
      viewport:Math.round(target.clientHeight),target:target===document.scrollingElement?'document':'element',
      rendered:cards.length,page:/^\/wall-[1-9]\d*\/?$/.test(location.pathname)?'wall':'profile',visibility:document.visibilityState==='visible'?'visible':'hidden'}
  }
  function historyStatus(source,owner=''){
    if(!wallMatches(source,owner)||closedWall()||location.search||location.hash)return {error:'Стена недоступна.'}
    const cards=candidateCards().cards.filter(v=>!owner||String(v.id.owner)===owner)
    return historyMetrics(cards)
  }
  const usable=scroll=>scroll.visibility==='visible'&&scroll.viewport>=120
  function historyStep(source,owner='',visibleOnly=false,fraction=.8){
    if(!wallMatches(source,owner)||closedWall()||location.search||location.hash)return {error:'Стена недоступна.'}
    const cards=candidateCards().cards.filter(v=>!owner||String(v.id.owner)===owner)
    const target=wallScroller(cards)
    if(visibleOnly&&!usable(historyMetrics(cards)))return {...historyMetrics(cards),paused:true}
    target.scrollBy({top:Math.max(20,target.clientHeight*Math.max(.2,Math.min(.8,fraction))),behavior:'instant'})
    return historyMetrics(cards)
  }
  function historySeek(source,owner,position){
    if(!wallMatches(source,owner)||closedWall()||location.search||location.hash)return {error:'Стена недоступна.'}
    const cards=candidateCards().cards.filter(v=>!owner||String(v.id.owner)===owner)
    const target=wallScroller(cards)
    if(!usable(historyMetrics(cards)))return {...historyMetrics(cards),paused:true}
    target.scrollTo({top:Math.max(0,position),behavior:'instant'})
    return historyMetrics(cards)
  }
  function inViewport(root,target){
    const r=root.getBoundingClientRect(),top=target===document.scrollingElement?0:target.getBoundingClientRect().top
    const height=target===document.scrollingElement?innerHeight:target.clientHeight
    return r.bottom>top+1&&r.top<top+height-1&&r.width>0&&r.height>0
  }
  function nearViewport(root,target){
    const r=root.getBoundingClientRect()
    if(!target||target===document.scrollingElement)return r.bottom>=-innerHeight&&r.top<=innerHeight*2
    const viewport=target.getBoundingClientRect(),height=target.clientHeight
    return r.bottom>=viewport.top-height&&r.top<=viewport.bottom+height
  }
  function expand(source,history=false,owner='',visibleOnly=false){
    if(!wallMatches(source,history?owner:'')||closedWall()||location.search||location.hash)return 0
    let count=0
    const cards=candidateCards().cards.filter(v=>!history||!owner||String(v.id.owner)===owner)
    const target=history?wallScroller(cards):null
    if(visibleOnly&&!usable(historyMetrics(cards)))return 0
    for(const {root,id} of cards){
      if(history&&!nearViewport(root,target))continue
      if(root.querySelector('a[href*="ads.vk"],[data-testid="ad-label"]'))continue
      const node=textNode(root,id)
      if(!node)continue
      for(const control of textControls(root,id,node)){
        const anchor=control.closest('a[href]')
        if(control.closest('form')||anchor&&!['','#','javascript:void(0)','javascript:void(0);'].includes(anchor.getAttribute('href')||''))continue
        control.click()
        if(++count>=20)return count
        break
      }
      for(const img of postMedia(root,id).slice(0,20)){
        if(!img.complete&&img.loading==='lazy')img.loading='eager'
      }
    }
    return count
  }
  function advance(source){
    if(!wallMatches(source)||closedWall()||location.search||location.hash)return false
    const card=candidateCards().cards.find(v=>v.root.getBoundingClientRect().top>innerHeight)
    if(card)card.root.scrollIntoView({block:'center',behavior:'instant'})
    else window.scrollBy({top:Math.min(900,innerHeight*.85),behavior:'instant'})
    return true
  }
  function cleanDateLabel(value){
    return String(value||'').trim().replace(/[\u00a0\u202f]/g,' ').replace(/[\u200b\u200e\u200f]/g,'').replace(/\s+/g,' ').toLowerCase()
      .replace(/^(?:дата публикации|опубликовано|published)\s*:?\s*/i,'')
      .replace(/\s*(?:\(\s*(?:ред\.?|изменено|отредактировано)\s*\)|[·•,]\s*(?:ред\.?|изменено|отредактировано))$/i,'')
  }
  function labelDate(value){
    const text=cleanDateLabel(value)
    if(!text||text.length>90)return ''
    const now=new Date()
    const relative=text.match(/^(\d{1,3})\s+(сек(?:\.|унд(?:а|ы)?)?|мин(?:\.|ут(?:а|ы|у)?)?|ч(?:\.|ас(?:а|ов)?)?)\s+назад$/i)
    if(relative){
      const unit=relative[2].startsWith('ч')?3600000:relative[2].startsWith('мин')?60000:1000
      return new Date(+now-(Number(relative[1])+1)*unit).toISOString()
    }
    if(/^(только что|минуту назад|час назад)$/.test(text)){
      return new Date(+now-(text==='час назад'?7200000:60000)).toISOString()
    }
    const time='(?:\\s*(?:[,·•]|в)?\\s*(?:в\\s*)?([01]?\\d|2[0-3]):([0-5]\\d))?'
    const day=text.match(new RegExp('^(сегодня|вчера|позавчера)'+time+'$','i'))
    const relativeDay=text.match(/^(\d{1,3})\s+(день|дня|дней|д\.?|сутки|суток|неделю|недели|недель|нед\.?|н\.?)\s+назад$/)
    const weekdays=['воскресенье','понедельник','вторник','среду','четверг','пятницу','субботу']
    const weekday=text.match(new RegExp('^(?:в(?:о)?\\s+)?('+weekdays.join('|')+'|среда|пятница|суббота)'+time+'$','i'))
    if(day||relativeDay||weekday){
      const d=new Date(now)
      let offset=day?['сегодня','вчера','позавчера'].indexOf(day[1]):relativeDay?Number(relativeDay[1])*(relativeDay[2].startsWith('н')?7:1):0
      if(weekday){
        const name=({среда:'среду',пятница:'пятницу',суббота:'субботу'})[weekday[1]]||weekday[1]
        offset=(now.getDay()-weekdays.indexOf(name)+7)%7||7
      }
      d.setDate(d.getDate()-offset)
      const timed=day||weekday
      d.setHours(Number(timed?.[2]||0),Number(timed?.[3]||0),0,0)
      return +d<=+now?d.toISOString():''
    }
    const months=['янв','фев','мар','апр','ма','июн','июл','авг','сен','окт','ноя','дек']
    const named=text.match(new RegExp('^(\\d{1,2})\\s+(янв(?:аря)?|фев(?:раля)?|мар(?:та)?|апр(?:еля)?|май|мая|июн(?:я)?|июл(?:я)?|авг(?:уста)?|сен(?:т(?:ября)?)?|окт(?:ября)?|ноя(?:бря)?|дек(?:абря)?)\\.?\\s*(?:(\\d{4})(?:\\s*г\\.?)?)?'+time+'$','i'))
    const numeric=text.match(new RegExp('^(\\d{1,2})\\.(\\d{1,2})(?:\\.(\\d{4}))?'+time+'$'))
    if(!named&&!numeric)return ''
    const match=named||numeric
    const month=named?months.findIndex(m=>match[2].startsWith(m)):Number(match[2])-1
    const date=Number(match[1]),year=Number(match[3]||now.getFullYear())
    if(month<0||month>11||date<1||date>31)return ''
    let d=new Date(year,month,date,Number(match[4]||0),Number(match[5]||0))
    if(!match[3]&&+d>+now)d=new Date(year-1,month,date,Number(match[4]||0),Number(match[5]||0))
    return d.getMonth()===month&&d.getDate()===date&&+d<=+now?d.toISOString():''
  }
  const timestampSelector='time[datetime],[data-time],[data-timestamp],[data-post-time]'
  const dateLabelsSelector=dateSelector+',.rel_date,[data-testid*="date" i],[data-testid*="timestamp" i],[class*="PostTime"],[class*="PostDate"],time'
  const dateAttributes=['title','aria-label','data-tooltip','data-title','data-original-title']
  function dateCandidates(root,id){
    const body=textNode(root,id)
    const outsideBody=v=>!commentArea(root,v)&&!v.closest('[class*="Attachment"],[class*="Player"],[data-testid*="video" i],[data-testid*="photo" i]')&&(!body||(!body.contains(v)&&!v.contains(body)))
    const outside=v=>visible(v)&&outsideBody(v)
    const owned=own(root,'a[href],'+dateLabelsSelector+','+timestampSelector,id)
    // A hidden full-date tooltip linked to this exact post is still useful.
    // Other hidden labels and foreign/reposted post dates are excluded.
    const strong=owned.filter(v=>outsideBody(v)&&(sameId(permalink(v),id)||visible(v)&&v.matches(dateLabelsSelector)))
    const fallback=()=>own(root,'span,div,p,time,button,[role="button"],a,[title],[aria-label],[data-tooltip]',id).filter(outside)
    return {strong,fallback,timestamps:[root,...owned.filter(v=>v.matches(timestampSelector)&&
      (outside(v)||strong.some(n=>n===v||n.contains(v))))]}
  }
  function labelValues(node){
    return [...dateAttributes.map(a=>node.getAttribute(a)),node.innerText].filter(Boolean)
  }
  function dateOf(root,id){
    const {strong,fallback,timestamps}=dateCandidates(root,id)
    for(const node of timestamps){
      for(const attr of ['datetime','data-time','data-timestamp','data-post-time']){
        const value=node.getAttribute(attr)||''
        if(!value)continue
        const d=/^\d{10}$/.test(value)?new Date(Number(value)*1000):/^\d{13}$/.test(value)?new Date(Number(value)):
          /^\d{4}-\d{2}-\d{2}(?:T\d{2}:\d{2}.*)?$/.test(value)?new Date(value):null
        if(d&&Number.isFinite(+d)&&d.getUTCFullYear()>=2006&&+d<=Date.now()+60000)return d.toISOString()
      }
    }
    let relativeDate=''
    for(const label of strong){
      const values=labelValues(label)
      if(sameId(permalink(label),id))values.push(label.textContent,...[...label.querySelectorAll('span,time')].flatMap(labelValues))
      for(const value of values){
        const parsed=labelDate(value)
        if(!parsed)continue
        const relative=/назад$|^только что|^сегодня|^вчера|^позавчера|^(?:в(?:о)?\s+)?(?:понедельник|вторник|сред[ау]|четверг|пятниц[ау]|суббот[ау]|воскресенье)/i.test(cleanDateLabel(value))
        if(!relative)return parsed
        relativeDate ||= parsed
      }
    }
    if(relativeDate)return relativeDate
    // Unlabelled SPA typography: prefer unambiguous calendar days. A tooltip
    // and its visible date can differ in precision but must refer to one day.
    const dates=new Map()
    for(const node of fallback()){
      for(const value of labelValues(node)){
        const parsed=labelDate(value)
        if(parsed)dates.set(new Date(parsed).toLocaleDateString('sv-SE',{timeZone:'Europe/Moscow'}),parsed)
      }
    }
    return dates.size===1?[...dates.values()][0]:''
  }
  function photoUrl(link){
    try{
      const p=new URL(link)
      if(p.protocol==='https:'&&['userapi.com','vkuserphoto.ru','vkusercontent.com','vk.com'].some(h=>p.hostname.endsWith('.'+h)))return p.href
    }catch{}
    return ''
  }
  function dateHint(root,id){
    const {strong,fallback,timestamps}=dateCandidates(root,id)
    const found=new Set()
    for(const node of [...strong,...timestamps,...fallback()].filter(v=>v!==root)){
      for(const v of labelValues(node)){
        const value=cleanDateLabel(v)
        if(value.length<=90&&/^(?:\d{1,3}\s+(?:янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек|мин|час|сек|день|дня|дней|д\.?|сут|нед|н\.?)|сегодня|вчера|позавчера|только что|минуту назад|час назад|(?:в(?:о)?\s+)?(?:понедельник|вторник|сред[ау]|четверг|пятниц[ау]|суббот[ау]|воскресенье)|\d{1,2}\.\d{1,2})/i.test(value))
          found.add(value)
        if(found.size>=3)return [...found]
      }
    }
    if(found.size)return [...found]
    // A short diagnostic from the rendered header only. This is evidence
    // for the date parser, never a date inferred from the offer body.
    const body=textNode(root,id),start=root.getBoundingClientRect().top,
      end=body&&body!==root?body.getBoundingClientRect().top:start+140
    const raw=[]
    for(const node of [root,...root.querySelectorAll('a[href],span,button,time,[title],[aria-label],[data-testid],[data-time],[data-timestamp]')]){
      const label=node.getAttribute('data-testid')||[...node.classList].filter(v=>/date|time|header/i.test(v)).slice(0,1).join('.')
      const values=[node.textContent,node.getAttribute('title'),node.getAttribute('aria-label'),node.getAttribute('datetime'),node.getAttribute('data-time'),node.getAttribute('data-timestamp')]
        .map(v=>String(v||'').trim().replace(/\s+/g,' ')).filter(v=>v&&v.length<=60)
      const direct=sameId(permalink(node),id)
      const isDate=/date|time/i.test(label)||node.matches('time,[data-time],[data-timestamp]')
      const dateValues=values.filter(v=>/\d{1,2}\s*(?:янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек)|\d{1,2}[:.]\d{2}|вчера|сегодня|назад/i.test(v))
      if(direct||isDate||dateValues.length){
        const short=[...new Set(direct||isDate?values:dateValues)].join(' / ').slice(0,50)
        raw.push({score:(direct?5:0)+(isDate?4:0)+(dateValues.length?3:0),value:((body?.contains(node)?'BODY ':'OUT ')+node.tagName+' '+label+' '+short).slice(0,90)})
      }
    }
    if(raw.length)return [...new Set(raw.sort((a,b)=>b.score-a.score).map(v=>v.value))].slice(0,3)
    const headerNodes=[...root.querySelectorAll('a,span,time,button,[title],[aria-label],[data-testid]')]
      .filter(v=>visible(v)&&!commentArea(root,v)&&v.getBoundingClientRect().top<Math.min(start+160,end+8)&&
        (!body||!body.contains(v))&&!v.closest('[class*="Attachment"],[class*="Player"]'))
    const diagnostics=[]
    for(const node of headerNodes){
      const values=[node.getAttribute('title'),node.getAttribute('aria-label'),node.getAttribute('datetime'),node.textContent,node.innerText]
        .map(v=>String(v||'').trim().replace(/\s+/g,' ')).filter(v=>v&&v.length<=80)
      if(!values.length)continue
      const short=[...new Set(values)].join(' / ').slice(0,65)
      const klass=[...node.classList].filter(v=>/date|time|header/i.test(v)).slice(0,1).join('.')
      const score=(/\d|сегодня|вчера|назад|yesterday|today/i.test(short)?3:0)+(klass?2:0)
      diagnostics.push({score,value:(node.tagName+(klass?'.'+klass:'')+' '+short).slice(0,90)})
    }
    return [...new Set(diagnostics.sort((a,b)=>b.score-a.score).map(v=>v.value))].slice(0,3)
  }
  function diagnostics(roots,cards,stats){
    // Only structural counters and UI component names; no page text, IDs,
    // credentials, media URLs or private information are included.
    const names=new Map()
    for(const node of document.querySelectorAll('[data-testid],[class*="Post"],[class*="post"],[class*="Feed"],[class*="feed"],[class*="wall"]')){
      if(!visible(node))continue
      const candidates=[node.getAttribute('data-testid'),...node.classList]
      for(const name of candidates){
        if(name&&/^[a-zA-Z0-9_-]{3,52}$/.test(name)&&/post|feed|wall|attach/i.test(name)&&!/\d{4,}/.test(name))
          names.set(name,(names.get(name)||0)+1)
      }
    }
    const hints=[...names].sort((a,b)=>b[1]-a[1]).slice(0,4).map(([k,v])=>k+'='+v).join(', ')
    const root=cards[0]?.root
    const label=node=>node.tagName+'.'+[...node.classList].filter(x=>/^[a-zA-Z_-][a-zA-Z0-9_-]{2,48}$/.test(x)&&!/\d{4,}/.test(x)).slice(0,2).join('.')
    const shape=root?label(root)+' ('+String(root.innerText||'').length+') '+[...root.querySelectorAll('p,div,span')]
      .filter(v=>visible(v)&&String(v.innerText||'').length>=40)
      .sort((a,b)=>String(b.innerText||'').length-String(a.innerText||'').length)
      .slice(0,3).map(label).join(', '):hints
    return 'Контейнеры '+roots.length+'; ID '+stats.ids+'; без текста '+stats.noText+'; свёрнуто '+stats.collapsed+'; фото '+stats.lazy+'; '+shape
  }
  function collect(source,history=false,owner='',visibleOnly=false,strict=false){
    if(!wallMatches(source,history?owner:''))return {error:'Откройте выбранное сообщество VK.'}
    if(closedWall())return {error:'Закрытое сообщество пропущено.'}
    const slug=new URL(source).pathname.replace(/\/$/,'').toLowerCase()
    const {roots,cards:foundCards,rejected}=candidateCards()
    if(!history&&new Set(foundCards.filter(v=>!v.root.querySelector('[data-testid="ad-label"]')).map(v=>v.id.owner)).size>1)
      return {error:'На странице обнаружены записи разных стен.'}
    const cards=foundCards.filter(v=>!history||!owner||String(v.id.owner)===owner)
    if(visibleOnly&&!usable(historyMetrics(cards)))return {records:[],candidateIds:[],scroll:historyMetrics(cards),paused:true}
    const records=[],stats={ids:cards.length,noText:0,collapsed:0,lazy:0,other:0}
    const dateHints=new Set()
    const target=history?wallScroller(cards):null
    const selected=history?cards.filter(v=>strict?inViewport(v.root,target):nearViewport(v.root,target)):cards
    const blockers=[],mediaOnly=[],coreIds=[],geometry={},excluded=[]
    const blockerGeometry=root=>{const r=root.getBoundingClientRect(),top=target===document.scrollingElement?0:target.getBoundingClientRect().top;return {top:Math.round(r.top-top),bottom:Math.round(r.bottom-top)}}
    const isAd=root=>Boolean(root.querySelector('a[href*="ads.vk"],[data-testid="ad-label"]'))
    const skeleton='[aria-busy="true"],[data-testid*="skeleton" i],[class*="Skeleton" i]'
    if(strict){
      const recognised=cards.map(v=>v.root),column=cards[0]?.root.getBoundingClientRect()
      const publisher=root=>{
        const top=root.getBoundingClientRect().top
        const match=[...root.querySelectorAll('a[href]')].map(a=>({a,text:String(a.innerText||a.textContent||'').trim()}))
          .find(({a,text})=>visible(a)&&a.getBoundingClientRect().top<top+145&&text.length>=2&&text.length<=120&&
            !permalink(a)&&!/^(верифицировано|подтвержд[её]нный бизнес|действия)$/i.test(text))
        if(!match)return {text:'',link:''}
        let link=''
        try{
          const u=new URL(match.a.href,location.href)
          if(['https:','http:'].includes(u.protocol)&&u.pathname!=='/')
            link=([ 'vk.ru','vk.com' ].includes(u.hostname)?'vk.ru':u.hostname)+u.pathname.replace(/\/$/,'').toLowerCase()
        }catch{}
        return {text:match.text.toLowerCase(),link}
      }
      const shopPublishers=recognised.map(publisher)
      const publishers=new Set(shopPublishers.map(v=>v.text).filter(Boolean))
      const publisherLinks=new Set(shopPublishers.map(v=>v.link).filter(Boolean))
      for(const root of [...new Set([...rejected,...roots.filter(v=>v.matches(semanticSelector))])]){
        if(!inViewport(root,target)||isAd(root)||recognised.some(v=>v===root||v.contains(root)||root.contains(v)))continue
        const id=directId(root)
        if(id&&String(id.owner)!==owner)continue
        const r=root.getBoundingClientRect()
        const aligned=column&&Math.min(r.right,column.right)-Math.max(r.left,column.left)>=Math.min(r.width,column.width)*.5&&r.height>=45
        const explicitPost=root.matches('[data-testid="post"],[data-testid="wall-post"],[data-testid="wall_post"],.post,._post,.feed_row')
        const hasPostEvidence=Boolean(explicitPost||id||rejected.includes(root)||root.matches(skeleton)||root.querySelector(textSelector+','+dateSelector+','+skeleton))
        // The generic article role is also used by VK outside its actual feed.
        // An unidentified slot in the wall's row structure still blocks progress.
        const sameRow=recognised.some(v=>v.parentElement===root.parentElement||
          v.parentElement?.parentElement===root.parentElement?.parentElement&&
          v.parentElement?.parentElement!==document.body)
        const composer=!hasPostEvidence&&Boolean(root.querySelector('textarea,[contenteditable="true"],[role="textbox"]'))
        const cardText=String(root.innerText||'').replace(/\s+/g,' ')
        const links=[...root.querySelectorAll('a[href]')].map(permalink).filter(Boolean),wallLinks=links.length
        const wallOwners=[...new Set(links.map(v=>v.owner))]
        const authorInfo=publisher(root),author=authorInfo.text
        const businessVideo=!hasPostEvidence&&!wallLinks&&/Подтвержд[её]нный бизнес/i.test(cardText)&&
          /(?:Воспроизвести|Приостановить)/i.test(cardText)&&/(?:Включить|Выключить) звук/i.test(cardText)&&/Выбор реакции/i.test(cardText)
        // A foreign verified publisher with its own profile link is also
        // a recommendation when VK omits the wall permalink entirely.
        const foreignIdentity=wallOwners.length>0||Boolean(authorInfo.link&&publisherLinks.size>0&&!publisherLinks.has(authorInfo.link))
        const foreignVerified=!hasPostEvidence&&sameRow&&aligned&&foreignIdentity&&wallOwners.every(v=>String(v)!==owner)&&
          author&&publishers.size>0&&!publishers.has(author)&&cardText.toLowerCase().startsWith(author)&&
          /(?:Верифицировано|Подтвержд[её]нный бизнес)\s*·\s*Действия/i.test(cardText)
        if(businessVideo||foreignVerified){
          const key=(foreignVerified?author+' '+(wallOwners.length?wallOwners.join(','):authorInfo.link):cardText.split(/Подтвержд[её]нный бизнес/i)[0]).trim().slice(0,120)
          // Keep the existing wire reason for verified non-wall anchors;
          // kind records whether the insertion is a video or foreign card.
          if(key){excluded.push({reason:'business_video_promo',kind:foreignVerified?'foreign_verified_card':'business_video',key,...blockerGeometry(root)});continue}
        }
        if(hasPostEvidence||aligned&&sameRow&&!composer){
          const describe=node=>node?{tag:node.tagName,classes:[...node.classList].filter(v=>/^[a-zA-Z_-][a-zA-Z0-9_-]{1,70}$/.test(v)).slice(0,4),testId:(node.getAttribute('data-testid')||'').replace(/[^a-zA-Z_-]/g,'').slice(0,60)}:null
          blockers.push({reason:'unknown_card',...blockerGeometry(root),shape:describe(root),parent:describe(root.parentElement),sameRow,hasPostEvidence,
            children:[...root.children].slice(0,5).map(describe),textLength:String(root.innerText||'').length,
            wallLinks,wallOwners,publisher:author,publisherMatches:publishers.has(author),publisherLink:authorInfo.link,publisherLinkMatches:publisherLinks.has(authorInfo.link),images:root.querySelectorAll('img').length,
            preview:String(root.innerText||'').trim().replace(/\s+/g,' ').slice(0,180)})
        }
      }
      // A loading row can precede the appearance of its article wrapper.
      if(column){
        const scope=target===document.scrollingElement?document:target
        for(const node of scope.querySelectorAll(skeleton)){
          const r=node.getBoundingClientRect()
          if(r.height>=80&&r.width>=Math.min(120,column.width*.4)&&r.right>column.left&&r.left<column.right&&inViewport(node,target)&&!recognised.some(v=>v.contains(node))){blockers.push({reason:'loading_wall',...blockerGeometry(node)});break}
        }
      }
    }
    for(const {root,id} of selected){
      if(isAd(root)){stats.other++;continue}
      const url='https://vk.ru/wall'+id.owner+'_'+id.id
      if(strict){
        coreIds.push(url)
        const rect=root.getBoundingClientRect(),top=target===document.scrollingElement?0:target.getBoundingClientRect().top
        geometry[url]=[Math.round(rect.top-top),Math.round(rect.bottom-top)]
      }
      const node=textNode(root,id)
      const text=String(node?.innerText||'').trim()
      if(!strict&&!text||text.length>60000){stats.noText++;if(strict)blockers.push({url,reason:'no_text'});continue}
      if(node&&textControls(root,id,node).length){stats.collapsed++;if(strict)blockers.push({url,reason:'collapsed_text'});continue}
      const media=postMedia(root,id)
      const sources=img=>[img.currentSrc,img.getAttribute('src'),img.getAttribute('data-src'),img.getAttribute('data-original')].map(photoUrl).find(Boolean)||''
      if(strict&&(root.matches(skeleton)||[...root.querySelectorAll(skeleton)].some(v=>visible(v)&&bodyElement(root,v)))){stats.lazy++;blockers.push({url,reason:'loading_card'});continue}
      // Fully loaded photos are preferred; let the next attempt bring
      // an incomplete album into view instead of silently losing photos.
      if(media.some(img=>strict?(!img.complete||img.naturalWidth===0)&&!sources(img):!img.complete||img.naturalWidth===0)){stats.lazy++;if(strict)blockers.push({url,reason:'pending_media'});continue}
      const urls=[]
      for(const img of media){
        const rect=img.getBoundingClientRect()
        if(img.naturalWidth>=100&&img.naturalHeight>=100||strict&&sources(img)&&(!img.complete||!img.naturalWidth||rect.width>=75&&rect.height>=75)){
          const link=strict?sources(img):photoUrl(img.currentSrc||img.src)
          if(link)urls.push(link)
        }
      }
      for(const n of own(root,'a[href*="photo"],[data-testid*="photo"],[class*="PhotoGallery"],[style*="background-image"]',id).filter(v=>visible(v)&&bodyElement(root,v))){
        const rect=n.getBoundingClientRect()
        if(rect.width<100||rect.height<100)continue
        const bg=getComputedStyle(n).backgroundImage.match(/^url\(["']?(.*?)["']?\)$/)
        const link=bg&&photoUrl(bg[1])
        if(link)urls.push(link)
      }
      const date=dateOf(root,id)
      const labels=date?[]:dateHint(root,id)
      for(const label of labels)dateHints.add(label)
      const pinned=own(root,'[data-testid*="pinned" i],[class*="Pinned" i],header span',id).some(v=>/закрепл[её]н|pinned/i.test(v.innerText||v.getAttribute('aria-label')||''))
      const record={origin:'browser-visible',url,ownerId:id.owner,ownerScreenName:slug.slice(1),text,date,photoUrls:[...new Set(urls)],pinned,...(labels.length?{dateLabels:labels}:{})}
      if(strict&&record.photoUrls.length>20){blockers.push({url,reason:'photo_limit'});continue}
      if(strict&&!text){
        if(record.photoUrls.length||own(root,'video,[data-testid*="video" i]',id).length)mediaOnly.push({...record,text_state:'media-only'})
        else blockers.push({url,reason:'no_text'})
      }else records.push(record)
      if(!strict&&records.length>=100)break
    }
    const owners=new Set(records.map(v=>v.ownerId))
    if(owners.size>1)return {error:'На странице найдены разные стены. Откройте основную стену магазина.'}
    const skipped=stats.noText+stats.collapsed+stats.lazy+stats.other
    return {records,skipped,source,visible:cards.length,
      ...(history?{scroll:historyMetrics(cards)}:{}),
      candidateIds:selected.map(({id})=>'https://vk.ru/wall'+id.owner+'_'+id.id),
      ...(strict?{coreIds,blockers,mediaOnly,geometry,excluded}:{}),
      dateHints:[...dateHints].slice(0,3),
      diagnostic:skipped||!records.length?diagnostics(roots,cards,stats):''}
  }
  globalThis.figuresHubCollect=collect
  globalThis.figuresHubExpand=expand
  globalThis.figuresHubAdvance=advance
  globalThis.figuresHubHistoryStep=historyStep
  globalThis.figuresHubHistorySeek=historySeek
  globalThis.figuresHubHistoryStatus=historyStatus
})()
