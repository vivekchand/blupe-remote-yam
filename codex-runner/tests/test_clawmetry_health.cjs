'use strict';
// Isolated bookkeeping contracts; never a live robot, camera or network claim.
const test=require('node:test'),assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
const file=path.join(__dirname,'../static/clawmetry-health.js'),source=fs.readFileSync(file,'utf8'),health=require(file);
const arms=(count=6)=>({left:{joints_deg:Array(count).fill(1)},right:{joints_deg:Array(6).fill(2)}});
const view=(stamp,rest={})=>({schema:'yam.telemetry.v1',run:{present:false},motion:null,recording:{state:'unconfirmed'},trust:null,
  measurement:stamp===null?null:{source_timestamp_s:stamp,ready:true,settled:true,arms:arms()},...rest});
const row=(report,key)=>report.streams.find(stream=>stream.key===key);
function steady(seconds=10) {
  const monitor=health.createMonitor(1000);
  for(let now=1000;now<=1000+seconds;now++)monitor.observe(view(now-.5),now);
  return monitor;
}

test('a steady feed reports arrival rates and no problems',()=>{
  const monitor=steady(),report=monitor.report(view(1009.5),1010,{video:{state:'live',detail:'8 fps'}});
  assert.equal(report.problems,0);assert.equal(report.summary,'No data problems');
  assert.deepEqual(row(report,'status'),{key:'status',label:'Status feed',state:'ok',detail:'Arriving, about 1.0 per second'});
  assert.equal(row(report,'feedback').state,'ok');assert.match(row(report,'feedback').detail,/^0\.5 s old, about 1\.0 per second$/);
  assert.equal(row(report,'joints').detail,'12 of 12 joints reported');
  assert.equal(row(report,'readiness').detail,'Source reports ready, settled');
  assert.deepEqual([row(report,'video').state,row(report,'video').detail],['ok','Live, 8 fps']);
});

test('a silent status feed and a lost connection are problems, with the silence measured',()=>{
  const monitor=steady();
  assert.equal(row(monitor.report(view(1009.5),1014),'status').state,'ok');
  const silent=row(monitor.report(view(1009.5),1022),'status');
  assert.deepEqual([silent.state,silent.detail],['problem','No update for 12 s']);
  monitor.connectionLost();
  assert.equal(row(monitor.report(view(1009.5),1011),'status').state,'problem');
  monitor.observe(view(1011),1011.5);
  assert.equal(row(monitor.report(view(1011),1012),'status').state,'ok');
  const fresh=health.createMonitor(4);fresh.connectionLost();
  assert.deepEqual(fresh.report(null,5).streams.map(stream=>stream.state),['problem','idle','idle','idle']);
});

test('stale, missing and partial robot feedback are named instead of drawn as a healthy robot',()=>{
  const monitor=steady();
  const stale=monitor.report(view(950),1010);
  assert.deepEqual([row(stale,'feedback').state,row(stale,'feedback').detail],['problem','Last report is 60 s old']);
  const missing=monitor.report(view(null),1010);
  assert.equal(row(missing,'feedback').detail,'No joint feedback in the feed');assert.equal(row(missing,'joints'),undefined);
  const partial=monitor.report(view(1009.5,{measurement:{source_timestamp_s:1009.5,ready:false,arms:arms(4)}}),1010);
  assert.deepEqual([row(partial,'joints').state,row(partial,'joints').detail],['problem','10 of 12 joints reported']);
  assert.deepEqual([row(partial,'readiness').state,row(partial,'readiness').detail],['idle','Source reports not ready']);
  assert.equal(row(monitor.report(view(2000),1010),'feedback').detail,'Source time unknown');
  assert.equal(stale.problems,1);assert.equal(stale.summary,'1 data problem');assert.equal(partial.summary,'1 data problem');
});

test('a repeated feedback timestamp is not counted as a new report',()=>{
  const monitor=health.createMonitor();
  for(let now=1000;now<=1010;now++)monitor.observe(view(1000+Math.floor((now-1000)/2)*2),now);
  assert.match(row(monitor.report(view(1010),1010.2),'feedback').detail,/about every 2\.0 s$/);
});

test('an unreadable journal and a failed recording are problems; idle and foreign states are not',()=>{
  const monitor=steady(),at=1010;
  const cases=[[{motion:{source:'unavailable',rows:[]}},'motion','problem'],[{motion:{source:'remote_host',rows:[]}},'motion','idle'],
    [{motion:null},'motion','idle'],[{recording:{state:'unavailable'}},'recording','problem'],[{recording:{state:'incomplete'}},'recording','problem'],
    [{recording:{state:'recording'}},'recording','ok'],[{recording:{state:'disabled'}},'recording','idle'],
    [{recording:{state:'waiting'}},'recording','idle'],[{trust:{persistence:{state:'confirmed'}}},'recording','ok']];
  for(const [rest,key,state] of cases)assert.equal(row(monitor.report(view(1009.5,rest),at),key).state,state,JSON.stringify(rest));
  const journal=row(monitor.report(view(1009.5,{motion:{source:'station_journal',rows:[{t:1004},{t:1007},{t:'x'}]}}),at),'motion');
  assert.deepEqual([journal.state,journal.detail],['ok','3 records in this window, latest 3.0 s ago']);
  for(const [state,expected] of [['stalled','problem'],['behind','idle'],['delayed','ok'],['paused','idle']])
    assert.equal(row(monitor.report(view(1009.5),at,{video:{state}}),'video').state,expected);
  assert.equal(row(monitor.report(view(1009.5),at,{video:{state:'PRIVATE'}}),'video'),undefined);
  assert.equal(row(monitor.report(view(1009.5),at,{video:null}),'video'),undefined);
});

test('clear forgets the previous robot and the module stays free of transport and control',()=>{
  const monitor=steady();monitor.clear(1009);
  const report=monitor.report(null,1010);
  assert.equal(report.summary,'Waiting for data');assert.equal(report.problems,0);
  assert.equal(row(report,'status').detail,'Waiting for the first update');
  monitor.observe({schema:'other'},1011);monitor.observe(null,1011);
  assert.equal(row(monitor.report(null,1011),'status').state,'idle');
  assert.doesNotMatch(source,/fetch\(|XMLHttpRequest|WebSocket|EventSource|sendBeacon|localStorage|document\.|\/api\//);
});

test('a page that never receives a first update stops saying it is waiting',()=>{
  const monitor=health.createMonitor(1000);
  assert.equal(row(monitor.report(null,1008),'status').detail,'Waiting for the first update');
  const late=monitor.report(null,1045);
  assert.deepEqual([row(late,'status').state,row(late,'status').detail],['problem','No update received for 45 s']);
  assert.equal(late.summary,'1 data problem');
  monitor.clear(1045);assert.equal(row(monitor.report(null,1050),'status').state,'idle');
});
