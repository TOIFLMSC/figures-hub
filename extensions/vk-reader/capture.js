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
    return {roots,cards:[...candidates.values()]}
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
  function historyStep(source,owner='',visibleOnly=false){
    if(!wallMatches(source,owner)||closedWall()||location.search||location.hash)return {error:'Стена недоступна.'}
    const cards=candidateCards().cards.filter(v=>!owner||String(v.id.owner)===owner)
    const target=wallScroller(cards)
    if(visibleOnly&&!usable(historyMetrics(cards)))return {...historyMetrics(cards),paused:true}
    target.scrollBy({top:Math.max(120,target.clientHeight*.8),behavior:'instant'})
    return historyMetrics(cards)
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
  function labelDate(value){
    const text=String(value||'').trim().replace(/\u00a0/g,' ').replace(/\s+/g,' ').toLowerCase()
    if(!text||text.length>90)return ''
    const now=new Date()
    const relative=text.match(/^(\d{1,3})\s+(сек(?:\.|унд(?:а|ы)?)?|мин(?:\.|ут(?:а|ы|у)?)?|ч(?:\.|ас(?:а|ов)?)?)\s+назад$/i)
    if(relative){
      const unit=relative[2].startsWith('ч')?3600000:relative[2].startsWith('мин')?60000:1000
      return new Date(+now-(Number(relative[1])+1)*unit).toISOString()
    }
    if(/^(только что|минуту назад|час назад)$/.test(text))
      return new Date(+now-(text==='час назад'?7200000:60000)).toISOString()
    const time='(?:\\s*(?:,|в)?\\s*([01]?\\d|2[0-3]):([0-5]\\d))?'
    const day=text.match(new RegExp('^(сегодня|вчера)'+time+'$','i'))
    if(day){
      const d=new Date(now)
      if(day[1]==='вчера')d.setDate(d.getDate()-1)
      d.setHours(Number(day[2]||0),Number(day[3]||0),0,0)
      return +d<=+now?d.toISOString():''
    }
    const months=['янв','фев','мар','апр','ма','июн','июл','авг','сен','окт','ноя','дек']
    const named=text.match(new RegExp('^(\\d{1,2})\\s+(янв(?:аря)?|фев(?:раля)?|мар(?:та)?|апр(?:еля)?|май|мая|июн(?:я)?|июл(?:я)?|авг(?:уста)?|сен(?:тября)?|окт(?:ября)?|ноя(?:бря)?|дек(?:абря)?)\\.?\\s*(?:(\\d{4})(?:\\s*г\\.?)?)?'+time+'$','i'))
    const numeric=text.match(new RegExp('^(\\d{1,2})\\.(\\d{1,2})\\.(\\d{4})'+time+'$'))
    if(!named&&!numeric)return ''
    const match=named||numeric
    const month=named?months.findIndex(m=>match[2].startsWith(m)):Number(match[2])-1
    const date=Number(match[1]),year=Number(match[3]||now.getFullYear())
    let d=new Date(year,month,date,Number(match[4]||0),Number(match[5]||0))
    if(!match[3]&&+d>+now)d=new Date(year-1,month,date,Number(match[4]||0),Number(match[5]||0))
    return d.getMonth()===month&&d.getDate()===date&&+d<=+now?d.toISOString():''
  }
  function dateOf(root,id){
    const time=own(root,'time[datetime],[data-time],[data-timestamp]',id).find(v=>visible(v)&&!commentArea(root,v))
    if(time){
      const value=time.getAttribute('datetime')||time.getAttribute('data-time')||time.getAttribute('data-timestamp')||''
      const d=/^\d{10,13}$/.test(value)?new Date(Number(value)*(value.length===10?1000:1)):new Date(value)
      if(Number.isFinite(+d)&&+d>0)return d.toISOString()
    }
    const strong=own(root,'a[href],'+dateSelector+',.rel_date,[data-testid*="date"],[class*="PostTime"]',id)
      .filter(v=>visible(v)&&!commentArea(root,v)&&(v.matches(dateSelector+',.rel_date,[data-testid*="date"],[class*="PostTime"]')||sameId(permalink(v),id)))
    for(const label of strong){
      for(const value of [label.getAttribute('title'),label.getAttribute('aria-label'),label.innerText]){
        const parsed=labelDate(value)
        if(parsed)return parsed
      }
    }
    // SPA typography may have no date-specific class. Accept a single
    // date-like label outside the body, never a date written in the offer.
    const body=textNode(root,id)
    const dates=new Set(own(root,'span,div,p,time',id)
      .filter(v=>visible(v)&&!commentArea(root,v)&&(!body||(!body.contains(v)&&!v.contains(body))))
      .map(v=>labelDate(v.innerText)).filter(Boolean))
    if(dates.size===1)return [...dates][0]
    return ''
  }
  function photoUrl(link){
    try{
      const p=new URL(link)
      if(p.protocol==='https:'&&['userapi.com','vkuserphoto.ru','vkusercontent.com','vk.com'].some(h=>p.hostname.endsWith('.'+h)))return p.href
    }catch{}
    return ''
  }
  function dateHint(root,id){
    const body=textNode(root,id)
    const labels=own(root,'a[href],span,time,[data-testid*="date"],[class*="Date"]',id)
      .filter(v=>visible(v)&&!commentArea(root,v)&&(!body||(!body.contains(v)&&!v.contains(body))))
    const found=new Set()
    for(const label of labels){
      for(const v of [label.innerText,label.getAttribute('title'),label.getAttribute('aria-label')]){
        const value=String(v||'').trim().replace(/\s+/g,' ')
        if(value.length<=70&&/^(?:\d{1,2}\s+(?:янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек)|\d{1,3}\s+(?:мин|час|сек)|сегодня|вчера|только что|\d{1,2}\.\d{1,2}\.\d{4})/i.test(value))
          found.add(value)
      }
    }
    return [...found].slice(0,3).join(' / ')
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
  function collect(source,history=false,owner='',visibleOnly=false){
    if(!wallMatches(source,history?owner:''))return {error:'Откройте выбранное сообщество VK.'}
    if(closedWall())return {error:'Закрытое сообщество пропущено.'}
    const slug=new URL(source).pathname.replace(/\/$/,'').toLowerCase()
    const {roots,cards:foundCards}=candidateCards()
    if(!history&&new Set(foundCards.filter(v=>!v.root.querySelector('[data-testid="ad-label"]')).map(v=>v.id.owner)).size>1)
      return {error:'На странице обнаружены записи разных стен.'}
    const cards=foundCards.filter(v=>!history||!owner||String(v.id.owner)===owner)
    if(visibleOnly&&!usable(historyMetrics(cards)))return {records:[],candidateIds:[],scroll:historyMetrics(cards),paused:true}
    const records=[],stats={ids:cards.length,noText:0,collapsed:0,lazy:0,other:0}
    const dateHints=new Set()
    const target=history?wallScroller(cards):null
    const selected=history?cards.filter(v=>nearViewport(v.root,target)):cards
    for(const {root,id} of selected){
      if(root.querySelector('a[href*="ads.vk"],[data-testid="ad-label"]')){stats.other++;continue}
      const node=textNode(root,id)
      if(!node){stats.noText++;continue}
      if(textControls(root,id,node).length){stats.collapsed++;continue}
      const text=String(node.innerText||'').trim()
      if(!text||text.length>60000){stats.noText++;continue}
      const media=postMedia(root,id)
      // Fully loaded photos are preferred; let the next attempt bring
      // an incomplete album into view instead of silently losing photos.
      if(media.some(img=>!img.complete||img.naturalWidth===0)){stats.lazy++;continue}
      const urls=[]
      for(const img of media){
        if(img.naturalWidth>=100&&img.naturalHeight>=100){
          const link=photoUrl(img.currentSrc||img.src)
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
      if(!date){
        const hint=dateHint(root,id)
        if(hint)dateHints.add(hint)
      }
      records.push({origin:'browser-visible',url:'https://vk.ru/wall'+id.owner+'_'+id.id,
                    ownerId:id.owner,ownerScreenName:slug.slice(1),text,date,photoUrls:[...new Set(urls)]})
      if(records.length>=100)break
    }
    const owners=new Set(records.map(v=>v.ownerId))
    if(owners.size>1)return {error:'На странице найдены разные стены. Откройте основную стену магазина.'}
    const skipped=stats.noText+stats.collapsed+stats.lazy+stats.other
    return {records,skipped,source,visible:cards.length,
      ...(history?{scroll:historyMetrics(cards)}:{}),
      candidateIds:selected.map(({id})=>'https://vk.ru/wall'+id.owner+'_'+id.id),
      dateHints:[...dateHints].slice(0,3),
      diagnostic:skipped||!records.length?diagnostics(roots,cards,stats):''}
  }
  globalThis.figuresHubCollect=collect
  globalThis.figuresHubExpand=expand
  globalThis.figuresHubAdvance=advance
  globalThis.figuresHubHistoryStep=historyStep
  globalThis.figuresHubHistoryStatus=historyStatus
})()
