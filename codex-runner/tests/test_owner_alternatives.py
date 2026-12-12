"""Generic local-unsent continuation checks, with inert gateway/model boundaries."""
from copy import deepcopy
import time

import pytest

from remote_yam.trajectory_alternative import UnsubmittedTrajectory,packet_digest,digest
from test_trajectory_decision import hardware_decision_case
from test_robocurve_completion_observer import prepared


def native_case(*,callback_change=None,reply_change=None,feedback_change=None):
    api,c,p,obs,old,dispatch=hardware_decision_case()
    c._command_step_id=42
    original=api.submit_trajectory
    offered=[];prepared=[]
    def submit(sid,episode,lease,tid,rate,rows):
        if '_alternative_' not in tid:
            raise UnsubmittedTrajectory(packet_digest(sid,episode,lease,tid,rate,rows),'offer-local','required_rule')
        return original(sid,episode,lease,tid,rate,rows)
    api.submit_trajectory=submit
    def select(request):
        offered.append(deepcopy(request))
        value=dict(offer_id=request['offer_id'],selection_id='selection-local',option_id='speed-local',kind='speed',
            parameters={'max_rate_deg_s':5},selected_at=time.time(),expires_at=time.time()+1,
            original_proposal_sha256=request['original_proposal_sha256'],request_sha256=digest(request))
        if callback_change:callback_change(api,c,p)
        if reply_change:reply_change(value)
        return value
    def prepare(rows,*,observation,context,selection):
        prepared.append(deepcopy((rows,observation,context,selection)))
        return [dict(old[0],step_id=42),dict(old[0],step_id=43)]
    c.trajectory_alternative=select;p.select_unsubmitted_alternative=prepare
    if feedback_change:
        read=api.get_robot_observation
        def changed(*args):
            value=read(*args)
            if offered:feedback_change(api,c,p)
            return value
        api.get_robot_observation=changed
    return api,c,p,old,dispatch,offered,prepared


def test_exact_withheld_packet_becomes_new_checked_id_and_native_ack_shape():
    api,c,p,old,dispatch,offered,prepared=native_case()
    dispatch()
    assert len(api.submitted)==1 and len(api.submitted[0])==2
    assert c._trajectory['trajectory_id'].endswith('_alternative_1')
    assert c._trajectory['waypoint_count']==2
    assert prepared[0][1]['source']=='hardware'
    assert offered[0]['dispatched'] is False and offered[0]['executed_waypoints']==0
    assert 'lease_id' not in offered[0]


@pytest.mark.parametrize('change',[
    lambda api,c,p:c._stop_event.set(),
    lambda api,c,p:setattr(c,'_attempt_id','other'),
    lambda api,c,p:setattr(c,'_episode_id','other'),
    lambda api,c,p:setattr(c,'_lease_id','other'),
    lambda api,c,p:setattr(c,'_robot_id','other'),
    lambda api,c,p:setattr(api,'_base_url','https://other.invalid'),
])
def test_stop_and_source_replacement_during_owner_choice_send_nothing(change):
    api,c,p,old,dispatch,offered,prepared=native_case(callback_change=change)
    dispatch()
    assert not api.submitted and not prepared and c._trajectory is None


@pytest.mark.parametrize('field,value',[
    ('offer_id','foreign'),('original_proposal_sha256','a'*64),('request_sha256','b'*64),
    ('selected_at',float('nan')),('expires_at',0),('kind','arbitrary'),('parameters',{'joint_angles':[999]*6}),
])
def test_malformed_foreign_or_expired_selection_never_prepares_or_submits(field,value):
    api,c,p,old,dispatch,offered,prepared=native_case(reply_change=lambda row:row.update({field:value}))
    with pytest.raises(RuntimeError,match='explicit owner selection'):
        dispatch()
    assert not api.submitted and not prepared


def test_cursor_change_while_waiting_does_not_resume():
    api,c,p,old,dispatch,offered,prepared=native_case(callback_change=lambda api,c,p:api.live.update(latest_observation_step=43))
    with pytest.raises(RuntimeError,match='session changed'):dispatch()
    assert not api.submitted and not prepared


def test_selection_expiry_during_final_authoritative_read_is_not_stretched():
    def short(row):row['expires_at']=row['selected_at']+.01
    api,c,p,old,dispatch,offered,prepared=native_case(reply_change=short,
        feedback_change=lambda *_:time.sleep(.02))
    with pytest.raises(ValueError,match='expired'):dispatch()
    assert not api.submitted and not prepared


def test_selected_deadline_is_enforced_before_each_native_submit_retry(monkeypatch):
    now=[time.time()]
    monkeypatch.setattr(time,'time',lambda:now[0])
    api,c,p,old,dispatch,offered,prepared=native_case(
        reply_change=lambda row:row.update(expires_at=row['selected_at']+.05))
    original=api.submit_trajectory
    attempts=[]
    def transient(sid,episode,lease,tid,rate,rows):
        if '_alternative_' not in tid:return original(sid,episode,lease,tid,rate,rows)
        attempts.append(tid)
        now[0]+=.1
        raise OSError('inert pre-transport failure')
    api.submit_trajectory=transient
    c._submit_attempts=2
    with pytest.raises(RuntimeError,match='expired before native submission'):
        dispatch()
    assert len(attempts)==1 and not api.submitted


def test_unknown_or_moving_station_blocks_selected_alternative():
    api,c,p,old,dispatch,offered,prepared=native_case(callback_change=lambda api,c,p:api.fresh.update(mode='HOMING'))
    with pytest.raises(RuntimeError,match='feedback'):dispatch()
    assert not api.submitted and not prepared


def test_actual_robocurve_geometry_builds_owner_target_without_model_request():
    provider,points,final=prepared(.9)
    observation=dict(final,step_id=0,source='hardware',settled=True,jetson_id='yam-1')
    # Use a supported numerical gripper target through the actual geometry builder.
    request=dict(schema='native.owner_alternative.v1',attempt_id='attempt',robot_id='yam-1',session_id='session',
        episode_id='ep_test',trajectory_id='old',first_step_id=0,cadence_hz=10,
        original_proposal_sha256='a'*64,offer_id='offer',reason_code='required_rule',alternative_sequence=1,
        dispatched=False,executed_waypoints=0)
    selected=dict(offer_id='offer',selection_id='selected',option_id='target-local',kind='target',
        parameters={'targets':{'left_gripper':.7},'target_id':'target'},selected_at=time.time(),expires_at=time.time()+1,
        original_proposal_sha256='a'*64,request_sha256=digest(request))
    before=provider._calls
    result=provider.select_unsubmitted_alternative(points,observation=observation,
        context=dict(request,max_commands=3000),selection=selected)
    assert result[-1]['left_gripper']==.7 and provider._calls==before
    assert provider._pending['owner_alternative']['selected_targets']=={'left_gripper':.7}
    assert provider._pending['waypoint_count']==len(result)


def test_native_consumed_owner_selection_cannot_be_replayed():
    api,c,p,old,dispatch,offered,prepared=native_case()
    dispatch();assert len(api.submitted)==1
    c._trajectory=None
    with pytest.raises(RuntimeError,match='already consumed'):dispatch()
    assert len(api.submitted)==1


def test_selected_first_packet_retires_speculative_home_job_without_model_replan():
    from types import SimpleNamespace
    retired=[]
    def home(api,c,p):
        c._home_registered=True
        c._home_accepted_job=SimpleNamespace(discard=lambda:retired.append(True))
        c._home_validation_at=time.time()-100
        c._fresh_home=lambda *args:deepcopy(api.fresh)
        c._record_first_plan=lambda *args:(_ for _ in ()).throw(AssertionError('No new model plan'))
    api,c,p,old,dispatch,offered,prepared=native_case(callback_change=home)
    # Exercise first-step Home handling with the same authoritative cursor.
    # The existing helper fixture uses42, so remap its dispatcher to0 here.
    api.live['latest_observation_step']=0;c._command_step_id=0
    old[0]['step_id']=0
    def prepare(rows,*,observation,context,selection):
        return [dict(old[0],step_id=0)]
    p.select_unsubmitted_alternative=prepare
    observation=dict(api.fresh,episode_id=c._episode_id,lease_id=c._lease_id,step_id=0)
    c._dispatch_trajectory(lambda *_:deepcopy(old),p,'fixture',observation,c._session_id,c._episode_id,c._lease_id,0)
    assert retired==[True] and len(api.submitted)==1


def test_selected_alternative_uses_existing_cartesian_inverse_kinematics_without_model_call():
    provider,points,final=prepared(.9)
    observation=dict(final,step_id=0,source='hardware',settled=True,jetson_id='yam-1')
    _,state,_=provider._geometry.observe(observation)
    target_y=float(state[1])+.001
    request=dict(offer_id='offer',original_proposal_sha256='a'*64,episode_id='ep_test',first_step_id=0,
        cadence_hz=10,dispatched=False,executed_waypoints=0)
    choice=dict(offer_id='offer',selection_id='selected',option_id='target-local',kind='target',
        parameters={'targets':{'left_y':target_y},'target_id':'target'},selected_at=time.time(),expires_at=time.time()+1,
        original_proposal_sha256='a'*64,request_sha256=digest(request))
    before=provider._calls
    result=provider.select_unsubmitted_alternative(points,observation=observation,
        context=dict(request,max_commands=3000),selection=choice)
    _,reached,_=provider._geometry.observe({**observation,**result[-1]})
    assert abs(float(reached[1])-target_y)<.001 and provider._calls==before
    assert provider._pending['owner_alternative']['selected_targets']=={'left_y':target_y}


def test_cadence_change_while_waiting_retires_selection():
    api,c,p,old,dispatch,offered,selected=native_case(callback_change=lambda api,c,p:setattr(p,'trajectory_cadence_hz',20))
    with pytest.raises(RuntimeError,match='cadence changed'):dispatch()
    assert not api.submitted and not selected
