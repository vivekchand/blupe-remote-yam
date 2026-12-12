'use strict';
// Actual public projection and formatters. No transport or physical assertion.
const test=require('node:test'),assert=require('node:assert/strict');
const projection=require('../static/telemetry-status.js');
const widget=require('../static/clawmetry-widget.js');
const activity=require('../static/clawmetry-activity.js');
const proof={id:2,t:102,kind:'packet_withheld',trajectory_id:'traj_original',dispatched:false,executed_waypoints:0};

test('pre-transport submit attempt is never reported as sent or acknowledged',()=>{
  const attempt={id:1,t:101,kind:'packet_submit',waypoint_count:4};
  const entry=activity.motionEntries([attempt])[0];
  assert.equal(entry.title,'Preparing submission');
  assert.doesNotMatch(entry.detail,/sent|accepted|dispatched|executed/i);
  assert.doesNotMatch(widget.motionText(attempt),/sent|accepted|dispatched|executed/i);
  assert.match(widget.motionText({kind:'packet_dispatched'}),/Gateway accepted/);
});

test('validated public withheld packet remains visible without private decision inputs',()=>{
  const raw={...proof,offer_id:'PRIVATE_OFFER',reason_code:'PRIVATE_RULE',lease_id:'PRIVATE_LEASE',packet_sha256:'PRIVATE_HASH',waypoints:['PRIVATE']};
  const row=projection.motionRow(raw);assert.deepEqual(row,proof);
  const entry=activity.motionEntries([row])[0];assert.equal(entry.title,'Packet withheld');
  assert.equal(entry.detail,'Native checks withheld this packet before submission; 0 waypoints dispatched.');
  assert.equal(widget.meaningfulMotion(row),true);assert.match(widget.motionText(row),/withheld before submission/);
  assert.doesNotMatch(JSON.stringify({row,entry}),/PRIVATE|physical stop|task success/);
  const summary=widget.runSummary({run:{present:true,status:'running'}},[row]);
  assert.equal(summary.latest.kind,'packet_withheld');assert.equal(summary.outcome.category,'unverified');
});

test('missing or contradictory zero dispatch attestation cannot create withheld evidence',()=>{
  for(const change of [{trajectory_id:null},{trajectory_id:'lease_secret'},{dispatched:true},{dispatched:0},
    {executed_waypoints:false},{executed_waypoints:1},{executed_waypoints:undefined}]){
    const raw={...proof,...change};
    assert.equal(projection.motionRow(raw),null);
    assert.deepEqual(activity.motionEntries([raw]),[]);
    assert.equal(widget.motionText(raw),null);assert.equal(widget.meaningfulMotion(raw),false);
  }
});
