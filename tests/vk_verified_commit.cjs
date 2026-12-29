'use strict'
const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs')
const source=fs.readFileSync('extensions/vk-reader/background.js','utf8')
const body=source.slice(source.indexOf('async function collectVerifiedHistory('),source.indexOf('\nasync function collectHistory('))
async function scenario(fail){
 const events=[],packets=[];let retrying=false,finished=false,resolveAck,ackPromise=new Promise(r=>resolveAck=r),steps=0
 const sample={ready:true,coreIds:['https://vk.ru/wall-99_10'],records:[{url:'https://vk.ru/wall-99_10',text:'complete'}],blockers:[],waitMs:400,scroll:{position:0,viewport:900,target:'document'},coreRecords:[]}
 const ctx={connected:async()=> 'token',VERIFIED_PROFILE:{fraction:.7},verifiedOverlap:()=>true,verifiedBoundary:()=>({boundary:0,boundaryIds:[]}),verifiedViewport:async()=>sample,
  request:async(type,token,packet)=>{if(type==='sources')return {monitorAllowed:true,history:{generation:'g'},historyOwners:{'https://vk.ru/store':'-99'}};events.push('submit');packets.push(JSON.stringify(packet));await ackPromise;if(fail&&!retrying){const e=Error('test');e.name='TimeoutError';throw e}events.push('ack');return {progress:{state:retrying?'boundary':'scanning'},active:!retrying}},
  chrome:{scripting:{executeScript:async({func,files})=>{if(files)return [];const code=String(func);if(code.includes('HistoryStep')){events.push('scroll');steps++;return [{result:{position:630}}]};return [{result:{position:0,viewport:900,visibility:'visible'}}]}}},setTimeout,Promise,JSON,Error}
 const collect=vm.runInNewContext('('+body+')',ctx)
 const task=collect({id:1},{cutoff:'2025-12-22'},{source:'https://vk.ru/store',owner:'-99',run:'r',generation:'g'},async()=>steps===0).then(v=>{finished=true;return v})
 for(let i=0;i<100&&!events.length;i++)await new Promise(r=>setImmediate(r))
 assert.deepEqual(events,['submit']);assert.equal(finished,false);resolveAck();const result=await task
 if(fail){
   assert.equal(result.state,'backpressure');assert.deepEqual(events,['submit'])
   assert(result.pendingVerified.packet.records.length===1)
   retrying=true;sample.records=[]
   const resumed=await collect({id:1},{cutoff:'2025-12-22'},result,async()=>true)
   assert.deepEqual(events,['submit','submit','ack'])
   assert.equal(packets[0],packets[1],'retry must send original complete payload despite DOM changes')
   assert.equal(resumed.state,'boundary');assert.equal(resumed.pendingVerified,undefined)
 }
 else assert.deepEqual(events,['submit','ack','scroll'])
}
;(async()=>{await scenario(false);await scenario(true);console.log('Verified production collector waits for ACK and does not scroll on timeout')})().catch(e=>{console.error(e);process.exitCode=1})
