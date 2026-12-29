'use strict'
const assert=require('node:assert/strict')
const {verifiedViewport,verifiedOverlap,VERIFIED_PROFILE}=require('../extensions/vk-reader/verified_history.js')
const ready=(ids,position=0)=>({coreIds:ids,geometry:Object.fromEntries(ids.map((id,i)=>[id,[i*140,(i+1)*140]])),records:ids.map(url=>({url,text:'full caption',date:'2026-12-22T10:00:00.123Z',photoUrls:['https://example.userapi.com/a']})),blockers:[],mediaOnly:[],scroll:{position,viewport:1000}})
async function check(samples,profile={...VERIFIED_PROFILE,maxWaitMs:1300}){
 let time=0,i=0
 return verifiedViewport({read:async()=>samples[Math.min(i++,samples.length-1)],expand:async()=>{},guard:async()=>true,wait:async ms=>{time+=ms},clock:()=>time,profile})
}
;(async()=>{
 const delayed=ready(['A']);delayed.coreIds=['A','B'];delayed.geometry.B=[600,900];delayed.blockers=[{url:'B',reason:'loading_card'}]
 const disappeared=await check([delayed,ready(['A'])]);assert.equal(disappeared.ready,false);assert(disappeared.blockers.some(v=>v.url==='B'))
 const loaded=await check([delayed,ready(['A','B'])]);assert.equal(loaded.ready,true);assert.equal(loaded.records.length,2)
 const early=ready(['A']),later=ready(['B']);const replacement=await check([early,later]);assert.equal(replacement.ready,true);assert.equal(replacement.records.length,2,'union of complete snapshots must survive reflow')
 assert(!verifiedOverlap({position:0,viewport:1000,coreIds:['A']},{position:700,viewport:1000,coreIds:['B']}))
 assert(!verifiedOverlap({position:0,viewport:1000,coreIds:['A']},{position:0,viewport:1000,coreIds:['B']}))
 const bad=ready(['A']);bad.blockers=[{reason:'unknown_card'}];const stopped=await check([bad]);assert.equal(stopped.ready,false)
 const anonymous=ready(['A']);anonymous.blockers=[{reason:'unknown_card',top:140,bottom:280}];const unknownLost=await check([anonymous,ready(['A'])]);assert.equal(unknownLost.ready,false);assert(unknownLost.blockers.some(x=>x.reason==='unidentified_disappeared'))
 const unknownResolved=await check([anonymous,ready(['A','B'])]);assert.equal(unknownResolved.ready,true)
 const promo={reason:'business_video_promo',key:'fixture',top:600,bottom:1360}
 const before={position:0,viewport:1000,coreIds:['A'],excluded:[promo]}
 const middle={position:500,viewport:1000,coreIds:['B'],excluded:[{...promo,top:100,bottom:860}]}
 assert(verifiedOverlap(before,middle),'Known non-wall promo connects adjacent post areas')
 assert(!verifiedOverlap(before,{...middle,excluded:[{...middle.excluded[0],key:'different'}]}),'Different promo cannot bridge a gap')
 const promoScreen=ready([],500);promoScreen.scroll.viewport=700;promoScreen.excluded=[{...promo,top:-30,bottom:730}]
 const promoReady=await check([promoScreen]);assert.equal(promoReady.ready,true);assert.equal(promoReady.records.length,0)
 let time=0;const missing=await verifiedViewport({read:async()=>ready(['A']),expand:async()=>{},guard:async()=>true,wait:async ms=>{time+=ms},clock:()=>time,profile:{...VERIFIED_PROFILE,maxWaitMs:1000},initialRequired:['B']});assert.equal(missing.ready,false)
 console.log('Verify: disappearance, union, persistent blocker, nonoverlap and retry OK')
})().catch(e=>{console.error(e);process.exitCode=1})
