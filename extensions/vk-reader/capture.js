/* Content collection only from rendered top-level wall cards in the current page. */
(() => {
  'use strict'
  const wallId = value => {
    const m = String(value || '').match(/(?:wall|post)?(-[1-9]\d*)_([1-9]\d*)$/)
    return m ? {owner:Number(m[1]),id:Number(m[2])} : null
  }
  const visible = node => !!(node && node.getClientRects().length && getComputedStyle(node).visibility !== 'hidden')
  const permalink = anchor => {
    try {
      const url=new URL(anchor.getAttribute('href')||'',location.href)
      if(!['vk.ru','vk.com'].includes(url.hostname))return null
      return wallId(url.pathname.replace(/^\//,'')) || wallId(url.searchParams.get('w')) || wallId(url.searchParams.get('z'))
    }catch{return null}
  }
  const cardSelector='[data-post-id], [id^="post-"], article, [role="article"], [data-testid="post"]'
  const textSelector='.wall_post_text,[data-testid="post-text"],[data-testid="post_text"],[class*="PostText"],[class*="postText"]'
  const own=(root,selector)=>[...root.querySelectorAll(selector)].filter(v=>v.closest(cardSelector)===root)
  function wallMatches(source){
    const page=new URL(location.href),selected=new URL(source)
    return ['https://vk.ru','https://vk.com'].includes(page.origin)&&
      page.pathname.replace(/\/$/,'').toLowerCase()===selected.pathname.replace(/\/$/,'').toLowerCase()
  }
  function closedWall(){
    const header=[...document.querySelectorAll('header, [data-testid*="group-header"], [data-testid*="community-header"], .page_top')].filter(visible)
    return header.some(v=>/(?:закрытая|частная)\s+группа|(?:закрытое|частное)\s+сообщество|private community|closed group/i.test(v.innerText))
  }
  function expand(source){
    if(!wallMatches(source)||closedWall()||location.search||location.hash)return 0
    let count=0
    for(const root of document.querySelectorAll(cardSelector)){
      if(!visible(root)||root.parentElement?.closest(cardSelector))continue
      const textNode=own(root,textSelector)[0]
      if(!textNode)continue
      for(const control of own(root,'button,[role="button"],a')){
        if(!textNode.contains(control)&&control.previousElementSibling!==textNode&&control.parentElement!==textNode.parentElement)continue
        if(!visible(control)||!/^(показать полностью|читать далее|читать полностью|show more)$/i.test(control.innerText.trim()))continue
        if(control.tagName==='A'&&!['','#','javascript:void(0)','javascript:void(0);'].includes(control.getAttribute('href')||''))continue
        control.click()
        if(++count>=20)return count
        break
      }
    }
    return count
  }
  function dateOf(root){
    const time=own(root,'time[datetime], [data-time], [data-timestamp]')[0]
    if(time){
      const value=time.getAttribute('datetime')||time.getAttribute('data-time')||time.getAttribute('data-timestamp')||''
      const d=/^\d{10,13}$/.test(value)?new Date(Number(value)*(value.length===10?1000:1)):new Date(value)
      if(Number.isFinite(+d)&&+d>0)return d.toISOString()
    }
    const label=own(root,'a.post_link, [data-testid="post-date"], [data-testid="post_date"], [class*="PostDate"]').find(visible)
    const match=label?.innerText.trim().match(/^(сегодня|вчера)\s+(?:в\s+)?([01]?\d|2[0-3]):([0-5]\d)$/i)
    if(!match)return ''
    const d=new Date()
    if(match[1].toLowerCase()==='вчера')d.setDate(d.getDate()-1)
    d.setHours(Number(match[2]),Number(match[3]),0,0)
    return +d<=Date.now()?d.toISOString():''
  }
  function collect(source){
    const selected=new URL(source)
    const slug=selected.pathname.replace(/\/$/,'').toLowerCase()
    if(!wallMatches(source))
      return {error:'Откройте выбранное сообщество VK.'}
    if(closedWall())
      return {error:'Закрытое сообщество пропущено.'}
    const candidates=new Map()
    for(const root of document.querySelectorAll(cardSelector)){
      if(!visible(root))continue
      let id=wallId(root.getAttribute('data-post-id'))||wallId(root.id)
      if(!id){
        const links=own(root,'a[href*="wall-"].post_link, a[href*="wall-"][data-testid*="date"], a[href*="wall-"]:has(time)').map(permalink).filter(Boolean)
        if(links.length===1)id=links[0]
      }
      if(!id)continue
      const key=id.owner+'_'+id.id
      // Ignore nested forwarded cards and prefer the outer verified article.
      if(candidates.has(key))continue
      if([...candidates.values()].some(v=>v.root.contains(root)))continue
      candidates.set(key,{root,id})
    }
    const records=[]
    let skipped=0
    for(const {root,id} of candidates.values()){
      if(!visible(root)||root.querySelector('a[href*="ads.vk"], [data-testid="ad-label"]'))continue
      const textNode=own(root,textSelector)[0]
      if(!textNode||!visible(textNode)){skipped++;continue}
      if(own(root,'button,a').some(v=>visible(v)&&/показать полностью|читать далее|show more/i.test(v.innerText))){
        skipped++;continue
      }
      const text=textNode.innerText.trim()
      if(!text||text.length>60000){skipped++;continue}
      const photoUrls=[]
      const media=own(root,'a[href*="photo"] img, [data-testid*="photo"] img, [class*="PostAttachment"] img, .wall_post_cont img')
      if(media.some(image=>visible(image)&&(!image.complete||image.naturalWidth===0))){skipped++;continue}
      for(const image of media){
        if(!visible(image)||image.naturalWidth<100||image.naturalHeight<100)continue
        const link=image.currentSrc||image.src
        try{
          const p=new URL(link)
          if(p.protocol==='https:'&&['userapi.com','vkuserphoto.ru','vkusercontent.com','vk.com'].some(h=>p.hostname.endsWith('.'+h)))
            photoUrls.push(p.href)
        }catch{}
      }
      records.push({origin:'browser-visible',url:'https://vk.ru/wall'+id.owner+'_'+id.id,
                    ownerId:id.owner,ownerScreenName:slug.slice(1),text,date:dateOf(root),
                    photoUrls:[...new Set(photoUrls)]})
      if(records.length>=100)break
    }
    const owners=new Map()
    for(const r of records)owners.set(r.ownerId,(owners.get(r.ownerId)||0)+1)
    if(owners.size>1)return {error:'На странице найдены разные стены. Откройте основную стену магазина.'}
    return {records,skipped,source,visible:candidates.size}
  }
  globalThis.figuresHubCollect=collect
  globalThis.figuresHubExpand=expand
})()
