"""Dream-1 YAM chunks through the existing leased Session API controller."""
import base64
from copy import deepcopy
from collections import deque
import io
import json
import math
import os
from pathlib import Path
import selectors
import subprocess
import threading
import time
import uuid

from .cadence import trajectory_cadence
from .session import command_budget, MAX_COMMANDS, MAX_WAYPOINTS_PER_PACKET
from .latency_spans import journal_span
from .trajectory_provenance import (make_receipt, measured_baseline, packet_digest,
                                    source_context, validate_receipt, finite, MovingMeasuredBaseline,
                                    ExpiredMeasuredBaseline)

MODELS = {'dream': ('dreamlabs/dream-1-beta', 'Dream-1 beta'),
          'dream_flash': ('dreamlabs/dream-1-beta-flash', 'Dream-1 beta Flash')}
CAMERAS = {'top': 'overhead', 'left': 'wrist_l', 'right': 'wrist_r'}
OBSERVATION_RECOVERY_S = 5.


class DreamWorkerUnavailable(RuntimeError):
    """The prepared process was discarded; its prediction must never be reused."""
    def __init__(self, message, *, reason='worker_failure'):
        super().__init__(message)
        self.reason = reason


class DreamObservationError(ValueError):
    """Only locally authored diagnostics may be exposed in the run log."""
    def __init__(self, message, *, field, retryable=False, http_status=None, cause=None):
        super().__init__(message)
        self.field, self.retryable = field, retryable
        self.http_status, self.cause = http_status, cause


def motion_limited_waypoints(points, observation, max_step_deg, *, max_commands=MAX_COMMANDS, cadence_hz=10):
    """Retain endpoints and cap joint/gripper speed in wall time at each cadence."""
    cadence_hz = trajectory_cadence(cadence_hz)
    state_input(observation, '')
    previous = [*observation['left_joints_deg'], observation['left_gripper'],
                *observation['right_joints_deg'], observation['right_gripper']]
    first_step_id = points[0]['step_id']
    capacity = min(MAX_WAYPOINTS_PER_PACKET, max_commands - first_step_id)
    result = []
    for point in points:
        target = [*point['left_joints_deg'], point['left_gripper'],
                  *point['right_joints_deg'], point['right_gripper']]
        if not all(math.isfinite(value) for value in target):
            raise ValueError('Dream targets must convert to finite gateway angles')
        joint_delta = max(abs(target[i]-previous[i]) for i in (*range(6), *range(7, 13)))
        grip_delta = max(abs(target[i]-previous[i]) for i in (6, 13))
        steps = max(1, math.ceil(joint_delta * cadence_hz / (max_step_deg * 10)),
                    math.ceil(grip_delta * cadence_hz / 3))
        if len(result) + steps > capacity:
            raise ValueError('Motion-limited Dream path exceeds the session waypoint budget')
        for step in range(1, steps + 1):
            row = target if step == steps else [a+(b-a)*step/steps for a,b in zip(previous,target)]
            result.append(dict(step_id=first_step_id+len(result),
                left_joints_deg=row[:6], left_gripper=row[6],
                right_joints_deg=row[7:13], right_gripper=row[13]))
        previous = target
    return result


def state_input(observation, prompt):
    result = {'prompt': prompt}
    for side in ('left', 'right'):
        joints, grip = observation.get(side + '_joints_deg'), observation.get(side + '_gripper')
        field = side + '_joints_deg'
        if joints is None:
            raise DreamObservationError('Measured ' + field + ' is unavailable', field=field, retryable=True)
        if (not isinstance(joints, (list, tuple)) or len(joints) != 6
                or any(isinstance(x, bool) or not isinstance(x, (float, int)) or not math.isfinite(x) for x in joints)):
            raise DreamObservationError('Measured ' + field + ' must contain six finite numbers', field=field)
        field = side + '_gripper'
        if grip is None:
            raise DreamObservationError('Measured ' + field + ' is unavailable', field=field, retryable=True)
        if isinstance(grip, bool) or not isinstance(grip, (float, int)) or not math.isfinite(grip) or not 0 <= grip <= 1:
            raise DreamObservationError('Measured ' + field + ' must be finite and within 0..1', field=field)
        result['state.' + side + '_arm'] = [math.radians(x) for x in joints]
        result['state.' + side + '_gripper'] = [float(grip)]
    return result


def action_waypoints(action, first_step_id, *, max_commands=MAX_COMMANDS, cadence_hz=10):
    """10/20 Hz retain slowed playback; 30 Hz uses native model timing."""
    cadence_hz = trajectory_cadence(cadence_hz)
    stride = 2 if cadence_hz == 10 else 1
    chunks = [action.get(key) for key in ('q_l_chunk', 'q_r_chunk')]
    if (any(not isinstance(rows, list) or not rows or len(rows) % stride for rows in chunks)
            or len(chunks[0]) != len(chunks[1])):
        raise ValueError('Dream returned mismatched or incomplete joint chunks')
    count = len(chunks[0]) // stride
    if (type(first_step_id) is not int or first_step_id < 0 or count > MAX_WAYPOINTS_PER_PACKET
            or first_step_id + count > max_commands):
        raise ValueError('Dream chunk exceeds the session waypoint budget')
    for rows in chunks:
        if any(not isinstance(row, list) or len(row) != 7
               or any(type(x) not in (float, int) or not math.isfinite(x) for x in row)
               for row in rows):
            raise ValueError('Dream returned invalid joints or grippers')
    return [dict(step_id=first_step_id + n,
                 left_joints_deg=[math.degrees(x) for x in chunks[0][i][:6]],
                 right_joints_deg=[math.degrees(x) for x in chunks[1][i][:6]],
                 # Match Dream's robots.adapter._arm_command: smoothed grips
                 # can overshoot their normalized endpoints; physical commands cannot.
                 left_gripper=min(1., max(0., chunks[0][i][6])),
                 right_gripper=min(1., max(0., chunks[1][i][6])))
            for n, i in enumerate(range(stride - 1, len(chunks[0]), stride))]


class DreamWorker:
    supports_deferred_observer = True

    def __init__(self, python, credentials, directory, *, observer_module=None, observer_context_path=None):
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        env = {k: v for k, v in os.environ.items()
               if not k.startswith('DREAM_') and not k.startswith('YAM_WORKER_OBSERVER_')}
        for name, path in (('YAM_WORKER_OBSERVER_MODULE', observer_module),
                           ('YAM_WORKER_OBSERVER_CONTEXT', observer_context_path)):
            if path is not None:
                env[name] = str(Path(path).expanduser().resolve())
        env.update(DREAM_CREDENTIALS=str(Path(credentials).expanduser().resolve()),
                   DREAM_WORK_DIR=str(directory.resolve()), DREAM_LOG='off',
                   PYTHONUNBUFFERED='1')
        # Honor a trusted service-owned persistent cache across visitor workers.
        # Unconfigured local runs retain their private cache directory.
        env.setdefault('JAX_COMPILATION_CACHE_DIR', str((directory / 'jax').resolve()))
        self.process = subprocess.Popen([str(python), str(Path(__file__).with_name('dream_worker.py'))],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, bufsize=1, env=env)
        self.lock = threading.Lock()
        self.close_lock = threading.Lock()
        self.closed = threading.Event()

    def call(self, command, *, cancelled=lambda: False, timeout=30, **payload):
        with self.lock:
            if self.closed.is_set() or cancelled():
                raise RuntimeError('Dream request cancelled')
            try:
                self.process.stdin.write(json.dumps(dict(command=command, **payload), allow_nan=False) + '\n')
                self.process.stdin.flush()
                deadline = time.monotonic() + timeout
                with selectors.DefaultSelector() as selector:
                    selector.register(self.process.stdout, selectors.EVENT_READ)
                    while not self.closed.is_set() and not cancelled():
                        if time.monotonic() >= deadline:
                            raise RuntimeError('Dream worker timed out')
                        if selector.select(.1):
                            line = self.process.stdout.readline(2_000_001)
                            if not line or len(line) > 2_000_000:
                                raise RuntimeError('Dream worker ended or returned an invalid response')
                            response = json.loads(line)
                            if not isinstance(response, dict) or type(response.get('ok')) is not bool:
                                raise RuntimeError('Dream worker returned an invalid response')
                            return response
                raise RuntimeError('Dream request cancelled')
            except (OSError, ValueError) as error:
                raise RuntimeError('Dream worker transport failed (' + type(error).__name__ + ')') from None

    def close(self):
        with self.close_lock:
            if self.closed.is_set():
                return
            self.closed.set()
            if self.process.poll() is None:
                self.process.terminate()  # Worker releases its Dream session on SIGTERM.
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait()
            for stream in (self.process.stdin, self.process.stdout):
                try:
                    stream.close()
                except OSError:
                    pass  # A dead child may reject a buffered stdin flush.


class DreamAdapter:
    supports_runtime_steering = True

    def __init__(self, *, provider, model, credentials, python, directory,
                 camera_source, observation_source, robot_id, worker_factory=DreamWorker,
                 gateway_max_step_deg=None, worker_pool=None, calibration_source=None, run_context=None, evidence_observer=None,
                 prepare_before_queue=False):
        if type(prepare_before_queue) is not bool:
            raise ValueError('Dream preparation mode must be true or false')
        if provider not in MODELS or model != MODELS[provider][0]:
            raise ValueError('Unknown Dream checkpoint')
        self.provider_name, self.model = provider, model
        self._max_commands = MAX_COMMANDS
        self.credentials, self.python, self.directory = credentials, python, directory
        self.camera_source, self.observation_source, self.robot_id = camera_source, observation_source, robot_id
        self.worker_factory = worker_factory
        self.worker_pool = worker_pool
        self.run_context = run_context
        self.evidence_observer = evidence_observer
        self.calibration_source = calibration_source
        self._kinematics = None
        self._worker_slot = False
        self._transport_lock = threading.RLock()
        self.gateway_max_step_deg = gateway_max_step_deg
        self.max_joint_step_deg = 20.
        self.effective_joint_step_deg = min(self.max_joint_step_deg, gateway_max_step_deg) \
            if gateway_max_step_deg is not None else self.max_joint_step_deg
        self.cancelled = lambda: False
        self.refresh_observation = None
        self.interaction_sink = None
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._changed = threading.Condition()
        self._history = deque(maxlen=9)
        self._worker = None
        self._preparation = None
        self._configure_timeout = 180
        self._prepare_before_queue = prepare_before_queue
        if prepare_before_queue:
            self.prepare_before_session = self._prepare_before_session
        self._collector = None
        self._failure = None
        self._prompt = None
        self._task_prompt = None
        from .steering import SteeringInbox
        self.steering = SteeringInbox(self._interaction)
        self._commanded = None
        self._pending_commanded = None
        self.last_probe = None
        self._capture_sequence = 0
        self._history_generation = 0
        self._worker_recoveries = 0
        # Bound churn without physical progress, not ordinary session renewal
        # throughout a productive run. Keep the lifetime count for diagnostics.
        self._session_recoveries = 0
        self._session_recoveries_without_completion = 0
        self._session_recovery_limit = 3
        # A silent prediction returned no action, so nothing can be replayed.
        # Bounded per decision; a provider that stays silent still stops the run.
        self._timeout_recoveries = 0
        self._timeout_recovery_limit = 2
        self._workspace_reset_pending = False
        self._workspace_feedback = None
        self._plan_context = None
        self._pending_plan = None
        self._stale_plan_reset_pending = False
        self._stale_plan_observed_after = None
        self._stream_available = True

    def prepare_trajectory_plan(self, context):
        """Opt in to exact limiter-baseline admission, before an installed check."""
        checked = source_context(context)
        if checked['robot_id'] != self.robot_id:
            raise ValueError('Dream packet source differs from selected robot')
        with self._changed:
            self._plan_context = checked
            self._pending_plan = None

    def consume_trajectory_baseline(self, waypoints, *, first_step_id, context):
        """One admission receipt; the private packet identity remains discardable."""
        with self._changed:
            pending = self._pending_plan
            if (self._cancelled() or not isinstance(pending, dict) or pending['consumed']
                    or self._failure is not None or not self._stream_available
                    or pending['receipt']['generation'] != self._history_generation
                    or context != self._plan_context or first_step_id != context['first_step_id']):
                raise RuntimeError('Dream packet baseline is unavailable')
            now = time.time()
            validate_receipt(pending['receipt'], waypoints, context, now=now,
                             planning_observed_at=pending['receipt']['observation']['observed_at'])
            pending['consumed'] = True
            pending['admitted_at'] = pending['last_checked_at'] = now
            return deepcopy(pending['receipt'])

    def trajectory_baseline_current(self, receipt, waypoints, context):
        with self._changed:
            pending = self._pending_plan
            current = (not self._cancelled() and self._failure is None and self._stream_available
                    and isinstance(pending, dict) and pending['consumed']
                    and receipt == pending['receipt'] and context == self._plan_context
                    and receipt['generation'] == self._history_generation
                    and packet_digest(waypoints) == receipt['packet_sha256'])
            if not current:
                return False
            now = time.time()
            if not finite(now) or now < pending['last_checked_at']:
                return False
            try:
                # The receipt records a historical limiter input. Fresh hardware
                # feedback is checked against that immutable pose by the controller
                # before and after Guard; admission latency cannot age its identity.
                validate_receipt(receipt, waypoints, context, now=pending['admitted_at'],
                                 planning_observed_at=receipt['observation']['observed_at'])
            except (ValueError, TypeError, OverflowError):
                return False
            pending['last_checked_at'] = now
            return True

    def discard_unsubmitted_trajectory(self, waypoints, *, first_step_id, observation, context):
        """Discard an exact unused prediction; never replay targets or touch Home."""
        with self._changed:
            pending = self._pending_plan
            if (self._cancelled() or not isinstance(pending, dict) or not pending['consumed']
                    or self._failure is not None or not self._stream_available
                    or not isinstance(context, dict) or context.get('reason_code') != 'pre_dispatch_pose_changed'
                    or context.get('dispatched') is not False or type(context.get('executed_waypoints')) is not int
                    or context['executed_waypoints'] != 0 or type(first_step_id) is not int
                    or not isinstance(observation, dict) or type(observation.get('step_id')) is not int
                    or observation['step_id'] != first_step_id
                    or observation.get('episode_id') != pending['receipt']['source']['episode_id']
                    or observation.get('lease_id') != pending['receipt']['source']['lease_id']
                    or source_context({key: context.get(key) for key in pending['receipt']['source']}) != self._plan_context
                    or first_step_id != self._plan_context['first_step_id']
                    or pending['receipt']['generation'] != self._history_generation):
                raise RuntimeError('Dream unsubmitted packet source changed')
            now = time.time()
            if not finite(now) or now < pending['last_checked_at']:
                raise RuntimeError('Dream unsubmitted packet clock regressed')
            validate_receipt(pending['receipt'], waypoints, self._plan_context, now=pending['admitted_at'],
                             planning_observed_at=pending['receipt']['observation']['observed_at'])
            baseline = measured_baseline(observation, self.robot_id, now=now)
            if baseline['observed_at'] < pending['receipt']['observation']['observed_at']:
                raise RuntimeError('Dream unsubmitted packet clock regressed')
            # In-flight captures belong to the retired generation. A second
            # invalidation after acknowledged SDK reset requires post-reset input.
            self._pending_plan = None
            self._pending_commanded = None
            self._stale_plan_reset_pending = True
            self._stale_plan_observed_after = baseline['observed_at']
            self._history_generation += 1
            self._history.clear()
            self._stream_available = False
            self._changed.notify_all()
        return True

    def _interaction(self, kind, message, **details):
        if self.interaction_sink:
            self.interaction_sink(kind, message, **details)

    trajectory_cadence_hz = 10.0

    def configure_cadence(self, cadence_hz):
        if self._preparation is not None:
            raise ValueError('Set cadence before preparing the Dream worker')
        self.trajectory_cadence_hz = trajectory_cadence(cadence_hz)
        self._max_commands = command_budget(self.provider_name, getattr(self, "_run_duration_s", 300), self.trajectory_cadence_hz)

    def configure_run_duration(self, seconds):
        self._run_duration_s = seconds
        self._max_commands = command_budget(self.provider_name, seconds, self.trajectory_cadence_hz)

    def configure_robot_workspace(self, robot_id, *, report=None):
        from .dream_calibration import ROBOHOUSE, binding_from_report, kinematic_description
        if robot_id != self.robot_id:
            raise ValueError('Dream calibration robot differs from the selected station')
        # Preserve other stations' existing native encoder conventions.
        if report is None and self.calibration_source is None and robot_id != ROBOHOUSE:
            return
        if report is None:
            if self.calibration_source is not None:
                report = self.calibration_source()
            else:
                from .api_depth import ApiDepth
                origin = getattr(self.camera_source, 'allowed_origin', None)
                if not origin:
                    raise ValueError('Dream needs the live selected station calibration before starting')
                scheme, host, port = origin
                authority = f'[{host}]' if ':' in host else host
                api = ApiDepth(f'{scheme}://{authority}:{port}', robot_id)
                try:
                    report = json.loads(api.read('/calibration', 256_000))
                finally:
                    api.connection.close()
        binding = binding_from_report(report, robot_id)
        if self._kinematics is not None:
            if binding['fingerprint'] != self._kinematics['binding']['fingerprint']:
                raise ValueError('Selected calibration changed during this Dream run; stop and start a new run')
            return
        if self._preparation is not None:
            raise ValueError('Bind Dream calibration before preparing its solver')
        self._kinematics = kinematic_description(binding)

    def public_config(self):
        return dict(provider=self.provider_name, model=self.model, cadence_hz=self.trajectory_cadence_hz,
                    model_action_hz=30 if self.trajectory_cadence_hz == 30 else 20,
                    native_action_hz=30, observation_fps=5, observation_window=9,
                    api_key_configured=True, sdk_background_recording=False,
                    execution_mode='sequential_chunks', action_space='eef', ik_solve='traj',
                    max_joint_step_deg=self.max_joint_step_deg,
                    effective_joint_step_deg=self.effective_joint_step_deg,
                    session_recovery_limit=self._session_recovery_limit,
                    session_recovery_scope='without_completed_motion',
                    gateway_profile_step_deg=self.gateway_max_step_deg,
                    **({'preparation_before_queue': True} if self._prepare_before_queue else {}),
                    **({'kinematic_calibration': json.loads(json.dumps(self._kinematics['binding'])),
                        'model_calibration_id':self._kinematics['binding']['model_calibration_id'],
                        'calibration_id':self._kinematics['binding']['camera_calibration_id']}
                       if self._kinematics is not None else {}))

    def _cancelled(self):
        return self._stop.is_set() or self.cancelled()

    def _prepare_before_session(self, prompt):
        """Compile synthetic IK before requesting a lease or starting its clock."""
        deadline = time.monotonic() + 600
        try:
            if self._cancelled():
                raise RuntimeError('Dream preparation cancelled')
            self._interaction('model_progress',
                'Preparing Dream trajectory solvers before joining the robot queue; the run timer has not started',
                progress_type='status')
            self.configure_robot_workspace(self.robot_id)
            # Cold CPU compilation can exceed the shorter leased-setup budget.
            # No station observation, prediction or robot command runs here.
            self._configure_timeout = 360
            self._start_preparation()
            self.wait_ready(lambda: time.monotonic() >= deadline)
            self._interaction('model_progress', 'Dream trajectory solvers ready; joining the robot queue',
                              progress_type='status')
        except Exception:
            self.close_transport()
            if time.monotonic() >= deadline:
                raise RuntimeError('Dream preparation timed out before joining the robot queue') from None
            raise
        finally:
            self._configure_timeout = 180

    def start_preparation(self, cancelled):
        self.cancelled = cancelled
        # A hosted fleet may bound heavy SDK/IK processes. Do not reserve one
        # for a queued visitor. The controller activates it after lease grant,
        # allowing SDK preparation to overlap Home without occupying a queued slot.
        if self.worker_pool is None:
            self._start_preparation()

    def prepare_after_lease(self, cancelled):
        self.cancelled = cancelled
        if self._kinematics is not None:
            # A queued runner must not use the profile selected before a dashboard
            # change. Reject before prediction; never rebuild/replay a motion.
            self.configure_robot_workspace(self.robot_id)
        self._start_preparation()

    def _worker_timings(self, reply):
        allowed = {'sdk_import', 'sdk_client_init', 'sdk_configure', 'sdk_kinematics_install',
                   'sdk_observation_update', 'sdk_get_action', 'sdk_reset', 'sdk_full_preparation'}
        for row in reply.get('stage_timings') or []:
            if not isinstance(row, dict) or row.get('stage') not in allowed:
                continue
            values = [row.get('started_at'), row.get('duration_s')]
            if (row.get('status') not in {'ok', 'error'} or
                    any(type(value) not in (int, float) or not math.isfinite(value) or value < 0 for value in values)):
                continue
            if self.interaction_sink:
                try:
                    self.interaction_sink('policy_timing', 'Dream SDK stage: '+row['stage'],
                        stage=row['stage'], state='completed' if row['status']=='ok' else 'error',
                        started_at=values[0], duration_s=values[1], clock_source='sdk_worker')
                except Exception:
                    pass

    def _start_preparation(self):
        if self._preparation is not None:
            return

        def prepare():
            try:
                if self.worker_pool is not None:
                    with journal_span(self.interaction_sink, 'worker_acquisition'):
                        while not self._cancelled():
                            if self.worker_pool.acquire(timeout=.1):
                                with self._transport_lock:
                                    self._worker_slot = True
                                    if self._cancelled():
                                        self._close_worker()
                                        return
                                break
                        else:
                            return
                with self._transport_lock:
                    if self._cancelled():
                        self._close_worker()
                        return
                    with journal_span(self.interaction_sink, 'worker_start'):
                        worker = self.worker_factory(self.python, self.credentials, self.directory)
                    self._worker = worker
                self._interaction('model_progress', 'Dream is preparing trajectory solvers before motion',
                                  progress_type='status')
                with journal_span(self.interaction_sink, 'worker_configure'):
                    reply = worker.call('configure', checkpoint=self.model,
                        fully_prepare=True,
                        action_hz=30 if self.trajectory_cadence_hz == 30 else 20,
                        **({'kinematics': self._kinematics} if self._kinematics is not None else {}),
                        cancelled=self._cancelled, timeout=self._configure_timeout)
                self._worker_timings(reply)
                if not reply['ok']:
                    self._failure = 'Dream SDK setup failed (' + reply.get('error_type', 'unknown') + ')'
                    return
                ready = reply.get('result')
                if (not isinstance(ready, dict) or ready.get('fully_ready') is not True
                        or ready.get('trajectory_variants') != ['independent', 'coupled']):
                    self._failure = 'Dream trajectory solvers are not fully prepared'
                    return
                if self._kinematics is not None and (reply.get('result') or {}).get('kinematic_calibration') != self._kinematics['binding']:
                    self._failure = 'Dream worker did not confirm the selected calibration; no prediction will run'
                    return
                with self._transport_lock:
                    if self._cancelled():
                        return
                    self._ready.set()
            except Exception as error:
                self._failure = 'Dream SDK setup failed (' + type(error).__name__ + ')'
            finally:
                if self._cancelled() or self._failure:
                    self._close_worker()

        def watch():
            while not self._stop.wait(.1):
                if self.cancelled():
                    self.close_transport()
                    return

        self._preparation = threading.Thread(target=prepare, daemon=True, name='dream-sdk-setup')
        self._preparation.start()
        threading.Thread(target=watch, daemon=True, name='dream-session-cleanup').start()

    def wait_ready(self, cancelled):
        with journal_span(self.interaction_sink, 'adapter_wait_ready'):
            if self._preparation is None:
                self._start_preparation()
            waited = not self._ready.is_set()
            while not self._ready.wait(.1):
                if self._failure:
                    raise RuntimeError(self._failure)
                if cancelled() or self._cancelled():
                    raise RuntimeError('Dream preparation cancelled')
            if cancelled() or self._cancelled():
                raise RuntimeError('Dream preparation cancelled')
            return waited

    def _read_observation(self, prompt):
        try:
            raw = self.observation_source()
        except Exception as error:
            raise DreamObservationError('Station observation read failed (' + type(error).__name__ + ')',
                field='observation_source', retryable=isinstance(error, (OSError, TimeoutError, ConnectionError))) from None
        if not isinstance(raw, dict):
            raise DreamObservationError('Station observation must be an object', field='observation')
        observation = raw.get('observation') or raw.get('payload') or raw
        if not isinstance(observation, dict):
            raise DreamObservationError('Station observation must be an object', field='observation')
        if observation.get('jetson_id') != self.robot_id:
            raise DreamObservationError('Dream camera/state robot identity changed', field='jetson_id')
        observed_at = observation.get('observed_at')
        if observed_at is None:
            raise DreamObservationError('Measured observed_at is unavailable', field='observed_at', retryable=True)
        if type(observed_at) not in (float, int) or not math.isfinite(observed_at):
            raise DreamObservationError('Measured observed_at must be a finite timestamp', field='observed_at')
        age = time.time() - observed_at
        if age < -2:
            raise DreamObservationError('Measured observed_at is ahead of the local clock', field='observed_at')
        if age > 5:
            raise DreamObservationError('Dream requires fresh measured YAM state (observed_at expired)',
                                        field='observed_at', retryable=True)
        return observation, state_input(observation, prompt)

    def _capture_tick(self):
        capture_started_at, capture_started = time.time(), time.perf_counter()
        self._capture_sequence += 1
        capture_id = self._capture_sequence
        # Boundary events only for the first capture, not every 5 Hz sample.
        # The selected sample's numeric timings are retained per prediction.
        sink = self.interaction_sink if capture_id == 1 else None
        with self._changed:
            prompt = self._prompt
        state_began = time.perf_counter()
        with journal_span(sink, 'observation_read', capture_id=capture_id):
            observation, state = self._read_observation(prompt)
        state_read_s = time.perf_counter()-state_began
        observed_at = observation['observed_at']
        camera_began = time.monotonic()
        last_failure = {}
        def camera_event(kind, message, details):
            if kind == 'camera_failure':
                last_failure.update(details)
            if self.interaction_sink:
                self.interaction_sink(kind, message, **details)
        try:
            with journal_span(sink, 'camera_acquisition', capture_id=capture_id):
                frames = self.camera_source.capture_for_policy(observation, cancelled=self._cancelled,
                                                               on_event=camera_event)
        except Exception as error:
            role = last_failure.get('camera')
            detail = last_failure.get('cause')
            message = 'Dream ' + (role + ' ' if role in CAMERAS else '') + 'camera capture failed'
            message += ' (' + (str(detail) if detail else type(error).__name__) + ')'
            # The camera batch may exhaust its attempts during a short outage.
            # Keep transient/permanent classification for the collector's bounded
            # recovery window; never retry denied access or use old images.
            raise DreamObservationError(message,
                field='camera_' + role if role in CAMERAS else 'camera_capture',
                retryable=last_failure.get('retryable') is True,
                http_status=last_failure.get('http_status'), cause=detail) from None
        camera_capture_s = time.monotonic()-camera_began
        if len(frames) != 3 or {frame.name for frame in frames} != set(CAMERAS):
            raise DreamObservationError('Dream requires overhead and both wrist cameras', field='camera_roles')
        if time.time() - observed_at > 5:
            # Camera retries return a NEW complete set. Pair it with newly read
            # measured feedback instead of discarding those images with an old pose.
            state_began = time.perf_counter()
            with journal_span(sink, 'observation_refresh', capture_id=capture_id):
                observation, state = self._read_observation(prompt)
            state_read_s += time.perf_counter()-state_began
            observed_at = observation['observed_at']
            if self.interaction_sink:
                self.interaction_sink('observation_refreshed',
                    'Fresh measured feedback paired after camera recovery',
                    camera_capture_s=time.monotonic() - camera_began)
        now = time.time()
        for frame in frames:
            captured = frame.source_captured_at if frame.source_captured_at is not None else frame.received_at
            if now - captured > 5:
                raise DreamObservationError('Dream ' + frame.name + ' camera frame expired during capture',
                                            field='camera_' + frame.name, retryable=True)
            if now - captured < -2:
                raise DreamObservationError('Dream ' + frame.name + ' camera timestamp is ahead of the local clock',
                                            field='camera_' + frame.name)
        encoding_began = time.perf_counter()
        from PIL import Image
        encoded = {}
        frame_sources = {}
        for frame in frames:
            output = io.BytesIO()
            try:
                with Image.open(io.BytesIO(frame.jpeg)) as image:
                    image.convert('RGB').resize((320, 176), Image.Resampling.LANCZOS).save(output, format='JPEG', quality=85)
            except Exception as error:
                raise DreamObservationError('Dream ' + frame.name + ' camera image decoding failed ('
                    + type(error).__name__ + ')', field='camera_' + frame.name) from None
            model_camera = 'video.' + CAMERAS[frame.name]
            encoded[model_camera] = base64.b64encode(output.getvalue()).decode()
            frame_sources[model_camera] = {
                'source_captured_at_s': frame.source_captured_at,
                'received_at_s': frame.received_at,
            }
        # Keep raw encoder degrees separately from encoded model input. This
        # private copy never replaces camera/model provenance or enters the SDK.
        raw_baseline = None
        if observation.get('source') == 'hardware':
            # Collection continues while a previous packet moves. Retain raw
            # fields now; qualify only the tick actually used for a new packet.
            raw_baseline = {key: deepcopy(observation[key]) for key in
                ('jetson_id', 'robot_id', 'source', 'observed_at', 'settled', 'homed', 'mode',
                 'left_joints_deg', 'right_joints_deg', 'left_gripper', 'right_gripper') if key in observation}
            safety = observation.get('safety')
            if isinstance(safety, dict):
                raw_baseline['safety'] = {key: deepcopy(safety[key]) for key in
                    ('ok', 'estop_engaged', 'contact_count') if key in safety}
                if safety.get('active_contacts') not in (None, 0, []):
                    raw_baseline['safety']['active_contacts'] = 1
        return dict(timestamp=time.monotonic(), observed_at=observed_at, frames=encoded, observation=state,
                    raw_baseline=raw_baseline,
                    frame_sources=frame_sources,
                    capture_timing=dict(capture_id=capture_id, started_at=capture_started_at,
                        duration_s=time.perf_counter()-capture_started, state_read_s=state_read_s,
                        camera_capture_s=camera_capture_s, encoding_s=time.perf_counter()-encoding_began))

    def _collect(self):
        unavailable_since = None
        while not self._cancelled():
            started = time.monotonic()
            try:
                with self._changed:
                    generation = self._history_generation
                tick = self._capture_tick()
                with self._changed:
                    if (generation == self._history_generation and
                            tick['observation']['prompt'] == self._prompt and not self._cancelled()):
                        tick['capture_generation'] = generation
                        self._history.append(tick)
                        self._stream_available = True
                        self._changed.notify_all()
                if unavailable_since is not None and self.interaction_sink:
                    self.interaction_sink('observation_recovered', 'Dream observation feed recovered')
                unavailable_since = None
            except DreamObservationError as error:
                if self._cancelled():
                    return
                first_failure = unavailable_since is None
                if first_failure:
                    unavailable_since = time.monotonic()
                retrying = error.retryable and time.monotonic() - unavailable_since < OBSERVATION_RECOVERY_S
                with self._changed:
                    # Never use a prior sample while current feedback is unavailable.
                    self._history_generation += 1
                    self._history.clear()
                    self._pending_plan = None
                    self._stream_available = False
                if self.interaction_sink and (first_failure or not retrying):
                    self.interaction_sink('observation_retry' if retrying else 'observation_failure',
                        'Dream observation unavailable: ' + str(error),
                        field=error.field, retrying=retrying, recovery_window_s=OBSERVATION_RECOVERY_S,
                        http_status=error.http_status, cause=error.cause)
                with self._changed:
                    # Retain the diagnosis before waking a consumer that may
                    # immediately stop the lease and destroy this adapter.
                    if not retrying:
                        self._failure = 'Dream observation capture failed: ' + str(error)
                        if error.retryable:
                            self._failure += ' (recovery timed out)'
                    self._changed.notify_all()
                if not retrying:
                    return
            except Exception as error:
                if not self._cancelled():
                    with self._changed:
                        self._history_generation += 1
                        self._history.clear()
                        self._pending_plan = None
                        self._stream_available = False
                    self._interaction('observation_failure', 'Dream observation capture failed',
                                      field='observation', cause=type(error).__name__)
                    with self._changed:
                        self._failure = 'Dream observation capture failed (' + type(error).__name__ + ')'
                        self._changed.notify_all()
                return
            self._stop.wait(max(0, .2 - (time.monotonic() - started)))

    def _wait_for_ticks(self, not_before=None, observed_after=None, limiter_generation=None, *, deadline=None):
        if deadline is None:
            deadline = time.monotonic() + OBSERVATION_RECOVERY_S
        waiting = False
        with self._changed:
            while True:
                if self._failure:
                    raise RuntimeError(self._failure)
                if self._cancelled():
                    raise RuntimeError('Dream cancelled')
                if limiter_generation is not None and self._history_generation != limiter_generation:
                    raise RuntimeError('Dream limiter capture generation changed')
                if limiter_generation is not None and time.monotonic() >= deadline:
                    raise RuntimeError('Dream limiter requires fresh settled hardware feedback; packet refused')
                ticks = [tick for tick in self._history
                         if observed_after is None or tick['observed_at'] >= observed_after]
                if (ticks and time.time() - ticks[-1]['observed_at'] <= 5
                        and (not_before is None or ticks[-1]['timestamp'] >= not_before)):
                    if limiter_generation is None:
                        return ticks
                    # A capture can finish after completion while its state read
                    # predates completion. Never look back for an older idle pose.
                    latest = self._history[-1]
                    if latest is ticks[-1] and self._stream_available:
                        if latest.get('capture_generation') != limiter_generation:
                            raise RuntimeError('Dream limiter capture generation changed')
                        try:
                            measured_baseline(latest.get('raw_baseline'), self.robot_id, now=time.time())
                        except (MovingMeasuredBaseline, ExpiredMeasuredBaseline):
                            pass
                        else:
                            if waiting:
                                self._interaction('model_progress', 'Dream received fresh settled hardware feedback',
                                                  progress_type='status')
                            return ticks
                if limiter_generation is not None:
                    if not waiting:
                        waiting = True
                        self._interaction('model_progress', 'Dream waiting for settled hardware feedback before motion',
                                          progress_type='status')
                self._changed.wait(.1)

    def _recover_worker(self, first_step_id, reason):
        recover = getattr(self._worker, 'recover', None)
        if self._worker_recoveries or not callable(recover) or self._cancelled():
            raise DreamWorkerUnavailable('Dream worker recovery is unavailable')
        self._worker_recoveries += 1
        if self.interaction_sink:
            self.interaction_sink('worker_recovery', 'Dream worker is recovering; motion is paused',
                                  state='started', attempt=1, first_step_id=first_step_id, reason=reason)
            self.interaction_sink('model_progress', 'Dream worker is recovering; motion is paused',
                                  progress_type='status')
        try:
            recover(checkpoint=self.model, cancelled=self._cancelled)
            if self._cancelled():
                raise RuntimeError('Dream worker recovery cancelled')
            if self._kinematics is not None:
                self.configure_robot_workspace(self.robot_id)
                reply = self._worker.call('configure', checkpoint=self.model,
                    fully_prepare=True,
                    action_hz=30 if self.trajectory_cadence_hz == 30 else 20,
                    kinematics=self._kinematics, cancelled=self._cancelled, timeout=180)
                self._worker_timings(reply)
                ready = reply.get('result')
                if (reply.get('ok') is not True or not isinstance(ready, dict)
                        or ready.get('fully_ready') is not True
                        or ready.get('trajectory_variants') != ['independent', 'coupled']
                        or ready.get('kinematic_calibration') != self._kinematics['binding']):
                    raise DreamWorkerUnavailable('Recovered Dream worker did not confirm the selected calibration')
            # Revalidate the SAME lease, completed step and idle executor before
            # requesting another prediction. No failed request/action is replayed.
            if callable(self.refresh_observation):
                self.refresh_observation()
            fresh, _ = self._read_observation(self._prompt)
            with self._changed:
                self._history_generation += 1
                self._history.clear()
                self._pending_plan = None
                self._stream_available = False
                self._commanded = self._pending_commanded = None
                # Compare feedback timestamps only with that same source's
                # watermark, never order a robot clock against the server clock.
                observed_after = fresh['observed_at']
            if self.interaction_sink:
                self.interaction_sink('worker_recovery', 'Dream worker recovered; collecting fresh inputs',
                                      state='completed', attempt=1, first_step_id=first_step_id)
                self.interaction_sink('model_progress', 'Dream worker recovered; collecting fresh inputs',
                                      progress_type='status')
            return observed_after
        except Exception:
            if self.interaction_sink:
                self.interaction_sink('worker_recovery', 'Dream worker recovery ended',
                                      state='failed', attempt=1, first_step_id=first_step_id)
            raise

    def _observe_evidence(self, layer, waypoints, context):
        if self.evidence_observer is None:
            return
        try:
            # Optional service capture gets actual calculated values, never a
            # mutable reference into the native plan or a public event payload.
            detached = json.loads(json.dumps(dict(layer=layer, waypoints=waypoints,
                first_step_id=context['first_step_id'], context=context), allow_nan=False))
            self.evidence_observer(detached)
        except BaseException:
            pass  # Observation is optional; it cannot enforce or rewrite motion.

    def _prediction_context(self, observation, first_step_id):
        context = {}
        if callable(self.run_context):
            try:
                supplied = self.run_context()
                if isinstance(supplied, dict):
                    for key in ('attempt_id', 'session_id', 'episode_id', 'robot_id'):
                        value = supplied.get(key)
                        if isinstance(value, str) and 0 < len(value) <= 160:
                            context[key] = value
            except BaseException:
                pass
        context.update(call_id=uuid.uuid4().hex, first_step_id=first_step_id,
                       robot_id=self.robot_id, model=self.model, cadence_hz=self.trajectory_cadence_hz)
        stamp = observation.get('observed_at')
        if type(stamp) in (int, float) and math.isfinite(stamp):
            context['observed_at'] = stamp
        if observation.get('source') in ('hardware', 'simulation'):
            context['source'] = observation['source']
        return context

    def build_trajectory(self, prompt, observation, first_step_id):
        if self._cancelled():
            raise RuntimeError('Dream cancelled')
        with self._changed:
            self._pending_plan = None
        if self._kinematics is not None:
            with journal_span(self.interaction_sink, 'calibration_check', first_step_id=first_step_id):
                self.configure_robot_workspace(self.robot_id)
        if self._preparation is None:
            self.start_preparation(self.cancelled)
        self.wait_ready(self._cancelled)
        with self._changed:
            changed = self._task_prompt is not None and self._task_prompt != prompt
            if self._task_prompt != prompt:
                self._history.clear()
                self._task_prompt = prompt
                self._prompt = prompt
        if changed:
            self._worker.call('reset', cancelled=self._cancelled)
            self._commanded = self._pending_commanded = None
            self._workspace_reset_pending = False
            self._workspace_feedback = None
        observed_after = None
        if self._stale_plan_reset_pending:
            try:
                reset = self._worker.call('reset', cancelled=self._cancelled)
            except BaseException:
                raise RuntimeError('Dream could not confirm unsubmitted prediction reset') from None
            if self._cancelled() or not isinstance(reset, dict) or reset.get('ok') is not True:
                raise RuntimeError('Dream could not confirm unsubmitted prediction reset')
            with self._changed:
                self._history_generation += 1
                self._history.clear()
                self._stream_available = False
                self._commanded = self._pending_commanded = None
                observed_after = math.nextafter(self._stale_plan_observed_after, math.inf)
                self._stale_plan_reset_pending = False
                self._stale_plan_observed_after = None
        if self._workspace_reset_pending:
            # SDK 1.0.0 reset_episode clears its action smoother and frame window
            # (docs/refs/dreamlabs/client.md). Run between predictions, never in
            # the controller event callback or concurrently with get_action.
            reset = self._worker.call('reset', cancelled=self._cancelled)
            if reset.get('ok') is not True:
                raise RuntimeError('Dream could not reset workspace-recovery action history')
            with self._changed:
                self._history_generation += 1
                self._history.clear()
                self._stream_available = False
                self._commanded = self._pending_commanded = None
                self._workspace_reset_pending = False
            if callable(self.refresh_observation):
                self.refresh_observation()
        if self._collector is None:
            self._collector = threading.Thread(target=self._collect, daemon=True, name='dream-camera-history')
            self._collector.start()
        began = time.monotonic()
        deadline = began + 600
        session_recoveries = 0
        timeout_recoveries = 0
        while True:
            # Require a new camera tick for this decision; never reuse an old snapshot.
            with journal_span(self.interaction_sink, 'observation_wait', first_step_id=first_step_id):
                ticks = self._wait_for_ticks(began, observed_after)
            if self._cancelled():
                raise RuntimeError('Dream cancelled')
            if self._plan_context is not None:
                with self._changed:
                    if (self._failure is not None or not self._stream_available
                            or not ticks or any(tick.get('capture_generation') != self._history_generation for tick in ticks)
                            or (observed_after is not None and ticks[-1]['observed_at'] < observed_after)):
                        raise RuntimeError('Dream prediction requires the current fresh capture generation')
                    prediction_generation = self._history_generation
            update = self.steering.include_prompt(prompt)
            with self._changed:
                if update is not None:
                    self._prompt = update
                active_prompt = self._prompt
                if self._workspace_feedback:
                    active_prompt += '\nController workspace feedback: ' + self._workspace_feedback
            # SDK 1.0.0 set_observation replaces the prompt without resetting
            # its session or frame window (docs/refs/dreamlabs/client.md).
            # Copy ticks: the collector and previous request receipts retain
            # their actual capture-time values while this request gets guidance.
            ticks = [dict(tick, observation=dict(tick['observation'], prompt=active_prompt))
                     for tick in ticks]
            capture_timing = ticks[-1].get('capture_timing')
            if self.interaction_sink and capture_timing:
                try:
                    self.interaction_sink('policy_timing', 'Dream input capture timing',
                        stage='selected_observation_capture', state='completed', **capture_timing)
                except Exception:
                    pass
            prediction_context = self._prediction_context(observation, first_step_id)
            try:
                with journal_span(self.interaction_sink, 'worker_predict', first_step_id=first_step_id,
                                  call_id=prediction_context['call_id']):
                    reply = self._worker.call('predict', ticks=ticks, commanded=self._commanded,
                                              first_step_id=first_step_id,
                                              observer_context=prediction_context,
                                              cancelled=self._cancelled)
            except DreamWorkerUnavailable as error:
                observed_after = self._recover_worker(first_step_id, error.reason)
                began = time.monotonic()
                continue
            self._worker_timings(reply)
            if self._cancelled():
                raise RuntimeError('Dream prediction cancelled; result discarded')
            if reply['ok']:
                # A collection failure during inference must not dispatch a late reply.
                if self._plan_context is not None:
                    # Keep the SDK's rolling motion history. Only the limiter
                    # baseline must follow this reconciled completion watermark.
                    limiter_after = observation['observed_at']
                    limiter_deadline = time.monotonic() + OBSERVATION_RECOVERY_S
                    if observed_after is not None:
                        limiter_after = max(limiter_after, observed_after)
                    latest = self._wait_for_ticks(None, limiter_after, prediction_generation,
                                                  deadline=limiter_deadline)[-1]
                else:
                    latest = self._wait_for_ticks()[-1]
                if self.steering.pending():
                    # Nothing from this prediction was dispatched. Keep the
                    # completed command anchor, or measured pose on the first
                    # decision, so an unused prediction cannot anchor smoothing.
                    if self._commanded is None:
                        measured = latest['observation']
                        self._commanded = {
                            key: list(measured['state.' + side + '_arm'])
                                 + list(measured['state.' + side + '_gripper'])
                            for key, side in (('q_l_chunk', 'left'), ('q_r_chunk', 'right'))}
                    self._interaction('model_progress',
                        'Dream prediction discarded; requesting a fresh prediction with newer steering',
                        progress_type='status', first_step_id=first_step_id)
                    if callable(self.refresh_observation):
                        self.refresh_observation()
                    began = time.monotonic()
                    continue
                result = reply['result']
                nominal = action_waypoints(result['action'], first_step_id, max_commands=self._max_commands,
                                           cadence_hz=self.trajectory_cadence_hz)
                self._observe_evidence('nominal_waypoints', nominal, prediction_context)
                measured = latest['observation']
                baseline = {side+'_joints_deg': [math.degrees(value) for value in measured['state.'+side+'_arm']]
                            for side in ('left', 'right')}
                baseline.update({side+'_gripper': measured['state.'+side+'_gripper'][0] for side in ('left','right')})
                if self._plan_context is not None:
                    # Conversion/evidence collection and scheduling can outlive
                    # a tick that was fresh when the earlier wait returned.
                    # Requalify at use, and only reacquire feedback: never call
                    # the model again or repeat an accepted motion packet.
                    while True:
                        latest = self._wait_for_ticks(None, limiter_after, prediction_generation,
                                                      deadline=limiter_deadline)[-1]
                        try:
                            baseline = measured_baseline(latest.get('raw_baseline'), self.robot_id, now=time.time())
                            points = motion_limited_waypoints(nominal, baseline, self.effective_joint_step_deg,
                                max_commands=self._max_commands, cadence_hz=self.trajectory_cadence_hz)
                            measured_baseline(latest.get('raw_baseline'), self.robot_id, now=time.time())
                        except ExpiredMeasuredBaseline:
                            limiter_after = math.nextafter(latest['observed_at'], math.inf)
                            continue
                        if time.monotonic() >= limiter_deadline:
                            raise RuntimeError('Dream limiter requires fresh settled hardware feedback; packet refused')
                        break
                else:
                    points = motion_limited_waypoints(nominal, baseline, self.effective_joint_step_deg, max_commands=self._max_commands,
                                                      cadence_hz=self.trajectory_cadence_hz)
                if self._plan_context is not None:
                    with self._changed:
                        generation = latest.get('capture_generation')
                        if (generation != self._history_generation or generation != prediction_generation
                                or self._failure is not None or not self._stream_available or self._cancelled()):
                            raise RuntimeError('Dream limiter capture generation changed')
                        receipt = make_receipt(points, latest.get('raw_baseline'), self._plan_context, generation)
                        self._pending_plan = dict(receipt=receipt, consumed=False)
                self._observe_evidence('motion_limited_waypoints', points, prediction_context)
                self._pending_commanded = {
                    key: [math.radians(value) for value in points[-1][side + '_joints_deg']]
                         + [points[-1][side + '_gripper']]
                    for key, side in (('q_l_chunk', 'left'), ('q_r_chunk', 'right'))}
                grippers = [row[6] for key in ('q_l_chunk', 'q_r_chunk') for row in result['action'][key]]
                self.last_probe = dict(timing=result.get('timing'), frame_window=len(ticks),
                    model_rows=len(result['action']['q_l_chunk']), waypoint_count=len(points),
                    nominal_waypoint_count=len(nominal), inserted_waypoints=len(points)-len(nominal),
                    motion_cap_deg_per_100ms=self.max_joint_step_deg,
                    effective_motion_cap_deg_per_100ms=self.effective_joint_step_deg,
                    raw_gripper_range=[min(grippers), max(grippers)],
                    gripper_values_clipped=sum(not 0 <= grip <= 1 for grip in grippers))
                if self.interaction_sink:
                    self.interaction_sink('model_timing', 'Dream joint chunk received', **self.last_probe)
                return points
            diagnostics = {key: reply.get(key) for key in ('error_type', 'code', 'reason', 'retryable',
                           'phase', 'protocol_category', 'http_status', 'cause_type', 'cause_family',
                           'cause_errno', 'cause_reason', 'transport_stage', 'protocol_trace',
                           'http_connection_policy', 'timing')}
            if (reply.get('error_type') == 'DreamSessionExpired' and reply.get('code') == 'DA-0001'
                    and session_recoveries == 0):
                if self._session_recoveries_without_completion >= self._session_recovery_limit:
                    self._interaction('model_failure',
                        'Dream model session recovery limit reached; motion planning stopped',
                        reason='session_recovery_limit',
                        session_recoveries_total=self._session_recoveries,
                        session_recoveries_without_completion=self._session_recoveries_without_completion,
                        session_recovery_limit=self._session_recovery_limit,
                        first_step_id=first_step_id)
                    raise RuntimeError('Dream model session recovery limit reached')
                # The SDK adopted the replacement and discarded its action.
                # Request once from NEW input; keep robot lease, Home and step IDs.
                session_recoveries += 1
                self._session_recoveries += 1
                self._session_recoveries_without_completion += 1
                if self.interaction_sink:
                    replacement_reason = {
                        'expired': 'session expired',
                        'unknown': 'session not recognized',
                        'serve_died': 'model worker lost',
                    }.get(reply.get('reason'), 'reason unavailable')
                    self.interaction_sink('model_progress',
                        'Dream model session was replaced (' + replacement_reason + '); requesting a fresh prediction',
                        progress_type='status', recovery_attempt=session_recoveries,
                        session_recoveries_total=self._session_recoveries,
                        session_recoveries_without_completion=self._session_recoveries_without_completion,
                        session_recovery_limit=self._session_recovery_limit, **diagnostics)
                began = time.monotonic()
                continue
            if (reply.get('error_type') == 'DreamTimeout' and reply.get('phase') == 'predict'
                    and timeout_recoveries < self._timeout_recovery_limit and time.monotonic() < deadline):
                # SDK 1.0.0 drops the connection before DreamTimeout propagates
                # and returns no action (docs/refs/dreamlabs/client.md), so no
                # motion exists to replay. Ask again from a NEW camera/state
                # tick; keep the robot lease, Home and step IDs. The arms hold.
                timeout_recoveries += 1
                self._timeout_recoveries += 1
                if self.interaction_sink:
                    self.interaction_sink('model_progress',
                        'Dream model did not answer in time; requesting a fresh prediction',
                        progress_type='status', recovery_attempt=timeout_recoveries,
                        timeout_recoveries_total=self._timeout_recoveries,
                        timeout_recovery_limit=self._timeout_recovery_limit, **diagnostics)
                began = time.monotonic()
                continue
            if reply.get('reason') != 'pool_warming' or time.monotonic() >= deadline:
                if self.interaction_sink:
                    self.interaction_sink('model_failure', 'Dream prediction request failed', **diagnostics)
                detail = '; '.join(str(diagnostics[key]) for key in
                                   ('code', 'error_type', 'reason', 'protocol_category') if diagnostics[key])
                if diagnostics['http_status'] is not None:
                    detail += '; HTTP ' + str(diagnostics['http_status'])
                for key in ('cause_type', 'transport_stage'):
                    if diagnostics[key]:
                        detail += '; ' + diagnostics[key]
                raise RuntimeError('Dream request failed (' + (detail or 'unknown error') + ')')
            delay = reply.get('retry_after_s')
            delay = max(1, float(delay)) if type(delay) in (int, float) and math.isfinite(delay) else 5
            if self.interaction_sink:
                self.interaction_sink('model_progress', 'Dream model is warming', progress_type='status')
            until = time.monotonic() + delay
            while time.monotonic() < until:
                if self._cancelled():
                    raise RuntimeError('Dream warming cancelled')
                self._stop.wait(min(.1, until - time.monotonic()))
            began = time.monotonic()

    def trajectory_completed(self, observation, waypoint_count):
        # The runner calls this only after gateway completion. Measured lag can
        # resemble an earlier noisy row; the SDK needs the actual final target.
        self._commanded, self._pending_commanded = self._pending_commanded, None
        # Only the controller's confirmed completion replenishes this budget.
        # Prediction, acceptance, steering and failed motion cannot do so.
        self._session_recoveries_without_completion = 0
        self._pending_plan = None
        self._plan_context = None

    def trajectory_adjusted(self, details):
        # Acceptance is not completion: keep the corrected anchor pending until
        # measured completion, and discard the SDK's nominal blending next time.
        self._pending_plan = None
        self._plan_context = None
        self._pending_commanded = {
            key: [math.radians(value) for value in details[side + '_joints_deg']]
                 + [details[side + '_gripper']]
            for key, side in (('q_l_chunk', 'left'), ('q_r_chunk', 'right'))}
        self._workspace_reset_pending = True
        self._workspace_feedback = ('Reached ' + ', '.join(details.get('boundary_limits') or details.get('boundaries') or ['workspace boundary'])
            + '; controller executed a validated replacement inside the existing boundary. '
              'Use fresh measured state and choose an in-bounds target.'
            + (' Requested orientation was relaxed.' if details.get('orientation_relaxed') else ''))

    def trajectory_failed(self, code, message, waypoint_count, *, feedback=None):
        self._pending_plan = None
        self._plan_context = None
        self._commanded = self._pending_commanded = None
        self._workspace_reset_pending = True
        boundaries = ', '.join((feedback or {}).get('boundary_limits') or (feedback or {}).get('boundaries') or [code])
        self._workspace_feedback = (f'{boundaries}: {message}. Packet stopped after {waypoint_count} waypoints; '
            'remaining actions were discarded. Use fresh measured state and revise the target; do not replay the packet.')

    def close_transport(self):
        self._stream_available = False
        self._pending_plan = None
        self._plan_context = None
        self._stop.set()
        with self._changed:
            self._changed.notify_all()
        self._close_worker()

    def _close_worker(self):
        with self._transport_lock:
            self._ready.clear()
            if self._worker:
                self._worker.close()
            if self._worker_slot:
                self._worker_slot = False
                self.worker_pool.release()
