/* Data health: is each stream this page already receives arriving, and how fresh is it.
   Pure bookkeeping over the projected view. No transport, no request, no control authority.
   It reports the feed, never the robot's behaviour: Guard and task outcome are separate. */
(() => {
  'use strict';
  const number=value=>typeof value==='number'&&Number.isFinite(value);
  const object=value=>value&&typeof value==='object'&&!Array.isArray(value)?value:{};
  const WINDOW_S=30,STATUS_STALE_S=5,FIRST_UPDATE_S=10,FEEDBACK_STALE_S=10;
  const VIDEO={live:['ok','Live'],delayed:['ok','Playing, delayed'],behind:['idle','Behind the live stream'],
    stalled:['problem','Stalled'],connecting:['idle','Connecting'],paused:['idle','Paused in a background tab']};
  const age=seconds=>seconds<10?seconds.toFixed(1)+' s':seconds<120?Math.round(seconds)+' s':Math.floor(seconds/60)+' min';
  function rate(times,now) {
    const recent=times.filter(value=>now-value<=WINDOW_S);
    if(recent.length<3)return null;
    const span=recent[recent.length-1]-recent[0];
    return span>0?(recent.length-1)/span:null;
  }
  const perSecond=value=>value===null?null:value>=0.95?'about '+value.toFixed(1)+' per second':'about every '+(1/value).toFixed(1)+' s';

  function createMonitor(started=Date.now()/1000) {
    let arrivals=[],feedback=[],lastFeedback=null,disconnected=false,since=started;
    const trim=(list,now)=>{while(list.length&&(now-list[0]>WINDOW_S||list.length>120))list.shift();};
    return {
      observe(view,now=Date.now()/1000) {
        if(!view||view.schema!=='yam.telemetry.v1'||!number(now))return;
        disconnected=false;arrivals.push(now);trim(arrivals,now);
        const stamp=object(view.measurement).source_timestamp_s;
        if(number(stamp)&&stamp>0&&stamp!==lastFeedback){lastFeedback=stamp;feedback.push(now);trim(feedback,now);}
      },
      connectionLost() {disconnected=true;},
      clear(now=Date.now()/1000) {arrivals=[];feedback=[];lastFeedback=null;disconnected=false;since=now;},
      report(view,now=Date.now()/1000,page={}) {
        const streams=[],push=(key,label,state,detail)=>streams.push({key,label,state,detail});
        const last=arrivals.length?arrivals[arrivals.length-1]:null,silent=last===null?null:Math.max(0,now-last);
        const waited=Math.max(0,now-since);
        if(last===null)push('status','Status feed',disconnected||waited>FIRST_UPDATE_S?'problem':'idle',disconnected?'Not connected':waited>FIRST_UPDATE_S?'No update received for '+age(waited):'Waiting for the first update');
        else if(disconnected||silent>STATUS_STALE_S)push('status','Status feed','problem','No update for '+age(silent));
        else push('status','Status feed','ok',['Arriving',perSecond(rate(arrivals,now))].filter(Boolean).join(', '));

        const measurement=view&&view.measurement?view.measurement:null,stamp=measurement?measurement.source_timestamp_s:null;
        if(!measurement)push('feedback','Robot feedback',view?'problem':'idle',view?'No joint feedback in the feed':'Waiting for the first update');
        else if(!number(stamp)||stamp<=0||stamp>now+2)push('feedback','Robot feedback','idle','Source time unknown');
        else if(now-stamp>FEEDBACK_STALE_S)push('feedback','Robot feedback','problem','Last report is '+age(now-stamp)+' old');
        else push('feedback','Robot feedback','ok',[age(Math.max(0,now-stamp))+' old',perSecond(rate(feedback,now))].filter(Boolean).join(', '));

        if(measurement){
          const joints=['left','right'].map(arm=>object(object(measurement.arms)[arm]).joints_deg)
            .reduce((total,values)=>total+(Array.isArray(values)?values.filter(number).length:0),0);
          push('joints','Joint values',joints===12?'ok':'problem',joints===12?'12 of 12 joints reported':joints+' of 12 joints reported');
          push('readiness','Robot readiness',measurement.ready===false?'idle':measurement.ready===true?'ok':'idle',
            measurement.ready===false?'Source reports not ready':measurement.ready===true?'Source reports ready'+(measurement.settled===true?', settled':''):'Not reported');
        }

        const video=VIDEO[object(page.video).state];
        if(video)push('video','Camera video',video[0],[video[1],typeof page.video.detail==='string'?page.video.detail.slice(0,80):''].filter(Boolean).join(', '));

        const motion=view?view.motion:null;
        if(!motion)push('motion','Move log','idle','No run published on this station');
        else if(motion.source==='unavailable')push('motion','Move log','problem','The run journal could not be read');
        else if(motion.source==='remote_host')push('motion','Move log','idle','Kept by another host, not available here');
        else {
          const rows=Array.isArray(motion.rows)?motion.rows:[],latest=rows.reduce((value,row)=>number(row.t)&&row.t>value?row.t:value,0);
          push('motion','Move log','ok',rows.length+' records in this window'+(latest>0&&latest<=now+2?', latest '+age(Math.max(0,now-latest))+' ago':''));
        }

        const recording=view?object(view.recording).state:null,persisted=view&&object(object(view.trust).persistence).state==='confirmed';
        const present=!!(view&&object(view.run).present);
        if(persisted)push('recording','Recording','ok','Saved in ClawMetry');
        else if(recording==='recording')push('recording','Recording','ok','Recording, storage not yet confirmed');
        else if(recording==='unavailable'||recording==='incomplete')push('recording','Recording','problem',recording==='incomplete'?'Recording incomplete':'Recording unavailable');
        else push('recording','Recording','idle',recording==='disabled'?'Recording is off':recording==='closed'?'Closed, storage not confirmed'
          :present?'Not confirmed in this view':'Waiting for a run');

        const problems=streams.filter(stream=>stream.state==='problem').length;
        return {problems,streams,summary:problems?problems+(problems===1?' data problem':' data problems'):view||problems?'No data problems':'Waiting for data'};
      },
    };
  }
  const api={createMonitor};
  if(typeof window!=='undefined')window.ClawmetryHealth=api;
  if(typeof module!=='undefined'&&module.exports)module.exports=api;
})();
