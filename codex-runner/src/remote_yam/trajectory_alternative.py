"""Optional owner-selected recovery of a locally withheld native trajectory.

This module has no robot transport, policy, camera or prediction implementation.
Only a trusted local pre-submit adapter can attest a packet was never submitted.
A remote HTTP error cannot manufacture this exception or resume a stopped run.
"""
from copy import deepcopy
import hashlib
import json
import math
import re

from .cadence import trajectory_cadence
from .session import SCHEMA_VERSION, SessionAPIError, _trajectory_waypoints

TOKEN = re.compile(r'[A-Za-z0-9_.:-]{1,160}')
HEX = re.compile(r'[a-f0-9]{64}')
MAX_OWNER_ALTERNATIVES = 2


def digest(value):
    raw=json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()
    if len(raw)>1024*1024:raise ValueError('Alternative context exceeds its size budget')
    return hashlib.sha256(raw).hexdigest()


def packet_digest(session,episode,lease,trajectory,cadence,waypoints,joint_counts=(6,6)):
    return digest(dict(schema_version=SCHEMA_VERSION,session_id=session,episode_id=episode,lease_id=lease,
        trajectory_id=trajectory,cadence_hz=trajectory_cadence(cadence),
        waypoints=_trajectory_waypoints(waypoints,joint_counts)))


class UnsubmittedTrajectory(SessionAPIError):
    """Trusted local pre-transport refusal, carrying no lease/capability values."""
    def __init__(self, packet_sha256, offer_id, reason_code):
        if (not isinstance(packet_sha256,str) or not HEX.fullmatch(packet_sha256)
                or not isinstance(offer_id,str) or not TOKEN.fullmatch(offer_id)
                or not isinstance(reason_code,str) or not TOKEN.fullmatch(reason_code)):
            raise ValueError('Invalid local withheld-trajectory identity')
        super().__init__('The packet was withheld. An owner-selected alternative is available.',
                         code='local_trajectory_withheld',status=409)
        self.packet_sha256,self.offer_id,self.reason_code=packet_sha256,offer_id,reason_code


def validate_selection(value, request, *, now):
    required={'offer_id','selection_id','option_id','kind','parameters','selected_at','expires_at',
              'original_proposal_sha256','request_sha256'}
    if (not isinstance(value,dict) or set(value)!=required or not isinstance(request,dict)
            or type(now) not in (int,float) or not math.isfinite(now)):
        raise ValueError('Owner selection is unavailable')
    digest(value)
    if (any(not isinstance(value[k],str) or not TOKEN.fullmatch(value[k])
            for k in ('offer_id','selection_id','option_id'))
            or value['kind'] not in ('speed','target') or not isinstance(value['parameters'],dict)
            or value['offer_id']!=request.get('offer_id')
            or value['original_proposal_sha256']!=request.get('original_proposal_sha256')
            or value['request_sha256']!=digest(request)
            or any(type(value[k]) not in (int,float) or not math.isfinite(value[k])
                   for k in ('selected_at','expires_at'))
            or not value['selected_at']<=now<=value['expires_at']
            or value['expires_at']-value['selected_at']>30):
        raise ValueError('Owner selection changed, expired or belongs to another proposal')
    if value['kind']=='speed':
        rate=value['parameters'].get('max_rate_deg_s')
        if (set(value['parameters'])!={'max_rate_deg_s'} or type(rate) not in (int,float)
                or not math.isfinite(rate) or not 0<rate<=200):
            raise ValueError('Selected joint speed is unsupported')
    else:
        parameters=value['parameters']
        names={side+'_'+axis for side in ('left','right') for axis in ('x','y','z','yaw','pitch','roll','gripper')}
        targets=parameters.get('targets')
        if (set(parameters)!={'targets','target_id'}
                or not isinstance(parameters.get('target_id'),str) or not TOKEN.fullmatch(parameters['target_id'])
                or not isinstance(targets,dict) or not 1<=len(targets)<=14 or set(targets)-names
                or any(type(v) not in (int,float) or not math.isfinite(v) for v in targets.values())):
            raise ValueError('Selected numerical target is unsupported')
    return deepcopy(value)
