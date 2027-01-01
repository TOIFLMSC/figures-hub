'use strict'

function photoUrlKey(url){
  try{
    const parsed=new URL(url,location.href)
    if(parsed.hostname==='yumegram.ru'&&parsed.pathname.startsWith('/upload/'))return parsed.origin+parsed.pathname
  }catch{}
  return url
}
function samePhotoFingerprint(a,b){
  if(!a||!b||Math.abs(a[0]-b[0])>Math.max(5,Math.min(a[0],b[0])*0.015))return false
  let total=0
  for(let i=0;i<a[1].length;i+=2){
    const diff=Math.abs(parseInt(a[1].slice(i,i+2),16)-parseInt(b[1].slice(i,i+2),16))
    if(diff>18)return false
    total+=diff
  }
  return total<=a[1].length/2*2.5
}

// Put the selected seller first. Keep a source for each image even across sellers.
function ordinaryGallery(groups,media){
  return groups.map(g=>({...g,family_cover:undefined,family_cover_kind:undefined,photoOffers:undefined,
    offers:g.offers.map(d=>({...d,photos:media?.[d.lot]||[],gallery_urls:[],gallery_cache:{},image:'',
      art:undefined,cover:undefined,shared_photos:undefined,accessory_photos:undefined,publication_photos:undefined,
      family_cover:undefined,album_version:undefined,
      photo_scope:'assigned',gallery_source:undefined}))}))
}
function albumFrames(d,g){
  const confirmed=[],siblings=[],accessories=[],shared=[],publication=[]
  function add(item,other=false){
    const assigned=item.photo_scope==='assigned'
    const local=item.photos||[],remote=item.gallery_urls||[]
    const mapped=!assigned&&remote.length&&Object.keys(item.gallery_cache||{}).length
    const complete=!mapped&&local.length&&(local.length>=remote.length)
    let urls=assigned?local.map(u=>item.gallery_cache?.[u]||u):mapped?remote.map(u=>item.gallery_cache[u]||u):complete?local:remote.length?remote:local.length?local:
      item.cover!=null?['/cover/'+item.cover]:item.image?[item.image]:[]
    if(window.figuresHub){
      const allowed=window.figuresHub.hasPhoto
      urls=urls.filter(allowed)
      if(!urls.length)urls=local.filter(allowed)
      if(!urls.length)urls=Object.values(item.gallery_cache||{}).filter(allowed)
    }
    const choice=item.shared_variant_ids?.length>1
    const unassigned=item.photo_scope==='shared'||choice
    const caption=choice?'Общие фото предложения · '+item.shared_choice_label:
      unassigned?'Общие фото объявления':
      other?'Другая комплектация · '+(item.variant||item.scale||item.name):item.photo_caption||''
    const target=unassigned?shared:other?siblings:confirmed
    for(const [i,url] of urls.entries()){
      if(!url)continue
      const fallback=assigned?local[i]:mapped?remote[i]:!assigned&&complete&&remote.length===local.length?remote[i]:!assigned&&complete&&!remote.length&&i===0?item.image:''
      target.push({url,photoId:item.photo_ids?.[url],fingerprint:item.photo_fingerprints?.[url],fallback:fallback!==url?fallback:'',caption,vendor:item.vendor||item.maker||'',sourceUrl:item.gallery_source||item.url,shared:unassigned,other})
    }
    for(const url of item.publication_photos||[]){
      if(!url.startsWith('/api/media/')||window.figuresHub&&!window.figuresHub.hasPhoto(url))continue
      publication.push({url,caption:'Общий альбом объявления',shared:true,other:false,
        vendor:item.vendor||item.maker||'',sourceUrl:item.gallery_source||item.url})
    }
    for(const url of item.accessory_photos||[]){
      if(!url.startsWith('/api/media/')||window.figuresHub&&!window.figuresHub.hasPhoto(url))continue
      const variant=other?' · '+(item.variant_label||item.variant||item.name):''
      accessories.push({url,caption:'Элемент комплектации'+variant,accessory:true,other,shared:false,
        vendor:item.vendor||item.maker||'',sourceUrl:item.gallery_source||item.url})
    }
    // Assigned photos stay specific to this variant; remaining source photos
    // are only shown as unassigned images in the full/source gallery.
    if(assigned&&g?.includeShared){
      for(const url of item.shared_photos||[]){
        if(!url)continue
        const mappedUrl=item.gallery_cache?.[url]||url
        if(window.figuresHub&&!window.figuresHub.hasPhoto(mappedUrl))continue
        shared.push({url:mappedUrl,photoId:item.photo_ids?.[mappedUrl],fallback:mappedUrl!==url?url:'',fingerprint:item.photo_fingerprints?.[mappedUrl],caption:'Общие фото объявления',vendor:item.vendor||item.maker||'',sourceUrl:item.gallery_source||item.url,shared:true,other:false})
      }
    }
  }
  for(const item of [d,...(g?.photoOffers||g?.offers||[])])add(item)
  for(const item of g?.familyPhotoOffers||[])add(item,true)
  const sorted=confirmed.sort((a,b)=>Number(Boolean(a.caption))-Number(Boolean(b.caption)))
  // Never attribute a source album to a specific figurine by default. It is
  // nevertheless a usable labeled preview when no assigned photo exists.
  const preferred=[...sorted,...siblings,...accessories]
  const available=g?.includeShared||!preferred.length?[...publication,...preferred,...shared]:preferred
  const coverUrl=g?.includeFamilyCover&&g.family_cover&&(!window.figuresHub||window.figuresHub.hasPhoto(g.family_cover))&&g.family_cover
  const cover=coverUrl&&available.find(frame=>frame.url===coverUrl)
  const frames=coverUrl?[{...(cover||{}),url:coverUrl,caption:g.family_cover_kind==='composite'?'Коллаж комплектаций':'Общий вид комплектаций',vendor:cover?.vendor||'',shared:false,other:false},...available]:available
  const seen=new Set(), fingerprints=[]
  return frames.filter(frame=>{
    const keys=[frame.url,frame.fallback].filter(Boolean).map(photoUrlKey)
    if(frame.photoId)keys.push('photo:'+frame.photoId)
    if(keys.some(k=>seen.has(k))||!frame.photoId&&fingerprints.some(fp=>samePhotoFingerprint(frame.fingerprint,fp)))return false
    keys.forEach(k=>seen.add(k))
    if(!frame.photoId&&frame.fingerprint)fingerprints.push(frame.fingerprint)
    return true
  })
}
function photoAttribute(url){
  return (window.figuresHub?'data-photo':'src')+'="'+esc(url)+'"'
}
function art(d,g){
  const first=albumFrames(d,g).find(frame=>!frame.accessory)
  let content=''
  if(first){
    content='<img loading="lazy" decoding="async" referrerpolicy="no-referrer" '+photoAttribute(first.url)+' alt="">'
  }else if(demo && d.art!=null){
    const i=d.art,j=Math.floor(i/3)
    content='<span class="paint" style="--x:'+['0.15%','50%','99.85%'][i%3]+';--height:'+['323%','314%','274%'][j]+';--y:'+['0.23%','45.85%','99.8%'][j]+'"></span>'
  }else content='<span class="imprint">'+(d.photo_scope==='shared'?'Фото не привязаны к комплектации':'Нет фото')+'</span>'
  return '<span class="art">'+content+'</span>'
}
function photoButton(label,svg,cls){
  const el=document.createElement('button')
  el.type='button'
  el.className=cls
  el.setAttribute('aria-label',label)
  el.innerHTML='<svg aria-hidden="true" width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="'+svg+'"/></svg>'
  return el
}
function swipePhoto(el,move){
  let start=null,ignoreUntil=0
  el.addEventListener('touchstart',e=>{
    start=e.touches.length===1?e.touches[0]:null
  },{passive:true})
  el.addEventListener('touchcancel',()=>{start=null})
  el.addEventListener('touchend',e=>{
    if(!start)return
    const x=e.changedTouches[0].clientX-start.clientX
    const y=e.changedTouches[0].clientY-start.clientY
    start=null
    if(Math.abs(x)>40&&Math.abs(x)>Math.abs(y)*1.4){
      ignoreUntil=performance.now()+400
      move(x>0?-1:1)
    }
  },{passive:true})
  el.addEventListener('click',e=>{
    if(e.detail && performance.now()<ignoreUntil){e.stopPropagation();e.preventDefault()}
  },true)
}
function photoAlbum(root,d,g,mode='grid',selected='',onChange=()=>{}){
  const frames=albumFrames(d,g)
  if(!frames.length)return
  const stage=root.querySelector('.art')
  const grid=mode==='grid', zoom=mode==='zoom'
  let img=stage.querySelector('img')
  if(!img){
    if(grid)return
    img=document.createElement('img')
    img.referrerPolicy='no-referrer'
    stage.replaceChildren(img)
  }
  const parent=grid?root:root.querySelector('.photo-stage')
  let index=frames.findIndex(f=>f.url===selected)
  if(index<0)index=grid?frames.findIndex(f=>!f.accessory):0
  if(index<0)return
  const caption=document.createElement('span')
  caption.className='photo-caption'
  stage.append(caption)
  const nav=document.createElement('div')
  nav.className='photo-nav'
  const counter=document.createElement('span')
  counter.setAttribute('aria-live','polite')
  const thumbs=document.createElement('div')
  thumbs.className='photo-thumbs'
  const source=root.querySelector('.photo-source')
  const sourceLink=root.querySelector('.photo-source-link')
  const failed=new Set()
  function select(i,notify=true){
    index=(i+frames.length)%frames.length
    const frame=frames[index]
    const src=failed.has(frame.url)?frame.fallback:frame.url
    if(!src||failed.has(src)||window.figuresHub&&!window.figuresHub.hasPhoto(src)){img.hidden=true;caption.hidden=false;caption.textContent='Фото недоступно у источника';return}
    img.hidden=false
    if(window.figuresHub)window.figuresHub.photo(img,src)
    else if(img.getAttribute('src')!==src)img.src=src
    img.alt=grid?'':(frame.shared?'Общий альбом объявления':frame.other?'Фото другой комплектации':d.name)+' · фото '+(index+1)+' из '+frames.length
    caption.textContent=frame.caption
    caption.hidden=!frame.caption
    if(source)source.textContent=frame.vendor
    if(sourceLink){sourceLink.hidden=!frame.sourceUrl;if(frame.sourceUrl)sourceLink.href=frame.sourceUrl}
    counter.textContent=(index+1)+' / '+frames.length
    if(thumbs.children.length){
      for(const [j,thumb] of Array.from(thumbs.children).entries())
        thumb.setAttribute('aria-pressed',String(j===index))
      const active=thumbs.children[index]
      thumbs.scrollLeft=active.offsetLeft-(thumbs.clientWidth-active.offsetWidth)/2
    }
    if(notify)onChange(frame.url)
  }
  const move=delta=>{
    let next=index
    for(let i=0;i<frames.length;i++){next=(next+delta+frames.length)%frames.length;if(!failed.has(frames[next].url)||frames[next].fallback&&!failed.has(frames[next].fallback)){select(next);return}}
  }
  if(frames.length>1){
    const label=grid?' · '+[d.name,d.maker,d.scale].filter(Boolean).join(' · '):''
    const prev=photoButton('Предыдущее фото'+label,'M15 5l-7 7 7 7','photo-prev')
    const next=photoButton('Следующее фото'+label,'M9 5l7 7-7 7','photo-next')
    prev.onclick=()=>move(-1)
    next.onclick=()=>move(1)
    nav.append(prev,counter,next)
    if(grid||zoom)parent.append(nav)
    else root.querySelector('.photo-info').prepend(nav)
    swipePhoto(stage,move)
    const keys=grid?root:root.closest('dialog')
    keys.onkeydown=e=>{
      if(e.target.closest('input,textarea,select,[contenteditable]')||e.altKey||e.ctrlKey||e.metaKey)return
      if(e.key==='ArrowLeft'||e.key==='ArrowRight'){
        e.preventDefault()
        move(e.key==='ArrowLeft'?-1:1)
      }
    }
    if(!grid&&!zoom){
      for(const [j,frame] of frames.entries()){
        const thumb=document.createElement('button')
        thumb.type='button'
        thumb.setAttribute('aria-label','Фото '+(j+1)+' из '+frames.length+' · '+frame.vendor)
        const pic=document.createElement('img')
        pic.alt=''
        pic.referrerPolicy='no-referrer'
        pic.loading='lazy'
        if(window.figuresHub)window.figuresHub.photo(pic,frame.url)
        else pic.src=frame.url
        thumb.append(pic)
        thumb.onclick=()=>select(j)
        thumbs.append(thumb)
      }
      parent.after(thumbs)
    }
  }
  function unavailable(){
    failed.add(img.dataset.photo||img.getAttribute('src'))
    const frame=frames[index]
    if(frame.fallback&&!failed.has(frame.fallback)){select(index);return}
    const next=frames.findIndex(f=>(!grid||!f.accessory)&&(!failed.has(f.url)||f.fallback&&!failed.has(f.fallback)))
    if(next>=0)select(next)
    else {img.hidden=true;caption.hidden=false;caption.textContent='Фото недоступно у источника'}
  }
  img.addEventListener('error',unavailable)
  if(!grid&&!zoom){
    const expand=photoButton('Увеличить фото','M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5','photo-expand')
    stage.append(expand)
    stage.onclick=()=>openViewer(d,g,frames[index].url,url=>select(frames.findIndex(f=>f.url===url)))
  }
  select(index,false)
  if(!window.figuresHub&&img.complete&&!img.naturalWidth)unavailable()
  return ()=>frames[index].url
}
function openViewer(d,g,current,onChange){
  const viewer=document.createElement('dialog')
  viewer.className='photo-viewer'
  viewer.setAttribute('aria-label',d.name)
  viewer.innerHTML='<div class="photo-stage">'+art(d,g)+'</div><div class="photo-source"></div>'
  const close=photoButton('Закрыть фото','M5 5l14 14M19 5L5 19','photo-close')
  close.onclick=()=>viewer.close()
  viewer.append(close)
  viewer.onclose=()=>viewer.remove()
  if(window.figuresHub)panel.parentNode.append(viewer)
  else document.body.append(viewer)
  viewer.showModal()
  photoAlbum(viewer,d,g,'zoom',current,onChange)
  close.focus()
}

// Group only sibling editions with matching model and character evidence in a
// single seller publication. Edition keys and seller comparisons stay intact.
function dispatchLabel(offer){
  if(offer.dispatch_label)return offer.dispatch_label
  const fields=[offer.variant,offer.name,(offer.tags||[]).join(' '),offer.evidence]
  const text=fields.join(' ').toLowerCase()
  const routes=fields.map(field=>new Set([...String(field||'').toLowerCase().matchAll(/(?:^|[^а-яё])из\s+(китая|тайваня)(?![а-яё])/g)].map(match=>match[1]))).find(found=>found.size)
  if(!routes)return ''
  if(routes.size!==1)return ''
  const country=routes.has('китая')?'Китай':'Тайвань'
  return country+(country==='Китай'&&/возможн[а-яё]*\s+цензур[а-яё]*|цензур[а-яё]*\s+возможн[а-яё]*/.test(text)?' · возможна цензура':'')
}

function modelOptions(groups){
  const families=new Map(),legacy=[]
  for(const g of groups){
    if(!g.family_id){legacy.push(g);continue}
    if(!families.has(g.family_id))families.set(g.family_id,new Map())
    const variants=families.get(g.family_id),id=g.variant_id||g.key
    if(!variants.has(id))variants.set(id,{...g,offers:[],photoOffers:[],members:[],favorite:false,matches:[]})
    const v=variants.get(id)
    v.family_cover ||= g.family_cover
    v.family_cover_kind ||= g.family_cover_kind
    v.variant_label ||= g.variant_label
    v.offers.push(...g.offers)
    v.photoOffers.push(...(g.photoOffers||g.offers))
    v.members.push(g.key)
    v.favorite ||= Boolean(g.favorite)
    v.rank=Math.max(v.rank||0,g.rank||0)
    v.matches=[...new Set([...v.matches,...(g.matches||[])])]
  }
  const result=[]
  for(const variants of families.values()){
    const values=[...variants.values()]
    // The server projects the release category. Never infer it from the selected
    // seller, a raw flag or an unconfirmed search alias.
    const categories=new Set(values.flatMap(v=>v.offers.map(d=>d.family_nsfw_status||'review')))
    const category=categories.size===1?categories.values().next().value:'review'
    for(const variant of values)variant.family_nsfw_status=category
    for(const source of values){
      for(const offer of source.offers){
        for(const id of offer.shared_variant_ids||[]){
          const target=variants.get(id)
          if(!target||target===source||target.offers.some(d=>d.lot===offer.lot))continue
          target.offers.push(offer)
          if(!target.photoOffers.some(d=>d.lot===offer.lot))target.photoOffers.push(offer)
        }
      }
    }
    const tier=d=>d.total!=null||d.total_range||d.costs?.total?0:d.costs?.known_minimum?1:d.price==null?4:d.currency==='RUB'?2:3
    const quote=d=>d.total??d.total_range?.[1]??d.costs?.total?.[1]??d.costs?.known_minimum??(d.currency==='RUB'?d.price:0)??0
    for(const variant of values){
      const unique=new Map()
      const included=new Set(variant.offers.filter(offer=>!offer.repeated_offer_of).map(offer=>offer.lot))
      for(const offer of variant.offers){
        if(offer.repeated_offer_of && included.has(offer.repeated_offer_of))continue
        const seller=offer.shop_id ? 'shop:'+offer.shop_id : String(offer.vendor||'').toLowerCase()
        const key=JSON.stringify([seller,offer.url,offer.condition==='unknown'?'new':offer.condition,
          offer.currency,offer.price,offer.deposit,offer.preorder_bonus||'',
          offer.confirmed_quote_member?offer.lot:''])
        const route=dispatchLabel(offer).split(' · ')[0]
        if(!unique.has(key))unique.set(key,new Map())
        const routes=unique.get(key)
        const old=routes.get(route)
        if(!old||String(offer.checked||'')>String(old.checked||'')||
          (offer.checked===old.checked && (offer.source_photo_count||0)>(old.source_photo_count||0)))routes.set(route,offer)
      }
      variant.offers=[...unique.values()].flatMap(routes=>{
        // A partial import without a route is redundant when this same post
        // already has a complete quote. Keep both explicit shipping choices.
        if(routes.size>1)routes.delete('')
        return [...routes.values()]
      }).sort((a,b)=>(a.status==='archive')-(b.status==='archive')||tier(a)-tier(b)||quote(a)-quote(b))
    }
    const base=values[0]
    result.push(values.length>1?{...base,options:values,favorite:values.some(v=>v.favorite)}:base)
  }
  result.push(...legacyOptions(legacy))
  return result
}
function legacyOptions(groups){
  const siblings=new Map()
  const norm=value=>String(value||'').normalize('NFKC').toLowerCase().trim().replace(/\s+/g,' ')
  for(const g of groups){
    for(const d of g.offers){
      if(!d.url||!d.maker||!d.character)continue
      const family=d.model_family||d.name
      if(!family)continue
      const key=JSON.stringify([d.model_family?'explicit':'legacy',d.model_family?'':d.url,norm(d.maker),norm(d.character),norm(d.franchise),norm(family)])
      if(!siblings.has(key))siblings.set(key,new Set())
      siblings.get(key).add(g)
    }
  }
  const peers=new Map(groups.map(g=>[g,new Set([g])]))
  for(const bucket of siblings.values()){
    if(bucket.size<2)continue
    const options=[...bucket]
    // Distinct option characteristics or explicit family metadata are required.
    const explicit=options.every(g=>g.offers.some(d=>d.model_family))
    const legacy=options.every(g=>!g.offers[0].variant&&g.offers[0].scale)&&
      new Set(options.map(g=>g.offers[0].scale)).size===options.length
    if(!explicit&&!legacy)continue
    const union=new Set(options.flatMap(g=>[...peers.get(g)]))
    for(const g of union)peers.set(g,union)
  }
  const positions=new Map(groups.map((g,i)=>[g,i]))
  const seen=new Set(),result=[]
  for(const g of groups){
    if(seen.has(g))continue
    const options=[...peers.get(g)].sort((a,b)=>positions.get(a)-positions.get(b))
    for(const v of options)seen.add(v)
    result.push(options.length>1?{...g,options}:g)
  }
  return result
}
