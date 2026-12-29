'use strict'

// Readiness is an observed property of a viewport, not a fixed sleep. The
// caller must durably commit the complete result before leaving this area.
const VERIFIED_PROFILE={fraction:.70,pollMs:180,settleMs:300,maxWaitMs:9000,mediaOnlyMs:5000}
// A proven non-wall promo can fill a complete screen between two posts.
// Use its stable label and absolute geometry to verify the overlapping area.
function promoRegions(coverage){
  return (coverage.excluded||[]).filter(v=>v.reason==='business_video_promo'&&typeof v.key==='string'&&v.key.length>0&&
    Number.isFinite(v.top)&&Number.isFinite(v.bottom)&&v.bottom>v.top&&v.bottom>0&&v.top<coverage.viewport)
}
function promoOnly(coverage){
  return promoRegions(coverage).some(v=>v.top<=8&&v.bottom>=coverage.viewport-8)
}
function promoOverlap(previous,current){
  const left=Math.max(previous.position,current.position)
  const right=Math.min(previous.position+previous.viewport,current.position+current.viewport)
  return promoRegions(previous).some(a=>promoRegions(current).some(b=>{
    const start=previous.position+a.top,end=previous.position+a.bottom
    const nextStart=current.position+b.top,nextEnd=current.position+b.bottom
    return a.key===b.key&&Math.abs(start-nextStart)<=24&&Math.abs(end-nextEnd)<=24&&
      Math.min(right,end,nextEnd)-Math.max(left,start,nextStart)>=12
  }))
}
async function verifiedViewport({read,expand,guard,wait,clock=Date.now,profile=VERIFIED_PROFILE,initialRequired=[]}){
  const start=clock(),seen=new Map(),required=new Set(initialRequired),anonymous=new Map();let last='',stableSince=start,stable=0,latest=null
  for(;;){
    if(!await guard())return {paused:true,records:[],waitMs:clock()-start}
    await expand()
    const sample=await read()
    if(sample.error||sample.paused)return {...sample,waitMs:clock()-start}
    latest=sample
    for(const r of sample.records||[])seen.set(r.url,r)
    for(const url of sample.coreIds||[])required.add(url)
    // Geometry and complete source payload are part of the stability check.
    // A skeleton or an unreadable card cannot be treated as a successful step.
    const signature=JSON.stringify([sample.scroll?.position,sample.scroll?.viewport,sample.coreIds,sample.geometry,sample.excluded,
      (sample.records||[]).map(r=>[r.url,r.text,r.date?.slice(0,10),r.photoUrls]),sample.blockers,sample.mediaOnly?.map(r=>[r.url,r.photoUrls])])
    if(signature===last)stable++
    else{last=signature;stable=1;stableSince=clock()}
    const elapsed=clock()-start
    const blockers=[...(sample.blockers||[])]
    for(const block of blockers){
      if(block.url||!['unknown_card','loading_wall'].includes(block.reason)||block.top==null||block.bottom==null)continue
      const key=[block.reason,block.top,block.bottom].join(':')
      if(!anonymous.has(key))anonymous.set(key,{...block,ids:new Set(sample.coreIds||[])})
    }
    for(const [key,block] of anonymous){
      const resolved=(sample.records||[]).some(r=>{
        const rect=sample.geometry?.[r.url]
        return rect&&!block.ids.has(r.url)&&Math.min(rect[1],block.bottom)-Math.max(rect[0],block.top)>=Math.min(45,(block.bottom-block.top)*.5)
      })
      if(resolved)anonymous.delete(key)
      else if(!blockers.some(b=>b.reason===block.reason&&b.top===block.top&&b.bottom===block.bottom))blockers.push({reason:'unidentified_disappeared',top:block.top,bottom:block.bottom})
    }
    const media=sample.mediaOnly||[]
    const core=new Set(sample.coreIds||[])
    // A recognisable media-only post has no caption to match. After a longer
    // stable observation preserve it for review, instead of silently skipping.
    const acceptMedia=stable>=2&&clock()-stableSince>=profile.mediaOnlyMs
    if(!acceptMedia)for(const r of media)blockers.push({url:r.url,reason:'media_only_pending'})
    const records=[...(sample.records||[]),...(acceptMedia?media:[])]
    for(const r of records)seen.set(r.url,r)
    for(const url of required)if(!seen.has(url)&&!core.has(url))blockers.push({url,reason:'disappeared_before_read'})
    const area={...sample.scroll,excluded:sample.excluded}
    const complete=(core.size>0||promoOnly(area))&&records.length===core.size&&records.every(r=>core.has(r.url))&&!blockers.length
    if(complete&&stable>=2&&clock()-stableSince>=profile.settleMs)
      return {...sample,records:[...seen.values()],coreRecords:records,blockers:[],ready:true,waitMs:elapsed}
    if(elapsed>=profile.maxWaitMs){
      const known=[...seen.values()]
      // No stale ready record is allowed to hide a current incomplete card.
      const unresolved=blockers.length?blockers:[{reason:core.size?'unstable_viewport':'no_wall_cards'}]
      return {...latest,records:known,blockers:unresolved,ready:false,waitMs:elapsed}
    }
    await wait(profile.pollMs)
  }
}
function verifiedOverlap(previous,current){
  if(!previous)return current.position<=Math.max(12,current.viewport*.1)
  const delta=current.position-previous.position
  if(delta<0)return true
  if(previous.target&&current.target&&previous.target!==current.target)return false
  return delta<=Math.min(previous.viewport,current.viewport)*.72+4&&
    (previous.coreIds.some(url=>current.coreIds.includes(url))||promoOverlap(previous,current))
}
function verifiedBoundary(previous,sample,cutoff){
  const dated=sample.records.filter(r=>!r.pinned)
  if(!cutoff||dated.length<2||dated.some(r=>!r.date||new Date(r.date).toLocaleDateString('sv-SE',{timeZone:'Europe/Moscow'})>=cutoff))
    return {boundary:0,boundaryIds:[],boundaryPosition:null}
  const ids=new Set(previous.boundaryIds||[])
  const position=sample.scroll.position
  const distinct=dated.some(r=>!ids.has(r.url))&&(previous.boundaryPosition==null||position>previous.boundaryPosition)
  for(const r of dated)ids.add(r.url)
  return {boundary:(previous.boundary||0)+(distinct?1:0),boundaryIds:[...ids],boundaryPosition:distinct?position:previous.boundaryPosition}
}
if(typeof module!=='undefined')module.exports={VERIFIED_PROFILE,verifiedViewport,verifiedOverlap,verifiedBoundary,promoOnly,promoOverlap}
