'use strict'

// Put the selected seller first. Keep a source for each image even across sellers.
function albumFrames(d,g){
  const seen=new Set(), frames=[]
  for(const item of [d,...(g?.photoOffers||g?.offers||[])]){
    const urls=item.photos?.length?item.photos:item.cover!=null?['/cover/'+item.cover]:item.image?[item.image]:[]
    for(const url of urls){
      if(seen.has(url))continue
      seen.add(url)
      frames.push({url,caption:item.photo_caption||'',vendor:item.vendor||item.maker||''})
    }
  }
  // Use a catalog photograph before a screenshot when the edition has both.
  return frames.sort((a,b)=>Number(Boolean(a.caption))-Number(Boolean(b.caption)))
}
function art(d,g){
  const first=albumFrames(d,g)[0]
  let content=''
  if(first){
    content='<img loading="lazy" decoding="async" referrerpolicy="no-referrer" src="'+esc(first.url)+'" alt="">'
  }else if(demo && d.art!=null){
    const i=d.art,j=Math.floor(i/3)
    content='<span class="paint" style="--x:'+['0.15%','50%','99.85%'][i%3]+';--height:'+['323%','314%','274%'][j]+';--y:'+['0.23%','45.85%','99.8%'][j]+'"></span>'
  }else content='<span class="imprint">Нет фото</span>'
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
  const img=stage.querySelector('img')
  const grid=mode==='grid', zoom=mode==='zoom'
  const parent=grid?root:root.querySelector('.photo-stage')
  let index=Math.max(0,frames.findIndex(f=>f.url===selected))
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
  const failed=new Set()
  function select(i,notify=true){
    index=(i+frames.length)%frames.length
    const frame=frames[index]
    if(img.getAttribute('src')!==frame.url){
      img.hidden=false
      img.src=frame.url
    }
    img.alt=grid?'':d.name+' · фото '+(index+1)+' из '+frames.length
    caption.textContent=frame.caption
    caption.hidden=!frame.caption
    if(source)source.textContent=frame.vendor
    counter.textContent=(index+1)+' / '+frames.length
    if(thumbs.children.length){
      for(const [j,thumb] of Array.from(thumbs.children).entries())
        thumb.setAttribute('aria-pressed',String(j===index))
      const active=thumbs.children[index]
      thumbs.scrollLeft=active.offsetLeft-(thumbs.clientWidth-active.offsetWidth)/2
    }
    if(notify)onChange(frame.url)
  }
  const move=delta=>select(index+delta)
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
        pic.src=frame.url
        thumb.append(pic)
        thumb.onclick=()=>select(j)
        thumbs.append(thumb)
      }
      parent.after(thumbs)
    }
  }
  function unavailable(){
    failed.add(img.getAttribute('src'))
    const next=frames.findIndex(f=>!failed.has(f.url))
    if(next>=0)select(next)
    else {caption.hidden=false;caption.textContent='Фото недоступно'}
  }
  img.addEventListener('error',unavailable)
  if(!grid&&!zoom){
    const expand=photoButton('Увеличить фото','M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5','photo-expand')
    stage.append(expand)
    stage.onclick=()=>openViewer(d,g,frames[index].url,url=>select(frames.findIndex(f=>f.url===url)))
  }
  select(index,false)
  if(img.complete&&!img.naturalWidth)unavailable()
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
  document.body.append(viewer)
  viewer.showModal()
  photoAlbum(viewer,d,g,'zoom',current,onChange)
  close.focus()
}
