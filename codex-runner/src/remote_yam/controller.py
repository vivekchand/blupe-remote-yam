"""Lease-aware event loop for the canonical YAM Session API v1 contract."""

from __future__ import annotations

import math
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from pathlib import Path
import uuid
from typing import Any, Mapping

from .home_scene_startup import HomeSceneStartup
from .run_changes import snapshot as run_configuration
from .ik import IKSolver, parse_observation
from .feedback import feedback_decision, feedback_fields
from .providers import PolicyComplete, ProviderAdapter
from .interactions import InteractionLog
from .latency_spans import journal_span
from .cadence import trajectory_cadence
from .trajectory_alternative import (UnsubmittedTrajectory, packet_digest as alternative_packet_digest,
    validate_selection, MAX_OWNER_ALTERNATIVES)
from .session import command_budget, MAX_COMMANDS, MAX_WAYPOINTS_PER_PACKET, SCHEMA_VERSION, TERMINAL_STATES, SessionAPI, SessionAPIError, SessionEventStream


FEEDBACK_WAIT_S = 5.0
FEEDBACK_POLL_S = 0.5
MAX_POSE_REPLANS = 2


class RunnerController(HomeSceneStartup):
    def __init__(
        self,
        session_api: SessionAPI,
        ik_solver: IKSolver | None = None,
        submit_attempts: int = 2,
        robot_id: str = "yam-1",
        hardware_control_enabled: bool = True,
        recording_root: Path | None = None,
        joint_counts=(6,6),
        share_conversation: bool = True,
        trajectory_decision=None,
        trajectory_alternative=None,
    ) -> None:
        self.trajectory_decision = trajectory_decision
        self.trajectory_alternative = trajectory_alternative
        self._owner_alternative_attempt = None
        self._owner_alternative_consumed = set()
        self._home_plan = None
        self._home_registered = False
        self._home_sample_recorded = False
        self._home_accepted_scene = None
        self._home_accepted_job = None
        self._share_conversation = share_conversation
        self._run_share_conversation = False
        self._source_conversation_attempt_id = None
        self._conversation_publisher = None
        self._session_api = session_api
        self._joint_counts = joint_counts
        self._ik_solver = ik_solver or IKSolver(joint_counts=joint_counts)
        self._submit_attempts = max(1, submit_attempts)
        self._robot_id = robot_id
        self._hardware_control_enabled = hardware_control_enabled
        self._execution_blocked_reason = None
        self._lock = threading.RLock()
        self._join_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._events: SessionEventStream | None = None
        self._provider: ProviderAdapter | None = None
        self._steering_inbox = None
        self._prompt = ""
        self._attempt_id: str | None = None
        self._session_id: str | None = None
        self._episode_id: str | None = None
        self._lease_id: str | None = None
        self._command_step_id = 0
        self._status = "idle"
        self._analytics_run = None
        self._queue_position: int | None = None
        self._last_event_type: str | None = None
        self._heartbeat_seen = False
        self._episode: dict[str, Any] | None = None
        self._last_model_command: dict[str, Any] | None = None
        self._last_observation: dict[str, Any] | None = None
        self._monitor_observation: dict[str, Any] | None = None
        self._queue_snapshot: dict[str, Any] | None = None
        self._return_to_rest_requested = False
        self._operator_requested = False
        self._error: str | None = None
        self._deadline_cancelled_session: str | None = None
        self._command_limit = MAX_COMMANDS
        self._safety_error: dict[str, Any] | None = None
        self._run_events: list[dict[str, Any]] = []
        self._submitted_step_ids: list[int] = []
        self._packets_submitted = 0
        self._first_call_wander = False
        self._trajectory: dict[str, Any] | None = None
        self._last_completed_trajectory_result: dict[str, Any] | None = None
        self._workspace_feedback = None
        self._workspace_replan_not_before = 0.
        self._run_metrics = dict(model_s=0.0, execution_s=0.0, left_path_m=0.0, right_path_m=0.0, model_calls=0, execution_packets=0, accepted_packets=0, distance_waypoints=0, confirmed_waypoints=0)
        self._run_configuration = None
        self._step_timings: list[dict[str, Any]] = []
        self._last_step_completed_monotonic: float | None = None
        self._latency: dict[str, dict[str, float | int]] = {}
        self._last_action_submitted_monotonic: float | None = None
        self._last_latency_log_monotonic = time.monotonic()
        self._feedback_checks: list[dict[str, Any]] = []
        self._recording_root = recording_root
        self._interactions = InteractionLog()
        listener = getattr(self._session_api, 'set_contact_listener', None)
        if callable(listener):
            listener(self._record_server_contact)

    def join(self, provider: ProviderAdapter, prompt: str, run_duration_s: int = 300) -> dict[str, Any]:
        with self._join_lock:
            with self._lock:
                if self._status in {"queued", "preparing", "running"}:
                    return self.status()
            return self._join_new(provider, prompt, run_duration_s)

    def _join_new(self, provider: ProviderAdapter, prompt: str, run_duration_s: int = 300, *, prepared=False) -> dict[str, Any]:
        with self._lock:
            if prepared and (self._stop_event.is_set() or self._provider is not provider):
                raise RuntimeError("Run preparation cancelled before joining the queue")
            if self._status in {"queued", "preparing", "running"} and not (prepared and self._status == "preparing"):
                raise RuntimeError("Runner is already active")
            if not prompt.strip():
                raise ValueError("Prompt is required")
            if not prepared:
                self._stop_event.clear()
                self._attempt_id = uuid.uuid4().hex
            self._error = None
            self._safety_error = None
            self._deadline_cancelled_session = None
            previous_home = self._home_plan
            self._home_plan = None
            self._home_registered = False
            self._home_disabled = False
            self._home_sample_recorded = False
            self._home_accepted_scene = None
            self._home_accepted_job = None
            self._home_next_poll = 0
        # HomePlan.close joins its worker; do not hold the controller state lock.
        if previous_home is not None:
            previous_home.close(cancel=True)
        configure_workspace = getattr(provider, 'configure_robot_workspace', None)
        if callable(configure_workspace):
            configure_workspace(self._robot_id)
        admission = getattr(provider, 'validate_session_admission', None)
        if callable(admission):
            admission(self._session_api)
        cadence_hz = trajectory_cadence(getattr(provider, "trajectory_cadence_hz", 10))
        self._command_limit = command_budget(getattr(provider, 'provider_name', ''), run_duration_s, cadence_hz)
        configure_duration = getattr(provider, 'configure_run_duration', None)
        if getattr(provider, 'provider_name', '') in ('dream', 'dream_flash') and callable(configure_duration):
            configure_duration(run_duration_s)
        duration_options = {}
        if cadence_hz != 10:
            duration_options["cadence_hz"] = cadence_hz
        if run_duration_s != 300:
            duration_options['run_duration_s'] = run_duration_s
        # Extended Dream runs carry their provider through admission and the
        # native deadline validator. Shorter runs retain the existing wire shape.
        if run_duration_s > 600 and getattr(provider, 'provider_name', None) in ('dream', 'dream_flash'):
            duration_options['provider'] = provider.provider_name
        with self._lock:
            if prepared and (self._stop_event.is_set() or self._provider is not provider):
                raise RuntimeError('Run preparation cancelled before queue admission')
        created = self._session_api.create_session(prompt, **duration_options)
        session_id = str(created["session_id"])
        if prepared and (self._stop_event.is_set() or self._provider is not provider):
            self._session_api.stop_session(session_id, reason='preparation_cancelled')
            raise RuntimeError('Run preparation cancelled while joining the queue')
        events = None
        try:
            events = self._session_api.open_events(session_id)
            with self._lock:
                if prepared and (self._stop_event.is_set() or self._provider is not provider):
                    raise RuntimeError('Run preparation cancelled while opening the session')
                # Status polling continues during the WebSocket handshake. Publish the
                # new clock together with its session/state, never with an old terminal state.
                self._run_duration_s = run_duration_s
                self._run_started_at = created.get("run_started_at")
                self._run_ended_at = None
                self._analytics_run = {"run_id": uuid.uuid4().hex, "execution_confirmed": False,
                                       "provider": provider.public_config().get("provider"),
                                       "model": provider.public_config().get("model")}
                self._provider = provider
                self._steering_inbox = None
                if hasattr(provider, 'cancelled'):
                    provider.cancelled = lambda: self._provider_cancelled(provider)
                self._run_configuration = run_configuration(provider, prompt, run_duration_s)
                self._prompt = prompt
                self._session_id = session_id
                self._episode_id = created.get("episode_id")
                self._lease_id = None
                self._command_step_id = 0
                self._packets_submitted = 0
                self._first_call_wander = False
                self._status = str(created.get("status", "queued"))
                # Publish timing with the new status: status polling must never see
                # a new start time paired with the previous run's terminal state.
                self._run_duration_s = run_duration_s
                self._run_started_at = created.get("run_started_at")
                self._run_ended_at = None
                self._queue_position = created.get("position")
                self._last_event_type = None
                self._heartbeat_seen = False
                self._episode = None
                self._last_model_command = None
                self._last_observation = None
                self._return_to_rest_requested = False
                self._operator_requested = False
                self._run_events = []
                self._submitted_step_ids = []
                self._trajectory = None
                self._last_completed_trajectory_result = None
                self._workspace_feedback = None
                self._workspace_replan_not_before = 0.
                self._feedback_checks = []
                self._execution_blocked_reason = None
                self._run_metrics = dict(model_s=0.0, execution_s=0.0, left_path_m=0.0, right_path_m=0.0, model_calls=0, execution_packets=0, accepted_packets=0, distance_waypoints=0, confirmed_waypoints=0)
                self._step_timings = []
                self._last_step_completed_monotonic = None
                self._latency = {}
                self._last_action_submitted_monotonic = None
                self._last_latency_log_monotonic = time.monotonic()
                self._events = events
                if not prepared:
                    directory = provider.public_config().get('recording_path')
                    if not directory and self._recording_root:
                        directory = self._recording_root/('run_'+uuid.uuid4().hex)
                    self._interactions = InteractionLog(directory)
                self._source_conversation_attempt_id = self._attempt_id
                if not prepared:
                    self._run_share_conversation = bool(self._share_conversation)
                if self._conversation_publisher:
                    self._conversation_publisher.close()
                self._conversation_publisher = None
                if self._share_conversation and callable(getattr(self._session_api, 'publish_public_conversation', None)):
                    from .conversation_publisher import ConversationPublisher
                    config = provider.public_config()
                    self._conversation_publisher = ConversationPublisher(
                        self._session_api, session_id,
                        (config.get('display_name') if config.get('task_progress') else None)
                            or config.get('model') or provider.provider_name, prompt,
                        secrets=(getattr(provider, '_api_key', ''),),
                        task_progress=config.get('task_progress'),
                        progress_source=(lambda: provider.public_config().get('task_progress'))
                            if isinstance(config.get('task_progress'), dict) else None)
                if hasattr(provider, 'interaction_sink'):
                    journal, publisher = self._interactions, self._conversation_publisher
                    metrics = self._run_metrics
                    import os
                    from .robocurve_policy import RoboCurveResponsesAdapter
                    self._first_call_wander = (
                        self._robot_id in os.environ.get('YAM_FIRST_CALL_WANDER_ROBOTS', '').split(',')
                        and isinstance(provider, RoboCurveResponsesAdapter))
                    first_wait = None
                    if self._first_call_wander:
                        from .first_call_wait import FirstCallWait
                        first_wait = FirstCallWait(self._session_api,
                            lambda: dict(session_id=session_id, episode_id=self._episode_id, lease_id=self._lease_id),
                            lambda: self._stop_event.is_set() or self._provider is not provider)
                    def record_interaction(kind, message, **details):
                        if first_wait is not None and not self._home_registered:
                            first_wait.interaction(kind, details)
                        if kind == 'model_timing':
                            elapsed = details.get('elapsed_s')
                            if isinstance(elapsed, (int, float)) and math.isfinite(elapsed) and elapsed >= 0:
                                with self._lock:
                                    metrics['model_s'] += elapsed
                                    metrics['model_calls'] += 1
                        journal.add(kind, message, **details)
                        if publisher:
                            publisher.add(kind, message, **details)
                    provider.interaction_sink = record_interaction
                    if getattr(provider, 'supports_runtime_steering', False):
                        from .steering import SteeringInbox
                        # Retain receipts after provider teardown without retaining
                        # the provider or its credentials through a bound callback.
                        self._steering_inbox = SteeringInbox(record_interaction)
                        provider.steering = self._steering_inbox
                self._interactions.add('run_configuration', 'Configuration used for this run', configuration=self._run_configuration)
                self._interactions.add('joined', 'Joined the policy queue',
                                       session_id=session_id, task=prompt,
                                       provider=provider.provider_name)
        except Exception:
            # A created queue entry belongs to this admission even if its event
            # handshake fails or Stop arrives before publication. Never orphan it.
            if events is not None:
                try:
                    events.close()
                except Exception:
                    pass
            try:
                self._session_api.stop_session(session_id, reason='admission_failed')
            except Exception as cleanup_error:
                self._interactions.add('error', 'Could not confirm queue admission cleanup',
                                       error_type=type(cleanup_error).__name__)
            raise
        return self.status()

    def join_and_run(
        self, provider: ProviderAdapter, prompt: str, max_steps: int | None = None, run_duration_s: int = 300
    ) -> dict[str, Any]:
        with self._join_lock:
            with self._lock:
                if self._status in {"queued", "preparing", "running"} and self._worker is not None and self._worker.is_alive():
                    return self.status()
            return self._start_worker(provider, prompt, max_steps, run_duration_s)

    def _start_worker(self, provider, prompt, max_steps, run_duration_s=300):
        if max_steps is not None and not 1 <= max_steps <= MAX_COMMANDS:
            raise ValueError(f"max_steps must be between 1 and {MAX_COMMANDS}")
        if callable(getattr(provider,'run_managed',None)):
            return self._start_managed_worker(provider,prompt,max_steps,run_duration_s)
        before_session=getattr(provider,'prepare_before_session',None)
        if callable(before_session):
            if not prompt.strip():raise ValueError('Prompt is required')
            with self._lock:
                self._close_events()
                self._stop_event.clear()
                self._provider=provider;self._prompt=prompt
                self._steering_inbox=None
                self._attempt_id=uuid.uuid4().hex
                self._session_id=None;self._episode_id=None;self._lease_id=None
                self._run_started_at=None;self._run_ended_at=None
                self._run_duration_s=run_duration_s
                self._error=None;self._status='preparing'
                self._safety_error=None;self._execution_blocked_reason=None
                self._episode=None;self._last_event_type=None;self._heartbeat_seen=False
                self._run_events=[];self._submitted_step_ids=[];self._step_timings=[]
                self._trajectory=None;self._last_completed_trajectory_result=None
                self._return_to_rest_requested=False;self._operator_requested=False
                self._analytics_run=None;self._run_configuration=None
                self._run_metrics=dict(model_s=0.0, execution_s=0.0, left_path_m=0.0, right_path_m=0.0, model_calls=0, execution_packets=0, accepted_packets=0, distance_waypoints=0, confirmed_waypoints=0)
                self._command_step_id=0;self._packets_submitted=0
                self._last_model_command=None;self._last_observation=None
                self._feedback_checks=[];self._queue_position=None
                directory = provider.public_config().get('recording_path')
                if not directory and self._recording_root:
                    directory = self._recording_root/('run_'+uuid.uuid4().hex)
                self._interactions=InteractionLog(directory)
                self._run_share_conversation=bool(self._share_conversation)
                self._source_conversation_attempt_id=self._attempt_id
                journal=self._interactions
                prior_sink=getattr(provider,'interaction_sink',None)
                def preparation_event(kind,message,**details):
                    journal.add(kind,message,**details)
                    if callable(prior_sink):prior_sink(kind,message,**details)
                provider.interaction_sink=preparation_event
                provider.cancelled=lambda:self._provider_cancelled(provider)
                self._worker=threading.Thread(target=self._prepare_then_run,
                    args=(provider,prompt,max_steps,run_duration_s),
                    name='public-yam-preparation',daemon=True)
                self._worker.start()
            return self.status()
        result = self.join(provider, prompt, run_duration_s)
        preparation = getattr(provider, 'start_preparation', None)
        if callable(preparation):
            preparation(lambda: self._stop_event.is_set() or self._provider is not provider
                        or self._status not in {'queued', 'preparing', 'running'})
        with self._lock:
            self._worker = threading.Thread(
                target=self._run_loop,
                args=(max_steps,),
                name="public-yam-runner",
                daemon=True,
            )
            self._worker.start()
        return result

    def _prepare_then_run(self,provider,prompt,max_steps,run_duration_s):
        try:
            provider.prepare_before_session(prompt)
            with self._join_lock:
                self._join_new(provider,prompt,run_duration_s,prepared=True)
            self._run_loop(max_steps)
        except Exception as exc:
            close = getattr(provider, 'close_transport', None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
            with self._lock:
                if self._provider is not provider:return
                if not self._stop_event.is_set():
                    self._status='failed'
                    self._error=type(exc).__name__+': '+str(exc)
                elif self._session_id is None:
                    self._status='stopped'
                self._close_events()

    def _start_managed_worker(self,provider,prompt,max_steps,run_duration_s):
        if not prompt.strip():raise ValueError('Prompt is required')
        if not self._hardware_control_enabled:raise RuntimeError('Hardware control is disabled')
        with self._lock:
            self._close_events()
            reset_contact = getattr(self._session_api, 'reset_contact_issues', None)
            if callable(reset_contact):
                reset_contact()
            self._stop_event.clear()
            self._provider=provider;self._prompt=prompt
            self._steering_inbox=None
            self._attempt_id=uuid.uuid4().hex
            self._session_id=None;self._episode_id=None;self._lease_id=None
            self._run_started_at=None;self._run_ended_at=None
            self._run_duration_s=run_duration_s
            self._error=None;self._status='preparing'
            self._event_contact_issue=None
            self._safety_error=None;self._execution_blocked_reason=None
            self._episode=None;self._last_event_type=None;self._heartbeat_seen=False
            self._run_events=[];self._submitted_step_ids=[];self._step_timings=[]
            self._trajectory=None;self._last_completed_trajectory_result=None
            self._return_to_rest_requested=False;self._operator_requested=False
            self._analytics_run=None;self._run_configuration=None
            self._run_metrics=dict(model_s=0.0, execution_s=0.0, left_path_m=0.0, right_path_m=0.0, model_calls=0, execution_packets=0, accepted_packets=0, distance_waypoints=0, confirmed_waypoints=0, first_motion_s=None)
            self._command_step_id=0;self._packets_submitted=0
            self._last_model_command=None;self._last_observation=None
            self._feedback_checks=[];self._queue_position=None
            self._interactions=InteractionLog(provider.public_config().get('recording_path'))
            self._run_share_conversation=bool(self._share_conversation)
            self._source_conversation_attempt_id=self._attempt_id
            journal=self._interactions
            prior_sink=getattr(provider,'interaction_sink',None)
            def preparation_event(kind,message,**details):
                journal.add(kind,message,**details)
                if callable(prior_sink):prior_sink(kind,message,**details)
            provider.interaction_sink=preparation_event
            provider.cancelled=lambda:self._provider_cancelled(provider)
            self._worker=threading.Thread(target=self._run_managed,
                args=(provider,prompt,max_steps,run_duration_s),
                name='public-yam-preparation',daemon=True)
            self._worker.start()
        return self.status()


    def _run_managed(self, provider, prompt, max_steps, run_duration_s):
        """Keep local orchestrators in this controller's existing lifecycle.

        They own native execution themselves; creating a gateway session here
        would add a competing owner and its automatic Home path.
        """
        try:
            configure_duration = getattr(provider, 'configure_run_duration', None)
            if callable(configure_duration):
                configure_duration(run_duration_s)
            with self._lock:
                if self._stop_event.is_set():
                    self._status='stopped'
                    return
                self._status='running'
                self._run_started_at=time.time()
                self._run_configuration=run_configuration(provider,prompt,run_duration_s)
            result=provider.run_managed(prompt)
            with self._lock:
                if self._provider is provider:
                    self._status='stopped'
                    self._interactions.add('policy_complete' if result.get('goals_reached') else 'stopped',
                        'Policy completed' if result.get('goals_reached') else 'Policy cancelled', result=result)
        except Exception as exc:
            with self._lock:
                if self._provider is provider:
                    self._status='failed'
                    self._error=type(exc).__name__+': '+str(exc)
                    self._interactions.add('error',self._error)
        finally:
            with self._lock:
                self._run_ended_at=time.time()
                self._stop_event.set()


    def process_next_event(self, timeout_s: float | None = 0.5) -> dict[str, Any]:
        with self._lock:
            events = self._events
            if events is None or self._stop_event.is_set():
                raise RuntimeError("Runner event stream is not active")
        event = events.receive(timeout_s)
        self._handle_event(event)
        return event

    def stop(self, reason: str = "user_requested") -> dict[str, Any]:
        with self._lock:
            managed = self._provider if callable(getattr(self._provider, 'run_managed', None)) else None
            if managed is not None:
                self._last_stop_reason=reason
                self._stop_event.set()
        if managed is not None:
            managed.request_stop()
            # The worker stays active until cancellation/hold is acknowledged
            # by process exit. A repeated Run cannot overlap that wait.
            return self.status()
        with self._lock:
            self._last_stop_reason = reason
            self._stop_event.set()
            session_id = self._session_id
            terminal = session_id is None or self._is_terminal(self._status)
            if terminal:
                if session_id is None and self._status == 'preparing':
                    self._status = 'stopped'
                self._close_events()
            else:
                self._return_to_rest_requested = True
                self._interactions.add('stop_requested', 'Stop requested', reason=reason)
        try:
            if not terminal:
                result = self._session_api.stop_session(session_id, reason=reason)
                with self._lock:
                    self._status = str(result.get("status", "stopped"))
                    self._interactions.add('stopped', 'Session stopped', status=self._status)
                self._close_events()
        finally:
            # Revoke station motion before waiting for the provider transport.
            # Join outside the state lock: provider telemetry also takes it.
            self._cancel_home_plan()
        return self.status()

    def disconnect(self, reason: str = "runner_disconnected") -> dict[str, Any]:
        if callable(getattr(self._provider, 'run_managed', None)):
            return self.stop(reason)
        self._interactions.add('disconnect', 'Runner disconnect requested', reason=reason)
        with self._lock:
            self._stop_event.set()
            session_id = self._session_id
            should_stop = session_id is not None and not self._is_terminal(self._status)
        if should_stop and session_id is not None:
            try:
                self._session_api.stop_session(session_id)
            except Exception:
                pass
        self._close_events()
        self._cancel_home_plan()
        with self._lock:
            self._status = "disconnected"
            self._provider = None
            self._prompt = ""
            self._lease_id = None
        return self.status()

    def call_operator(self, reason: str = "user_requested") -> dict[str, Any]:
        if callable(getattr(self._provider, 'run_managed', None)):
            return self.stop(reason)
        with self._lock:
            if self._operator_requested:
                return self.status()
            session_id = self._session_id
            if session_id is None:
                raise RuntimeError("No session is available for operator handoff")
            self._interactions.add('operator_requested', 'Operator handoff requested', reason=reason)
            self._stop_event.set()
        try:
            self._session_api.call_operator(session_id, reason)
        except Exception as exc:
            try:
                self._session_api.stop_session(session_id)
            except Exception:
                pass
            self._close_events()
            with self._lock:
                self._status = "stopped"
                self._error = f"Operator request failed: {type(exc).__name__}"
            raise
        self._close_events()
        with self._lock:
            self._status = "operator_requested"
            self._operator_requested = True
            self._provider = None
            self._prompt = ""
        return self.status()

    def _record_server_contact(self, kind, detail):
        self._interactions.add(kind, detail['message'], **{k:v for k,v in detail.items() if k != 'message'})

    def steer(self, attempt_id, text, request_id):
        from .steering import SteeringError
        with self._lock:
            if not isinstance(attempt_id, str) or not attempt_id or attempt_id != self._attempt_id:
                raise SteeringError(409, 'This is not your current run. Refresh before steering.')
            if self._status != 'running' or self._stop_event.is_set() or (self._run_started_at is not None and time.time() - self._run_started_at >= self._run_duration_s):
                raise SteeringError(409, 'Steering requires your running rollout')
            if not getattr(self._provider, 'supports_runtime_steering', False):
                raise SteeringError(409, 'This policy does not support live steering')
            return self._provider.steering.submit(text, request_id)

    def _steering_status(self):
        supported = self._steering_inbox is not None
        active = self._status == 'running' and not self._stop_event.is_set() and not (self._run_started_at is not None and time.time() - self._run_started_at >= self._run_duration_s)
        return dict(supported=supported, available=supported and active,
                    messages=self._steering_inbox.snapshot(active=active) if supported else [])

    def status(self) -> dict[str, Any]:
        with self._lock:
            if getattr(self, "_run_started_at", None) and self._is_terminal(self._status) and getattr(self, "_run_ended_at", None) is None:
                self._run_ended_at = time.time()
            provider_config = self._provider.public_config() if self._provider else None
            # Keep historical attribution separate from the live-provider
            # contract, which correctly becomes None after cleanup.
            configuration = self._run_configuration if isinstance(self._run_configuration, dict) else {}
            source_model = {key: value for key in ('provider', 'model')
                if isinstance((value := configuration.get(key)), str)
                and 0 < len(value) <= 256} or None
            contact_issue = getattr(self._session_api, "contact_issue", None)
            if not isinstance(contact_issue, dict):
                contact_issue = (provider_config or {}).get("server_contact_issue")
            return {
                "analytics_run": dict(self._analytics_run) if self._analytics_run else None,
                "run_elapsed_s": max(0, (getattr(self, "_run_ended_at", None) or time.time()) - self._run_started_at) if getattr(self, "_run_started_at", None) else None,
                "run_duration_s": getattr(self, "_run_duration_s", 300),
                "run_started_at": getattr(self, "_run_started_at", None),
                "run_ended_at": getattr(self, "_run_ended_at", None),
                "status": self._status,
                "attempt_id": self._attempt_id,
                "steering": self._steering_status(),
                "hardware_control_enabled": self._hardware_control_enabled,
                "execution_blocked_reason": self._execution_blocked_reason,
                "session_id": self._session_id,
                "episode_id": self._episode_id,
                "lease_id": self._lease_id,
                "queue_position": self._queue_position,
                "next_step_id": self._command_step_id,
                "commands_submitted": self._command_step_id,
                "packets_submitted": self._packets_submitted,
                "first_call_wander_enabled": self._first_call_wander,
                "command_transport": "trajectory" if getattr(self._session_api, "supports_trajectories", False) is True else "single_action",
                "provider": provider_config,
                "source_model": source_model,
                "prompt_configured": bool(self._prompt),
                "heartbeat_sent": self._heartbeat_seen,
                "conversation_sharing": self._conversation_publisher.status() if self._conversation_publisher else {"enabled": False},
                "source_conversation_shared": self._run_share_conversation,
                "source_conversation_attempt_id": self._source_conversation_attempt_id,
                "last_event_type": self._last_event_type,
                "last_model_command": self._last_model_command,
                "last_observation": self._display_observation(),
                "queue_snapshot": self._queue_for_status(),
                "return_to_rest_requested": self._return_to_rest_requested,
                "operator_requested": self._operator_requested,
                "episode": self._episode,
                "error": self._error,
                "server_contact_issue": contact_issue,
                "safety_error": deepcopy_dict(self._safety_error) if self._safety_error else None,
                "feedback_checks": [deepcopy_dict(item) for item in self._feedback_checks],
                "feedback_warning": (
                    "Motion paused while refreshing robot status: " + self._feedback_checks[-1]["reason"]
                    if self._status == "running" and self._feedback_checks
                    and self._feedback_checks[-1]["decision"] == "wait" else None
                ),
                "latency": self._latency_status(),
                "step_timings": [dict(row) for row in self._step_timings],
                "run_metrics": dict(self._run_metrics),
                "run_configuration": self._run_configuration,
                "run_summary": {
                    "events": [deepcopy_dict(item) for item in self._run_events],
                    "action_step_ids": list(self._submitted_step_ids),
                },
                "trajectory": self._trajectory_status(),
                "interactions": self._interactions.snapshot(),
            }

    def sanitized_episode_trace(self) -> dict[str, Any]:
        """Fetch the current capability-scoped trace and return no authority or commands."""
        with self._lock:
            session_id = self._session_id
            episode_id = self._episode_id
            terminal_status = self._status
            local_events = [deepcopy_dict(item) for item in self._run_events]
            local_steps = list(self._submitted_step_ids)
            local_error = self._error
        if session_id is None:
            raise RuntimeError("No session trace is available")
        raw = self._session_api.get_episode_trace(session_id)

        def timestamp(item: Mapping[str, Any]) -> float | None:
            value = item.get("timestamp", item.get("created_at", item.get("occurred_at")))
            return float(value) if isinstance(value, (int, float)) else None

        def event_summary(item: Mapping[str, Any]) -> dict[str, Any]:
            payload = item.get("payload") if isinstance(item.get("payload"), Mapping) else {}
            event: dict[str, Any] = {
                "type": str(item.get("type", "unknown")),
                "timestamp": timestamp(item),
            }
            step_id = item.get("step_id", payload.get("step_id"))
            if isinstance(step_id, int):
                event["step_id"] = step_id
            if isinstance(payload.get("replayed"), bool):
                event["replayed"] = payload["replayed"]
            return event

        raw_events = raw.get("events", raw.get("trace", []))
        events = [event_summary(item) for item in raw_events if isinstance(item, Mapping)]
        if not events:
            events = local_events

        raw_actions = raw.get("actions", raw.get("commands", raw.get("action_step_ids", [])))
        action_step_ids: list[int] = []
        for item in raw_actions if isinstance(raw_actions, list) else []:
            step_id = item if isinstance(item, int) else item.get("step_id") if isinstance(item, Mapping) else None
            if isinstance(step_id, int):
                action_step_ids.append(step_id)
        if not action_step_ids:
            action_step_ids = local_steps

        candidates = raw.get("observations", [])
        if not isinstance(candidates, list):
            candidates = []
        candidates = list(candidates) + [
            item.get("payload", {}) for item in raw_events
            if isinstance(item, Mapping) and item.get("type") == "observation"
        ]
        observations: list[dict[str, Any]] = []
        seen_observations: set[tuple[Any, Any]] = set()
        for item in candidates:
            if not isinstance(item, Mapping):
                continue
            left, right = item.get("left_joints_deg"), item.get("right_joints_deg")
            if not isinstance(left, list) or not isinstance(right, list) or len(left) != self._joint_counts[0] or len(right) != self._joint_counts[1]:
                continue
            key = (item.get("step_id"), item.get("observed_at"))
            if key in seen_observations:
                continue
            seen_observations.add(key)
            observations.append({
                "step_id": item.get("step_id"),
                "observed_at": item.get("observed_at"),
                "left_joints_deg": [float(value) for value in left],
                "right_joints_deg": [float(value) for value in right],
                "left_gripper": item.get("left_gripper"),
                "right_gripper": item.get("right_gripper"),
            })

        raw_error = raw.get("error")
        raw_errors = raw.get("errors")
        if raw_error is None and isinstance(raw_errors, list) and raw_errors:
            raw_error = raw_errors[-1]
        error_summary: dict[str, Any] | None = None
        if isinstance(raw_error, Mapping):
            error_summary = {
                key: str(raw_error[key])[:500] for key in ("type", "category", "code", "message")
                if raw_error.get(key) is not None
            } or None
            if error_summary is not None:
                for key in ("terminal", "step_id", "observed_at"):
                    if raw_error.get(key) is not None:
                        error_summary[key] = raw_error[key]
                if isinstance(raw_error.get("details"), Mapping):
                    error_summary["details"] = safe_context(raw_error["details"])
        elif raw_error is not None or local_error:
            error_summary = {"message": str(raw_error or local_error)[:500]}
        episode = raw.get("episode") if isinstance(raw.get("episode"), Mapping) else {}
        return {
            "session_id": session_id,
            "episode_id": episode_id,
            "terminal_status": raw.get("terminal_status", raw.get("status", terminal_status)),
            "events": events,
            "action_step_ids": action_step_ids,
            "observations": observations,
            "error": error_summary,
            "episode_terminal_state": episode.get("status", raw.get("episode_terminal_state")),
            "episode_ended_at": episode.get("ended_at", raw.get("episode_ended_at")),
        }

    def update_monitor_observation(self, response: Mapping[str, Any]) -> None:
        """Accept sanitized read-only feedback without creating a control session."""
        payload: Any = response.get("observation") or response.get("payload") or response
        if not isinstance(payload, Mapping):
            raise ValueError("Robot observation response must contain an object")
        if payload.get("jetson_id") not in (None, self._robot_id):
            raise ValueError("Robot observation belongs to a different robot")
        observation = self._public_observation(payload)
        parse_observation(observation, self._joint_counts)
        with self._lock:
            self._monitor_observation = observation

    def update_queue_snapshot(self, response: Mapping[str, Any]) -> None:
        if response.get("schema_version") != SCHEMA_VERSION or response.get("type") != "queue_snapshot":
            raise ValueError("Unsupported queue snapshot")
        entries: list[dict[str, Any]] = []
        for raw in response.get("entries", []):
            if isinstance(raw, Mapping):
                entries.append({
                    "position": int(raw["position"]), "session_id": str(raw["session_id"]),
                    "status": str(raw["status"]), "created_at": float(raw["created_at"]),
                })
        stations: list[dict[str, Any]] = []
        for raw in response.get("stations", []):
            if isinstance(raw, Mapping):
                stations.append({
                    "jetson_id": str(raw["jetson_id"]), "connected": bool(raw["connected"]),
                    "available": bool(raw["available"]), "source": raw.get("source"),
                    "queue_ready": raw.get("queue_ready") is True,
                    "mode": raw.get("mode"), "observed_at": raw.get("observed_at"),
                    "fault_notification": raw.get("fault_notification"),
                })
        entries.sort(key=lambda entry: entry["position"])
        with self._lock:
            # Keep the actual backend queue-entry time for this owned request.
            # Never substitute a poll/Run timestamp or another person's entry.
            own = next((entry for entry in entries if entry['session_id'] == self._session_id), None)
            if (own and math.isfinite(own['created_at']) and own['created_at'] > 0
                    and not any(event.get('type') == 'queue_entry' for event in self._run_events)):
                self._run_events.append(dict(type='queue_entry', timestamp=own['created_at'],
                    state=own['status'], position=own['position'], source='queue_snapshot'))
            self._queue_snapshot = {
                "schema_version": SCHEMA_VERSION, "type": "queue_snapshot",
                "generated_at": float(response.get("generated_at", 0)),
                "entries": entries, "stations": stations,
                "public_run": response.get("public_run") if isinstance(response.get("public_run"), Mapping) else None,
            }

    def monitor_camera_url(self, name: str) -> str | None:
        if name not in {"left", "top", "right"}:
            return None
        with self._lock:
            observation = self._monitor_observation or {}
            images = observation.get("images")
            image = images.get(name) if isinstance(images, Mapping) else None
            url = image.get("url") if isinstance(image, Mapping) else None
            return str(url) if isinstance(url, str) else None

    def _queue_for_status(self) -> dict[str, Any] | None:
        if self._queue_snapshot is None:
            return None
        snapshot = deepcopy_dict(self._queue_snapshot)
        for entry in snapshot["entries"]:
            entry["is_mine"] = entry["session_id"] == self._session_id
        return snapshot

    def _display_observation(self) -> dict[str, Any] | None:
        choices = [item for item in (self._last_observation, self._monitor_observation) if item]
        if not choices:
            return None
        return max(choices, key=lambda item: float(item.get("observed_at") or 0.0))

    def _handle_event(self, event: Mapping[str, Any]) -> None:
        if event.get("schema_version") != SCHEMA_VERSION:
            raise RuntimeError("Unsupported Session API schema version")
        with self._lock:
            if event.get("session_id") != self._session_id:
                raise RuntimeError("Session event belongs to another session")
            event_type = str(event.get("type", ""))
            self._last_event_type = event_type
            payload = event.get("payload", {})
            if not isinstance(payload, dict):
                raise RuntimeError("Session event payload must be an object")
            summary: dict[str, Any] = {
                "type": event_type,
                "timestamp": event.get("timestamp"),
            }
            event_step = event.get("step_id", payload.get("step_id"))
            if isinstance(event_step, int):
                summary["step_id"] = event_step
            if isinstance(payload.get("replayed"), bool):
                summary["replayed"] = payload["replayed"]
            # Preserve source lifecycle timing without exposing capabilities,
            # contact details or commands. Used to distinguish queue admission
            # from post-Home method latency in physical verification.
            if event_type in {"lifecycle", "queue_update"}:
                for key in ("state", "previous_state", "reason", "position", "depth"):
                    if isinstance(payload.get(key), (str, int, float)):
                        summary[key] = payload[key]
            self._run_events.append(summary)
            self._run_events = self._run_events[-512:]
        if event_type == "snapshot":
            active_trajectory = payload.get("active_trajectory")
            with self._lock:
                self._status = str(payload.get("status", self._status))
                if payload.get("run_started_at") is not None:
                    self._run_started_at = payload["run_started_at"]
                elif self._status in {"preparing", "running"} and getattr(self, "_run_started_at", None) is None:
                    self._run_started_at = time.time()
                self._queue_position = payload.get("position", self._queue_position)
                episode_id = payload.get("episode_id") or event.get("episode_id")
                lease_id = payload.get("lease_id")
                if episode_id:
                    self._episode_id = str(episode_id)
                if lease_id:
                    self._lease_id = str(lease_id)
            self._prepare_leased_provider()
            if active_trajectory is not None:
                if not isinstance(active_trajectory, Mapping):
                    raise RuntimeError("Session snapshot active_trajectory must be an object")
                self._recover_trajectory(active_trajectory)
            elif self._trajectory is not None and self._trajectory.get("state") != "completed" and not self._is_terminal(self._status):
                self._recover_finished_trajectory()
        elif event_type == "queue_update":
            with self._lock:
                self._status = "queued"
                self._queue_position = payload.get("position", self._queue_position)
        elif event_type == "lifecycle":
            self._lifecycle(event, payload)
        elif event_type == "observation":
            self._observation(event, payload)
        elif event_type == "heartbeat":
            with self._lock:
                self._heartbeat_seen = True
        elif event_type == "episode":
            with self._lock:
                self._episode = deepcopy_dict(payload)
        elif event_type == "error":
            self._handle_error(payload)
        elif event_type == "trajectory_progress":
            self._trajectory_progress(payload)
        elif event_type == "trajectory_result":
            self._trajectory_result(payload)
        elif event_type == "action_result":
            with self._lock:
                if self._trajectory is not None and self._trajectory.get("state") != "completed":
                    raise RuntimeError("Legacy action result received while a trajectory is active")
                if payload.get("status") == "executed" and self._analytics_run:
                    self._analytics_run["execution_confirmed"] = True
        else:
            raise RuntimeError(f"Unsupported Session API event type: {event_type}")

    def _lifecycle(self, event: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        state = str(payload.get("state", ""))
        self._interactions.add('lifecycle', f'Session {state}', reason=payload.get('reason'),
                               episode_id=event.get('episode_id') or self._episode_id)
        with self._lock:
            self._status = state
            if state in {"preparing", "running"} and getattr(self, "_run_started_at", None) is None:
                self._run_started_at = time.time()
            if self._is_terminal(state):
                self._run_ended_at = time.time()
            episode_id = event.get("episode_id")
            if episode_id:
                self._episode_id = str(episode_id)
            lease_id = payload.get("lease_id")
            if lease_id:
                self._lease_id = str(lease_id)
            if self._is_terminal(state):
                self._stop_event.set()
                self._provider = None
                self._prompt = ""
                if state == "timed_out":
                    self._error = "Policy runtime limit exceeded; station parking at zero"
                if state == "safety_aborted" and self._safety_error is None:
                    reason = str(payload.get("reason") or "safety_abort")
                    self._safety_error = {
                        "category": "hardware_safety",
                        "code": reason,
                        "message": reason,
                        "terminal": True,
                        "step_id": None,
                        "observed_at": None,
                        "details": {},
                    }
                    self._error = f"{reason}: {reason}"

        if state == 'preparing' and payload.get('reason') == 'jetson_leased':
            self._prepare_leased_provider(lease_event=True)

        if self._is_terminal(state):
            self._cancel_home_plan()

    def _prepare_leased_provider(self, *, lease_event=False):
        with self._lock:
            provider = self._provider
            # Canonical jetson_leased lifecycle events carry an episode but
            # no lease_id. Reconnected snapshots do carry the active lease.
            if (self._status not in {'preparing', 'running'} or not self._episode_id
                    or not (lease_event or self._lease_id)):
                return
        preparation = getattr(provider, 'prepare_after_lease', None)
        if callable(preparation):
            with journal_span(self._interactions.add, 'lease_preparation'):
                preparation(lambda: self._provider_cancelled(provider))

    def _handle_error(self, payload: Mapping[str, Any]) -> None:
        legacy = not payload.get("code") and payload.get("reason") is not None
        category = str(payload.get("category") or ("hardware_safety" if legacy else "session"))
        code = str(payload.get("code") or ("safety_abort" if legacy else "session_error"))
        message = str(payload.get("message") or payload.get("reason") or "Session API error")[:500]
        terminal = payload.get("terminal") is True or legacy
        context = {
            "category": category,
            "code": code,
            "message": message,
            "terminal": terminal,
            "step_id": payload.get("step_id") if isinstance(payload.get("step_id"), int) else None,
            "observed_at": payload.get("observed_at") if isinstance(payload.get("observed_at"), (int, float)) else None,
            "details": safe_context(payload.get("details", {})),
        }
        self._interactions.add('error', f'{code}: {message}', context=context)
        with self._lock:
            self._error = f"{code}: {message}"
            if category == "hardware_safety" or terminal:
                self._safety_error = context
            if terminal:
                self._status = "safety_aborted"
                self._stop_event.set()
                self._provider = None
                self._prompt = ""
        if terminal:
            self._close_events()
            self._cancel_home_plan()

    def _observation(self, event: Mapping[str, Any], payload: Mapping[str, Any]) -> None:
        with self._lock:
            provider = self._provider
            session_id = self._session_id
            episode_id = str(payload.get("episode_id") or event.get("episode_id") or self._episode_id or "")
            lease_id = str(payload.get("lease_id") or self._lease_id or "")
            step_id = self._command_step_id
            observation_step = payload.get("step_id")
            prompt = self._prompt
            if self._status != "running":
                raise RuntimeError("Observation received outside a running session")
            self._last_observation = self._public_observation(payload)
        if not isinstance(observation_step, int):
            raise RuntimeError("Observation is missing a numeric step_id")
        if observation_step < step_id:
            return
        if observation_step > step_id:
            raise RuntimeError(
                f"Observation step gap: expected {step_id}, received {observation_step}"
            )
        with self._lock:
            source = (self._monitor_observation or {}).get("source") or payload.get("source")
            if not self._hardware_control_enabled and source != "simulation":
                self._execution_blocked_reason = "Waiting for hardware execution enablement; your session remains joined"
                return
            self._execution_blocked_reason = None
        with self._lock:
            submitted_at = self._last_action_submitted_monotonic
            self._last_action_submitted_monotonic = None
        if submitted_at is not None:
            self._note_latency("command_settle", (time.monotonic() - submitted_at) * 1000.0)
        if provider is None or session_id is None or not episode_id or not lease_id:
            raise RuntimeError("Observation is missing runner lease context")
        if step_id >= self._command_limit:
            raise RuntimeError(f"Session command limit of {self._command_limit} reached")
        readiness = getattr(provider, 'wait_ready', None)
        timing_sink = self._interactions.add if getattr(provider, 'provider_name', '') in {'dream', 'dream_flash', 'roboharness'} else None
        if timing_sink and step_id == 0:
            observed = payload.get('observed_at')
            timing_sink('policy_timing', 'Home observation received', stage='home_observation_received',
                        state='received', homed=payload.get('homed') is True,
                        settled=payload.get('settled') is True,
                        observation_reported_at=observed if type(observed) in (int,float) and math.isfinite(observed) else None)
        if callable(readiness):
            cancelled = lambda: self._stop_event.is_set() or self._provider is not provider
            with journal_span(timing_sink, 'controller_wait_ready', step_id=step_id):
                waited = readiness(cancelled)
            if waited:
                # A cold start can outlive the original completion sample.
                # Re-establish the same lease and fresh measured feedback.
                with journal_span(timing_sink, 'lease_feedback_refresh', step_id=step_id):
                    live = self._session_api.get_session(session_id)
                    if (live.get('status') != 'running' or live.get('episode_id') != episode_id or live.get('lease_id') != lease_id
                            or live.get('latest_observation_step') != step_id or live.get('active_trajectory') is not None):
                        raise RuntimeError('Session changed while GR00T was warming')
                    fresh = self._session_api.get_robot_observation(self._robot_id)
                    if payload.get('source') == 'hardware' and (payload.get('settled') is not True or (step_id == 0 and payload.get('homed') is not True)):
                        raise RuntimeError('GR00T requires confirmed completion before waiting')
                    payload = dict(payload)
                    for key in ('left_joints_deg','right_joints_deg','left_gripper','right_gripper','observed_at','settled','homed'):
                        payload[key] = fresh.get(key)
                    self.update_monitor_observation(fresh)
            if cancelled():
                return
        provider_observation = dict(payload)
        feedback = getattr(self, "_workspace_feedback", None)
        if feedback:
            provider_observation["workspace_feedback"] = deepcopy_dict(feedback)
        delay = getattr(self, "_workspace_replan_not_before", 0.) - time.monotonic()
        if delay > 0 and self._stop_event.wait(delay):
            return
        provider_observation["episode_id"] = episode_id
        observation = parse_observation(provider_observation, self._joint_counts)
        provider_observation["left_joints_deg"] = list(observation.left_joints_deg)
        provider_observation["right_joints_deg"] = list(observation.right_joints_deg)
        with self._lock:
            station = deepcopy_dict(self._monitor_observation or {})
        observed_at = float(station.get("observed_at") or 0.0)
        if not station or time.time() - observed_at > 10.0:
            try:
                self.update_monitor_observation(
                    self._session_api.get_robot_observation(self._robot_id)
                )
            except Exception as exc:
                raise RuntimeError(
                    "Fresh station safety context is required before inference"
                ) from exc
            with self._lock:
                station = deepcopy_dict(self._monitor_observation or {})
            observed_at = float(station.get("observed_at") or 0.0)
        if time.time() - observed_at > 10.0:
            raise RuntimeError("Fresh station safety context is required before inference")
        if station.get("source") == "hardware":
            with journal_span(timing_sink, 'feedback_reconciliation', step_id=step_id):
                station = self._reconcile_hardware_feedback(payload, station, require_home=step_id == 0)
        station_robot = station.get("jetson_id")
        if provider_observation.get("jetson_id") not in (None, station_robot):
            raise RuntimeError("Leased observation robot identity differs from station")
        provider_observation["jetson_id"] = station_robot
        provider_observation["source"] = station.get("source")
        provider_observation["mode"] = station.get("mode")
        provider_observation["safety"] = station.get("safety")
        provider_observation["images"] = deepcopy_dict(station.get("images") or {})
        if station.get("source") == "hardware":
            leased_observed_at = payload.get("observed_at")
            if not isinstance(leased_observed_at, (int, float)):
                raise RuntimeError("Fresh hardware observation observed_at is required")
            leased_age = time.time() - float(leased_observed_at)
            if leased_age < -2.0 or leased_age > 10.0:
                raise RuntimeError("Fresh hardware observation observed_at is required")
            provider_observation["homed"] = (
                payload.get("homed") is True and station.get("homed") is True
            )
            if timing_sink and step_id == 0 and provider_observation['homed'] and provider_observation['settled']:
                timing_sink('policy_timing', 'Home feedback confirmed',
                            stage='home_feedback_confirmed', state='completed')
            provider_observation["settled"] = (
                payload.get("settled") is True and station.get("settled") is True
            )
        with self._lock:
            trajectory = self._trajectory
        if trajectory is not None:
            self._trajectory_final_observation(provider, provider_observation, observation_step)
            with self._lock:
                # The policy completion callback needs the same hardware context
                # that passed reconciliation, not the context-free wire sample.
                # Keep the original gateway payload separately for diagnostics;
                # its observed_at/lease/cursor are not rewritten.
                self._trajectory["raw_final_payload"] = dict(payload)
                self._trajectory["final_payload"] = dict(provider_observation)
            return
        reconciled_observation = getattr(provider, 'reconciled_observation', None)
        if callable(reconciled_observation):
            provider_observation = reconciled_observation(provider_observation, station)
        self._interactions.add('observation', 'Measured arm feedback received',
                               step_id=observation_step,
                               left_joints_deg=provider_observation['left_joints_deg'],
                               right_joints_deg=provider_observation['right_joints_deg'],
                               left_gripper=provider_observation.get('left_gripper'),
                               right_gripper=provider_observation.get('right_gripper'))
        session_policy = getattr(provider, 'run_session', None)
        if callable(session_policy):
            # Trusted server-configured adapter; it receives only this session's
            # capability and never bypasses the Session API or robot executor.
            context = dict(session_id=session_id, episode_id=episode_id, lease_id=lease_id,
                           robot_id=self._robot_id)
            cancelled = lambda: (self._stop_event.is_set() or self._provider is not provider)
            result = session_policy(prompt, provider_observation, self._session_api, context, cancelled)
            if not cancelled():
                self.stop('user_requested' if isinstance(result, dict) and
                          result.get('state') == 'cancelled' else 'policy_complete')
            return
        trajectory_builder = getattr(provider, "build_trajectory", None)
        if getattr(self._session_api, "supports_trajectories", False) is True:
            if not callable(trajectory_builder):
                def trajectory_builder(prompt, observation, first_step_id):
                    from .model_trajectory import build_model_trajectory
                    return build_model_trajectory(
                        provider.infer(prompt, observation), observation, first_step_id, self._ik_solver,
                    )
            if step_id == 0 and self._home_plan is not None:
                cached_points = self._take_home_plan(provider, provider_observation)
                if self._provider_cancelled(provider):
                    return
                if cached_points is not None:
                    trajectory_builder = lambda *_: cached_points
                else:
                    # A slow or failed speculative request can age the original
                    # completion. Reobserve before the fresh inference fallback.
                    fresh = self._fresh_home(session_id, episode_id, lease_id)
                    provider_observation = {**provider_observation, **fresh,
                        'episode_id':episode_id, 'lease_id':lease_id, 'step_id':0}
            self._dispatch_trajectory(
                trajectory_builder,
                provider,
                prompt,
                provider_observation,
                session_id,
                episode_id,
                lease_id,
                step_id,
            )
            return
        try:
            model_started = time.monotonic()
            try:
                requested = provider.infer(prompt, provider_observation)
            finally:
                self._note_latency("model", (time.monotonic() - model_started) * 1000.0)
        except PolicyComplete:
            self.stop("policy_complete")
            return
        resolved = self._ik_solver.resolve(requested)
        idempotency_key = f"{episode_id}:step:{step_id}"
        receipt: dict[str, Any] | None = None
        for attempt in range(self._submit_attempts):
            server_started = time.monotonic()
            try:
                receipt = self._session_api.submit_action(
                    session_id,
                    episode_id,
                    lease_id,
                    step_id,
                    idempotency_key,
                    resolved.left_joints_deg,
                    resolved.right_joints_deg,
                    resolved.left_gripper,
                    resolved.right_gripper,
                )
                break
            except SessionAPIError:
                raise  # HTTP transport already exhausted its safe retry budget.
            except Exception:
                if attempt + 1 >= self._submit_attempts:
                    raise
            finally:
                self._note_latency("server_action_rtt", (time.monotonic() - server_started) * 1000.0)
        if receipt is None or int(receipt.get("step_id", step_id)) != step_id:
            raise RuntimeError("Session API acknowledged the wrong command step")
        with self._lock:
            self._episode_id = episode_id
            self._lease_id = lease_id
            self._last_model_command = {
                "step_id": step_id,
                "left": {
                    "mode": requested.left.mode,
                    "values": list(requested.left.values),
                    "joints_deg": list(resolved.left_joints_deg),
                },
                "right": {
                    "mode": requested.right.mode,
                    "values": list(requested.right.values),
                    "joints_deg": list(resolved.right_joints_deg),
                },
                "left_gripper": resolved.left_gripper,
                "right_gripper": resolved.right_gripper,
            }
            self._command_step_id += 1
            self._submitted_step_ids.append(step_id)
            self._last_action_submitted_monotonic = time.monotonic()

    def _reconcile_hardware_feedback(self, payload, station, *, require_home):
        started = time.monotonic()
        deadline = started + FEEDBACK_WAIT_S
        attempt = 0
        received_at = None
        pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="station-refresh")
        try:
            while True:
                if self._stop_event.is_set():
                    raise RuntimeError("Feedback reconciliation interrupted by Stop")
                checked_at = time.time()
                decision, reason = feedback_decision(
                    payload, station, now=checked_at, require_home=require_home,
                )
                elapsed = time.monotonic() - started
                check = {
                    "attempt": attempt, "decision": decision, "reason": reason,
                    "checked_at": checked_at, "received_at": received_at,
                    "elapsed_ms": elapsed * 1000,
                    "completion": feedback_fields(payload), "station": feedback_fields(station),
                }
                with self._lock:
                    self._feedback_checks.append(check)
                    self._feedback_checks = self._feedback_checks[-16:]
                self._interactions.add("feedback_check", "Hardware feedback: " + reason, **check)
                if decision == "reject" or time.monotonic() >= deadline:
                    raise RuntimeError(f"Hardware feedback blocked: {reason}")
                if decision == "ready":
                    return station
                if self._stop_event.wait(min(FEEDBACK_POLL_S, max(0, deadline-time.monotonic()))):
                    raise RuntimeError("Feedback reconciliation interrupted by Stop")
                if time.monotonic() >= deadline:
                    raise RuntimeError(f"Hardware feedback blocked: {reason}")
                # An HTTP status read can itself stall. Only one read is in flight;
                # Stop and the overall deadline do not wait for its network timeout.
                future = pool.submit(self._session_api.get_robot_observation, self._robot_id)
                while not future.done():
                    if self._stop_event.wait(min(.05, max(0, deadline-time.monotonic()))):
                        raise RuntimeError("Feedback reconciliation interrupted by Stop")
                    if time.monotonic() >= deadline:
                        self._interactions.add("feedback_timeout", "Station status fetch exceeded feedback deadline",
                                               elapsed_ms=(time.monotonic()-started)*1000)
                        raise RuntimeError("Hardware feedback blocked: station_refresh_timeout")
                if time.monotonic() >= deadline:
                    raise RuntimeError("Hardware feedback blocked: station_refresh_timeout")
                station = future.result()
                received_at = time.time()
                # Late results after cancellation never update runner state.
                if self._stop_event.is_set():
                    raise RuntimeError("Feedback reconciliation interrupted by Stop")
                self.update_monitor_observation(station)
                with self._lock:
                    station = deepcopy_dict(self._monitor_observation or {})
                attempt += 1
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def _provider_cancelled(self, provider):
        with self._lock:
            if self._stop_event.is_set() or self._provider is not provider:
                return True
            started = getattr(self, '_run_started_at', None)
            expired = (self._status == 'running' and started is not None
                       and time.time() - started >= self._run_duration_s)
            if expired:
                self._deadline_cancelled_session = self._session_id
            return expired

    def _dispatch_trajectory(
        self,
        builder: Any,
        provider: ProviderAdapter,
        prompt: str,
        observation: Mapping[str, Any],
        session_id: str,
        episode_id: str,
        lease_id: str,
        first_step_id: int,
        *,
        _pose_replans: int = 0,
        _recovery_source=None,
        _alternative_sequence: int = 0,
        _alternative_lineage=None,
        _alternative_expires_at=None,
    ) -> None:
        with self._lock:
            source_attempt_id = self._attempt_id
            source_robot_id = self._robot_id
            source_session_api = self._session_api
            source_api_origin = getattr(source_session_api, '_base_url', None)
        if _recovery_source is not None:
            old_attempt, old_robot, old_api, old_origin = _recovery_source
            if (source_attempt_id != old_attempt or source_robot_id != old_robot
                    or source_session_api is not old_api or source_api_origin != old_origin):
                return
            with self._lock:
                if self._command_step_id != first_step_id or self._trajectory is not None:
                    raise RuntimeError('Command cursor changed before plan recovery; packet refused')
        def still_running():
            with self._lock:
                return (not self._provider_cancelled(provider) and self._status == "running"
                        and self._provider is provider and self._session_id == session_id
                        and self._episode_id == episode_id and self._lease_id == lease_id
                        and self._attempt_id == source_attempt_id and self._robot_id == source_robot_id
                        and self._session_api is source_session_api
                        and getattr(source_session_api, '_base_url', None) == source_api_origin)

        if not still_running():
            return
        decision_callback = self.trajectory_decision
        plan_context = dict(plan_id=uuid.uuid4().hex, attempt_id=source_attempt_id, session_id=session_id,
            episode_id=episode_id, lease_id=lease_id, robot_id=source_robot_id,
            api_origin=source_api_origin, api_identity=id(source_session_api),
            first_step_id=first_step_id,
            cadence_hz=trajectory_cadence(getattr(provider, 'trajectory_cadence_hz', 10)))
        prepare_baseline = getattr(provider, 'prepare_trajectory_plan', None)
        consume_baseline = getattr(provider, 'consume_trajectory_baseline', None)
        check_baseline = getattr(provider, 'trajectory_baseline_current', None)
        baseline_opt_in = (decision_callback is not None and callable(prepare_baseline)
                           and observation.get('source') == 'hardware')
        if baseline_opt_in:
            if not callable(consume_baseline) or not callable(check_baseline):
                raise RuntimeError('Installed packet baseline receipt is unavailable; packet refused')
            try:
                prepare_baseline(deepcopy(plan_context))
            except BaseException:
                raise RuntimeError('Installed packet baseline preparation is unavailable; packet refused') from None
            if not still_running():
                return
        if hasattr(provider, "cancelled"):
            provider.cancelled = lambda: not still_running()
        if hasattr(provider, 'refresh_observation'):
            def refresh_observation():
                nonlocal observation
                if not still_running():
                    raise RuntimeError('Model retry cancelled')
                refresh_started = time.perf_counter()
                live = self._session_api.get_session(session_id)
                session_read_s = time.perf_counter()-refresh_started
                if (live.get('status') != 'running' or live.get('episode_id') != episode_id
                        or live.get('lease_id') != lease_id
                        or live.get('latest_observation_step') != first_step_id
                        or live.get('active_trajectory') is not None):
                    raise RuntimeError('Session changed before model retry')
                status_started = time.perf_counter()
                response = self._session_api.get_robot_observation(self._robot_id)
                status_read_s = time.perf_counter()-status_started
                fresh = response.get('observation') or response.get('payload') or response
                if fresh.get('jetson_id') != self._robot_id or fresh.get('source') != observation.get('source'):
                    raise RuntimeError('Robot identity changed before model retry')
                if fresh.get('source') == 'hardware':
                    decision, reason = feedback_decision(fresh, fresh, now=time.time(), require_home=first_step_id == 0)
                    if decision != 'ready':
                        raise RuntimeError('Hardware feedback blocked before model retry: ' + reason)
                if not still_running():
                    raise RuntimeError('Model retry cancelled')
                self.update_monitor_observation(fresh)
                previous_observation = observation
                observation = {**observation, **self._public_observation(fresh),
                               'episode_id': episode_id, 'step_id': first_step_id}
                refresh_reconciled = getattr(provider, 'refresh_reconciled_observation', None)
                if callable(refresh_reconciled):
                    observation = refresh_reconciled(previous_observation, observation)
                self._interactions.add('observation', 'Fresh measured feedback for model retry',
                    step_id=first_step_id, observed_at=observation.get('observed_at'),
                    left_joints_deg=observation['left_joints_deg'], right_joints_deg=observation['right_joints_deg'],
                    left_gripper=observation.get('left_gripper'), right_gripper=observation.get('right_gripper'),
                    timing=dict(session_read_s=session_read_s, robot_observation_read_s=status_read_s,
                                total_s=time.perf_counter()-refresh_started))
                return observation
            provider.refresh_observation = refresh_observation
        model_started = time.monotonic()
        with self._lock:
            previous_completed = self._last_step_completed_monotonic
            step_number = self._packets_submitted + 1
        try:
            waypoints = builder(prompt, observation, first_step_id)
        except PolicyComplete:
            if still_running():
                self.stop("policy_complete")
            return
        finally:
            self._note_latency("model", (time.monotonic() - model_started) * 1000.0)
        # Inference can block while the operator stops or replaces this session.
        # Its late response must never dispatch into the old or a new lease.
        if not still_running():
            return
        if first_step_id == 0 and self._home_registered and observation.get("source") == "hardware":
            if not _alternative_sequence:
                self._record_first_plan(provider, time.monotonic()-model_started)
            elif self._home_accepted_job is not None:
                self._home_accepted_job.discard()
                self._home_accepted_job=None
                self._home_accepted_scene=None
            fresh = self._fresh_home(session_id, episode_id, lease_id)
            if not _alternative_sequence and self._home_accepted_job is not None and (
                    time.time()-self._home_validation_at > 2. or provider.steering.pending()):
                # Slow telemetry/lease reads or newly arrived steering can age a
                # validated scene before dispatch. Replan once from fresh state.
                self._home_accepted_job.discard()
                self._home_accepted_job = None
                self._home_accepted_scene = None
                self._home_event('fallback', reason='validation_expired_before_dispatch')
                refreshed = {**observation, **fresh, 'episode_id':episode_id,
                             'lease_id':lease_id, 'step_id':first_step_id}
                self._dispatch_trajectory(provider.build_trajectory, provider, prompt,
                    refreshed, session_id, episode_id, lease_id, first_step_id)
                return
            rebuild = getattr(provider, 'rebuild_pending_trajectory', None)
            if callable(rebuild):
                # Inference chooses the target; fresh encoders choose the path's
                # start. Keep the original orientation frame and all IK limits.
                observation = {**observation, **fresh, 'episode_id':episode_id,
                               'lease_id':lease_id, 'step_id':first_step_id}
                waypoints = rebuild(observation, first_step_id)
                self._home_event('trajectory_rebuilt', waypoint_count=len(waypoints))
            else:
                # Providers without target-preserving rebuild support must not
                # submit a path built against a different starting pose.
                for arm in ('left', 'right'):
                    before, after = observation[arm+'_joints_deg'], fresh[arm+'_joints_deg']
                    if len(before) != len(after) or any(abs(a-b) > .25 for a,b in zip(before, after)):
                        raise RuntimeError('Home pose changed while planning')
        if not still_running():
            return
        if decision_callback is not None:
            # Freeze provider-owned containers before observation I/O can yield.
            # The callback and transport must inspect the same exact packet.
            waypoints, observation = deepcopy(waypoints), deepcopy(observation)
        if not isinstance(waypoints, list) or not 1 <= len(waypoints) <= MAX_WAYPOINTS_PER_PACKET:
            raise RuntimeError(f"Trajectory provider must return 1..{MAX_WAYPOINTS_PER_PACKET} waypoints")
        expected_steps = list(range(first_step_id, first_step_id + len(waypoints)))
        if expected_steps[-1] >= self._command_limit:
            raise RuntimeError("Trajectory exceeds the session command limit")
        allowed = {"step_id", "left_joints_deg", "right_joints_deg", "left_gripper", "right_gripper"}
        required = {"step_id", "left_joints_deg", "right_joints_deg"}
        for expected_step, waypoint in zip(expected_steps, waypoints):
            if not isinstance(waypoint, Mapping):
                raise RuntimeError("Trajectory waypoint must be an object")
            if set(waypoint) - allowed or not required.issubset(waypoint):
                raise RuntimeError("Trajectory waypoint does not match the v1 schema")
            if waypoint.get("step_id") != expected_step:
                raise RuntimeError("Trajectory waypoint steps must be contiguous")
        call_entry_observed_at = observation.get('observed_at')
        packet_baseline_observed_at = None
        receipt = None

        def baseline_current():
            if baseline_opt_in:
                try:
                    valid = (trajectory_cadence(getattr(provider, 'trajectory_cadence_hz', 10)) == plan_context['cadence_hz']
                             and check_baseline(deepcopy(receipt), deepcopy(waypoints), deepcopy(plan_context)) is True)
                except BaseException:
                    valid = False
                if not valid:
                    self._interactions.add('feedback_check', 'Packet baseline was retired; no motion sent',
                        state='reject', reason_code='packet_baseline_retired', step_id=first_step_id,
                        dispatched=False, executed_waypoints=0)
                    raise RuntimeError('Installed packet baseline receipt changed; packet refused')
        if baseline_opt_in:
            from .trajectory_provenance import validate_receipt
            try:
                receipt = consume_baseline(deepcopy(waypoints), first_step_id=first_step_id,
                                           context=deepcopy(plan_context))
                baseline = validate_receipt(receipt, waypoints, plan_context, now=time.time(),
                                            planning_observed_at=call_entry_observed_at)
            except BaseException:
                self._interactions.add('feedback_check', 'Packet baseline could not be verified; no motion sent',
                    state='reject', reason_code='packet_baseline_invalid', step_id=first_step_id,
                    dispatched=False, executed_waypoints=0)
                raise RuntimeError('Installed packet baseline receipt is invalid; packet refused') from None
            if not still_running():
                return
            baseline_current()
            observation = {**observation, **baseline}
            packet_baseline_observed_at = baseline['observed_at']
            self._interactions.add('observation', 'Measured baseline used by this packet limiter',
                step_id=first_step_id, observed_at=packet_baseline_observed_at,
                planning_observed_at=call_entry_observed_at, feedback_basis='provider_limiter_baseline',
                packet_sha256=receipt['packet_sha256'], source='hardware', settled=baseline['settled'],
                left_joints_deg=list(baseline['left_joints_deg']), right_joints_deg=list(baseline['right_joints_deg']),
                left_gripper=baseline['left_gripper'], right_gripper=baseline['right_gripper'])
        path_segments = []
        measure = getattr(provider, 'measured_step_displacement', None)
        previous = observation
        if callable(measure):
            try:
                for waypoint in waypoints:
                    current = {**previous, **waypoint, 'settled': True}
                    path_segments.append(measure(previous, current))
                    previous = current
            except Exception:
                path_segments = []
        cadence_hz = trajectory_cadence(getattr(provider, "trajectory_cadence_hz", 10))
        trajectory_id = f"traj_{episode_id}_{first_step_id}"
        if _alternative_sequence:
            trajectory_id += f"_alternative_{_alternative_sequence}"
        state = {
            "trajectory_id": trajectory_id,
            "path_segments": path_segments,
            "state": "dispatching",
            "cadence_hz": cadence_hz,
            "first_step_id": expected_steps[0],
            "last_step_id": expected_steps[-1],
            "waypoint_count": len(expected_steps),
            "final_target": dict(waypoints[-1]),
            "progress_count": 0,
            "last_progress_step_id": None,
            "final_observation_received": False,
            "dispatched_at": None,
            "dispatch_started_monotonic": time.monotonic(),
            "planning_started_monotonic": model_started,
            "model_s": None if _alternative_sequence else getattr(provider, "last_step_model_s", None),
            "start_feedback": {k: observation.get(k) for k in (
                'settled', 'left_joints_deg', 'right_joints_deg', 'left_gripper', 'right_gripper')},
            "step_number": step_number,
            "gap_s": max(0.0, model_started - previous_completed) if previous_completed is not None else None,
        }
        if decision_callback is not None:
            # Apply the transport's exact numeric/shape validation before a
            # trusted enforcement decision. Ignore normalized copies: callbacks
            # have no path to rewrite native packet targets.
            from .session import _trajectory_waypoints
            _trajectory_waypoints(waypoints, self._joint_counts)
            decision_observation = observation
            if observation.get('source') == 'hardware':
                def checked_session():
                    if not still_running():
                        return False
                    try:
                        live = source_session_api.get_session(session_id)
                    except BaseException:
                        if not still_running():
                            return False
                        raise RuntimeError('Installed trajectory decision feedback is unavailable; packet refused') from None
                    if not still_running():
                        return False
                    if (not isinstance(live, Mapping) or live.get('session_id') != session_id
                            or live.get('status') != 'running' or live.get('episode_id') != episode_id
                            or live.get('lease_id') != lease_id
                            or type(live.get('latest_observation_step')) is not int
                            or live['latest_observation_step'] != first_step_id
                            or 'active_trajectory' not in live or live['active_trajectory'] is not None):
                        raise RuntimeError('Session changed before installed trajectory decision; packet refused')
                    return True

                def checked_station():
                    # A monitor sample alone cannot establish lease/cursor identity.
                    # Sandwich a fresh station read between authoritative session
                    # checks; never rewrite the packet built from the planning pose.
                    if not checked_session():
                        return None
                    baseline_current()
                    try:
                        response = source_session_api.get_robot_observation(source_robot_id)
                    except BaseException:
                        if not still_running():
                            return None
                        raise RuntimeError('Installed trajectory decision feedback is unavailable; packet refused') from None
                    if not still_running():
                        return None
                    fresh = (response.get('observation') or response.get('payload') or response) if isinstance(response, Mapping) else None
                    if (not isinstance(fresh, Mapping) or fresh.get('jetson_id') != source_robot_id
                            or fresh.get('robot_id', source_robot_id) != source_robot_id
                            or fresh.get('source') != 'hardware'):
                        raise RuntimeError('Robot changed before installed trajectory decision; packet refused')
                    if not checked_session():
                        return None
                    baseline_current()
                    decision, reason = feedback_decision(fresh, fresh, now=time.time(), require_home=first_step_id == 0)
                    if fresh.get('mode') in ('EXECUTING', 'HOMING'):
                        decision, reason = 'reject', 'station_not_explicitly_settled'
                    if decision != 'ready':
                        self._interactions.add('feedback_check', 'Hardware feedback blocked before Guard decision',
                                               state=decision, reason_code=reason, step_id=first_step_id,
                                               trajectory_id=trajectory_id, station=feedback_fields(fresh))
                        raise RuntimeError('Hardware feedback blocked before installed trajectory decision; packet refused')
                    return fresh
                fresh = checked_station()
                if fresh is None:
                    return
                from .trajectory_provenance import finite
                def pose_refusal(reason_code, message, **numbers):
                    self._interactions.add('feedback_check', 'Packet feedback validation refused; no motion sent',
                        state='reject', reason_code=reason_code, step_id=first_step_id,
                        trajectory_id=trajectory_id, dispatched=False, executed_waypoints=0, **numbers)
                    raise RuntimeError(message)
                def pose_difference(fresh):
                    previous_stamp, fresh_stamp = observation.get('observed_at'), fresh.get('observed_at')
                    if (not finite(previous_stamp) or not finite(fresh_stamp)
                            or fresh_stamp < previous_stamp):
                        pose_refusal('planning_feedback_clock_invalid',
                            'Feedback clock changed before installed trajectory decision; packet refused')
                    pose_changed = False
                    max_joint_delta, max_gripper_delta = 0., 0.
                    for side, count in zip(('left', 'right'), self._joint_counts):
                        before, after = observation.get(side+'_joints_deg'), fresh.get(side+'_joints_deg')
                        if (not isinstance(before, (list, tuple)) or not isinstance(after, (list, tuple))
                                or len(before) != count or len(after) != count):
                            pose_refusal('planning_joint_shape_invalid',
                                'Joint pose changed before installed trajectory decision; packet refused')
                        if not all(finite(value) for value in (*before, *after)):
                            pose_refusal('planning_joint_nonfinite',
                                'Joint pose changed before installed trajectory decision; packet refused')
                        joint_delta = max((abs(a-b) for a,b in zip(before, after)), default=0.)
                        if not finite(joint_delta):
                            pose_refusal('planning_joint_nonfinite',
                                'Joint pose changed before installed trajectory decision; packet refused')
                        max_joint_delta = max(max_joint_delta, joint_delta)
                        pose_changed |= joint_delta > .25
                        if count:
                            grips = (observation.get(side+'_gripper'), fresh.get(side+'_gripper'))
                            if any(not finite(value) or not 0 <= value <= 1 for value in grips):
                                pose_refusal('planning_gripper_invalid',
                                    'Gripper pose changed before installed trajectory decision; packet refused')
                            grip_delta = abs(grips[0]-grips[1])
                            max_gripper_delta = max(max_gripper_delta, grip_delta)
                            pose_changed |= grip_delta > .01
                    if baseline_opt_in:
                        from .trajectory_provenance import measured_baseline
                        try:
                            measured_baseline(fresh, source_robot_id, now=time.time())
                        except (ValueError, TypeError, OverflowError):
                            self._interactions.add('feedback_check', 'Fresh packet feedback is unavailable; no motion sent',
                                state='reject', reason_code='packet_feedback_invalid_or_stale', step_id=first_step_id,
                                trajectory_id=trajectory_id, dispatched=False, executed_waypoints=0)
                            raise RuntimeError('Installed packet baseline receipt has no fresh hardware feedback; packet refused') from None
                    return pose_changed, max_joint_delta, max_gripper_delta
                def recover_pose(fresh, max_joint_delta, max_gripper_delta, *, phase):
                    if _alternative_sequence:
                        raise RuntimeError('Measured pose changed after owner selection; selected proposal withheld')
                    # Both checks are strictly before submission. A previous
                    # allow applies only to the discarded packet: fresh planning
                    # must pass Guard again, under the same bounded retry budget.
                    previous_stamp, fresh_stamp = observation.get('observed_at'), fresh.get('observed_at')
                    self._interactions.add('feedback_check', 'Measured pose changed before dispatch; no motion sent',
                        state='reject', reason_code=phase + '_pose_drift', phase=phase, step_id=first_step_id,
                        trajectory_id=trajectory_id, dispatched=False, executed_waypoints=0,
                        max_joint_delta_deg=max_joint_delta, max_gripper_delta=max_gripper_delta,
                        planning_observed_at=previous_stamp, observed_at=fresh_stamp)
                    # No dispatch/acceptance has occurred. A supported provider
                    # must explicitly resolve and discard this exact pending
                    # tool, then plan anew with fresh images at the SAME cursor.
                    # Never route Guard refusals or transport failures here.
                    discard = getattr(provider, 'discard_unsubmitted_trajectory', None)
                    replan = getattr(provider, 'build_trajectory', None)
                    if (not callable(discard) or not callable(replan)
                            or (first_step_id == 0 and self._home_registered)):
                        raise RuntimeError('Robot pose changed before dispatch; packet refused')
                    if _pose_replans >= MAX_POSE_REPLANS:
                        self._interactions.add('plan_recovery', 'Fresh-plan recovery limit reached; no new motion sent',
                            state='exhausted', reason_code='pre_dispatch_pose_changed', phase=phase,
                            retry_count=_pose_replans, retry_limit=MAX_POSE_REPLANS,
                            step_id=first_step_id, trajectory_id=trajectory_id,
                            dispatched=False, executed_waypoints=0)
                        raise RuntimeError('Robot pose kept changing while planning; recovery limit reached before dispatch')
                    if not still_running():
                        return
                    with self._lock:
                        if self._trajectory is not None or self._command_step_id != first_step_id:
                            raise RuntimeError('Command cursor changed before plan recovery; packet refused')
                    # Build from the new source, not an old planning-scene or
                    # image reference. Lease data stays private to the provider.
                    recovery_observation = {**self._public_observation(fresh),
                        'episode_id':episode_id, 'lease_id':lease_id, 'step_id':first_step_id}
                    reconcile = getattr(provider, 'refresh_reconciled_observation', None)
                    if callable(reconcile):
                        recovery_observation = reconcile(observation, recovery_observation)
                    context = dict(plan_context,
                        reason_code='pre_dispatch_pose_changed', dispatched=False, executed_waypoints=0)
                    if discard(deepcopy(waypoints), first_step_id=first_step_id,
                            observation=deepcopy(recovery_observation), context=context) is not True:
                        raise RuntimeError('Unsubmitted plan discard was not confirmed; packet refused')
                    if not still_running() or not checked_session():
                        return
                    self.update_monitor_observation(fresh)
                    self._interactions.add('plan_recovery', 'Robot pose changed; capturing a fresh view and replanning',
                        state='replanning', reason_code='pre_dispatch_pose_changed', phase=phase,
                        retry_count=_pose_replans+1, retry_limit=MAX_POSE_REPLANS,
                        step_id=first_step_id, trajectory_id=trajectory_id,
                        dispatched=False, executed_waypoints=0)
                    if not still_running():
                        return
                    return self._dispatch_trajectory(replan, provider, prompt,
                        recovery_observation, session_id, episode_id, lease_id, first_step_id,
                        _pose_replans=_pose_replans+1,
                        _recovery_source=(source_attempt_id,source_robot_id,source_session_api,source_api_origin),
                        _alternative_sequence=_alternative_sequence, _alternative_lineage=_alternative_lineage,
                        _alternative_expires_at=_alternative_expires_at)
                pose_changed, max_joint_delta, max_gripper_delta = pose_difference(fresh)
                fresh_stamp = fresh.get('observed_at')
                if pose_changed:
                    return recover_pose(fresh, max_joint_delta, max_gripper_delta, phase='planning')
                if not still_running():
                    return
                self.update_monitor_observation(fresh)
                decision_observation = {**observation, **self._public_observation(fresh),
                    'episode_id':episode_id, 'step_id':first_step_id, 'settled_after':fresh_stamp}
                self._interactions.add('observation', 'Fresh measured feedback before Guard decision',
                    step_id=first_step_id, trajectory_id=trajectory_id, observed_at=fresh_stamp,
                    planning_observed_at=call_entry_observed_at,
                    packet_baseline_observed_at=packet_baseline_observed_at,
                    feedback_basis='pre_dispatch_authoritative',
                    source='hardware', settled=fresh.get('settled'), homed=fresh.get('homed'),
                    left_joints_deg=list(fresh['left_joints_deg']), right_joints_deg=list(fresh['right_joints_deg']),
                    left_gripper=fresh.get('left_gripper'), right_gripper=fresh.get('right_gripper'))
                if not still_running():
                    return
            context = dict(attempt_id=source_attempt_id, session_id=session_id,
                episode_id=episode_id, robot_id=self._robot_id,
                trajectory_id=trajectory_id, first_step_id=first_step_id,
                cadence_hz=cadence_hz)
            if decision_observation is not observation:
                context.update(planning_observed_at=call_entry_observed_at,
                    decision_feedback_observed_at=decision_observation['observed_at'],
                    decision_feedback_basis='pre_dispatch_authoritative')
                if packet_baseline_observed_at is not None:
                    context['packet_baseline_observed_at'] = packet_baseline_observed_at
            observed_at = decision_observation.get('observed_at')
            if type(observed_at) in (int, float) and math.isfinite(observed_at):
                context['observed_at'] = observed_at
            if observation.get('source') in ('hardware', 'simulation'):
                context['source'] = observation['source']
            try:
                decision = decision_callback(deepcopy(waypoints), deepcopy(decision_observation), deepcopy(context))
            except BaseException:
                raise RuntimeError('Installed trajectory decision is unavailable; packet refused') from None
            # A Stop or replacement during a slow callback wins even over allow.
            if not still_running():
                return
            baseline_current()
            if not isinstance(decision, dict) or decision.get('decision') not in ('allow', 'reject'):
                raise RuntimeError('Installed trajectory decision is invalid; packet refused')
            if decision['decision'] != 'allow':
                raise RuntimeError('Installed trajectory decision refused this packet')
            if baseline_opt_in:
                # Guard and local evidence capture may take longer than the
                # original sample's age limit. Re-read the authoritative source;
                # never retimestamp the limiter receipt or replay changed targets.
                final_feedback = checked_station()
                if final_feedback is None:
                    return
                if final_feedback['observed_at'] < decision_observation['observed_at']:
                    pose_refusal('post_decision_feedback_clock_invalid',
                        'Feedback clock changed after installed trajectory decision; packet refused')
                changed, joint_delta, gripper_delta = pose_difference(final_feedback)
                if changed:
                    return recover_pose(final_feedback, joint_delta, gripper_delta, phase='post_decision')
                self.update_monitor_observation(final_feedback)
                if not still_running():
                    return
        with self._lock:
            if not still_running():
                return
            if self._trajectory is not None:
                raise RuntimeError("A trajectory is already active")
            self._trajectory = state
        if _alternative_lineage:
            self._interactions.add('alternative_checked_proposal','Selected proposal reached the native dispatch boundary',
                trajectory_id=trajectory_id,**_alternative_lineage,dispatched=False)
        self._interactions.add('packet_submit', f'Preparing {len(waypoints)} waypoints for checked submission',
                               trajectory_id=trajectory_id, cadence_hz=cadence_hz, waypoint_count=len(waypoints),
                               waypoints=waypoints)
        receipt: dict[str, Any] | None = None
        for attempt in range(self._submit_attempts):
            if not still_running():
                return
            if _alternative_sequence and (type(_alternative_expires_at) not in (int,float)
                    or not math.isfinite(_alternative_expires_at) or time.time()>_alternative_expires_at):
                raise RuntimeError('The explicit owner selection expired before native submission')
            server_started = time.monotonic()
            withheld_latency_ms = None
            try:
                receipt = self._session_api.submit_trajectory(
                    session_id,
                    episode_id,
                    lease_id,
                    trajectory_id,
                    cadence_hz,
                    waypoints,
                )
                break
            except UnsubmittedTrajectory as withheld:
                withheld_latency_ms = (time.monotonic()-server_started)*1000
                callback = self.trajectory_alternative
                select = getattr(provider,'select_unsubmitted_alternative',None)
                if (not callable(callback) or not callable(select)
                        or _alternative_sequence >= MAX_OWNER_ALTERNATIVES
                        or withheld.packet_sha256 != alternative_packet_digest(session_id,episode_id,lease_id,
                            trajectory_id,cadence_hz,waypoints,self._joint_counts)):
                    raise RuntimeError('No supported continuation for this withheld packet') from None
                with self._lock:
                    if not still_running():
                        return
                    if (self._trajectory is not state or state['state']!='dispatching'
                            or state['dispatched_at'] is not None):
                        raise RuntimeError('The withheld trajectory is no longer an unsent local packet')
                    self._trajectory = None
                request = dict(schema='native.owner_alternative.v1',attempt_id=source_attempt_id,
                    robot_id=source_robot_id,session_id=session_id,episode_id=episode_id,
                    trajectory_id=trajectory_id,first_step_id=first_step_id,cadence_hz=cadence_hz,
                    original_proposal_sha256=withheld.packet_sha256,offer_id=withheld.offer_id,
                    reason_code=withheld.reason_code,alternative_sequence=_alternative_sequence+1,
                    dispatched=False,executed_waypoints=0)
                self._interactions.add('packet_withheld','The exact packet was withheld before submission',
                    trajectory_id=trajectory_id,packet_sha256=withheld.packet_sha256,
                    offer_id=withheld.offer_id,dispatched=False,executed_waypoints=0)
                # No controller state lock is held while the owner chooses.
                try:
                    selected = callback(deepcopy(request))
                    if not still_running():
                        return
                    selected = validate_selection(selected,request,now=time.time())
                except BaseException:
                    if not still_running():
                        return
                    raise RuntimeError('A current explicit owner selection was not available; packet remains withheld') from None
                with self._lock:
                    if not still_running():return
                    if self._owner_alternative_attempt!=source_attempt_id:
                        self._owner_alternative_attempt=source_attempt_id
                        self._owner_alternative_consumed.clear()
                    if (selected['selection_id'] in self._owner_alternative_consumed
                            or len(self._owner_alternative_consumed)>=64):
                        raise RuntimeError('Owner selection was already consumed or reached its run limit')
                    self._owner_alternative_consumed.add(selected['selection_id'])
                def live_identity():
                    if not still_running():return False
                    if trajectory_cadence(getattr(provider,'trajectory_cadence_hz',10))!=cadence_hz:
                        raise RuntimeError('Native cadence changed while selecting the alternative')
                    live=source_session_api.get_session(session_id)
                    if not still_running():return False
                    if (not isinstance(live,Mapping) or live.get('session_id')!=session_id
                            or live.get('status')!='running' or live.get('episode_id')!=episode_id
                            or live.get('lease_id')!=lease_id or type(live.get('latest_observation_step')) is not int
                            or live['latest_observation_step']!=first_step_id
                            or 'active_trajectory' not in live or live['active_trajectory'] is not None):
                        raise RuntimeError('Native session changed before selected alternative')
                    return True
                if not live_identity():return
                raw=source_session_api.get_robot_observation(source_robot_id)
                if not still_running() or not live_identity():return
                fresh=(raw.get('observation') or raw.get('payload') or raw) if isinstance(raw,Mapping) else None
                if (not isinstance(fresh,Mapping) or fresh.get('jetson_id')!=source_robot_id
                        or fresh.get('source')!='hardware'):
                    raise RuntimeError('Fresh selected-robot feedback is unavailable for the alternative')
                ready,reason=feedback_decision(fresh,fresh,now=time.time(),require_home=first_step_id==0)
                if ready!='ready' or fresh.get('mode') in ('EXECUTING','HOMING'):
                    raise RuntimeError('Native feedback did not permit preparing the selected alternative')
                selected=validate_selection(selected,request,now=time.time())
                if not still_running():return
                refreshed={**self._public_observation(fresh),'episode_id':episode_id,'lease_id':lease_id,
                    'step_id':first_step_id}
                select_context=dict(request,max_commands=self._command_limit)
                try:
                    points=select(deepcopy(waypoints),observation=deepcopy(refreshed),
                        context=deepcopy(select_context),selection=deepcopy(selected))
                except BaseException:
                    if not still_running():return
                    raise RuntimeError('The selected alternative could not be prepared by this native provider') from None
                if not still_running() or not live_identity():return
                selected=validate_selection(selected,request,now=time.time())
                self.update_monitor_observation(fresh)
                self._interactions.add('owner_alternative_prepared','An explicitly selected new proposal will be checked',
                    original_trajectory_id=trajectory_id,original_proposal_sha256=withheld.packet_sha256,
                    selection_id=selected['selection_id'],option_id=selected['option_id'],
                    alternative_kind=selected['kind'],dispatched=False,executed_waypoints=0)
                selected=validate_selection(selected,request,now=time.time())
                if not still_running():return
                return self._dispatch_trajectory(lambda *_:deepcopy(points),provider,prompt,refreshed,
                    session_id,episode_id,lease_id,first_step_id,
                    _recovery_source=(source_attempt_id,source_robot_id,source_session_api,source_api_origin),
                    _alternative_sequence=_alternative_sequence+1,
                    _alternative_expires_at=selected['expires_at'],
                    _alternative_lineage=dict(original_trajectory_id=trajectory_id,
                        original_proposal_sha256=withheld.packet_sha256,selection_id=selected['selection_id']))
            except SessionAPIError:
                raise  # HTTP transport already exhausted its safe retry budget.
            except Exception:
                if attempt + 1 >= self._submit_attempts:
                    raise
            finally:
                self._note_latency(
                    "local_pre_submit_withheld" if withheld_latency_ms is not None else "server_trajectory_dispatch_rtt",
                    withheld_latency_ms if withheld_latency_ms is not None else (time.monotonic() - server_started) * 1000.0,
                )
        expected_ack = {
            "schema_version", "accepted", "duplicate", "session_id", "episode_id", "lease_id",
            "trajectory_id", "first_step_id", "last_step_id", "waypoint_count", "dispatched_at",
        }
        if receipt is None or set(receipt) != expected_ack:
            raise RuntimeError("Session API returned a malformed trajectory dispatch acknowledgement")
        if (
            receipt.get("schema_version") != SCHEMA_VERSION
            or receipt.get("accepted") is not True
            or not isinstance(receipt.get("duplicate"), bool)
            or receipt.get("session_id") != session_id
            or receipt.get("episode_id") != episode_id
            or receipt.get("lease_id") != lease_id
            or receipt.get("trajectory_id") != trajectory_id
            or receipt.get("first_step_id") != expected_steps[0]
            or receipt.get("last_step_id") != expected_steps[-1]
            or receipt.get("waypoint_count") != len(expected_steps)
            or not isinstance(receipt.get("dispatched_at"), (int, float))
        ):
            raise RuntimeError("Session API acknowledged the wrong trajectory")
        with self._lock:
            if not still_running():
                return
            assert self._trajectory is not None
            self._trajectory["state"] = "dispatched"
            self._trajectory["dispatched_at"] = float(receipt["dispatched_at"])
            self._episode_id = episode_id
            self._lease_id = lease_id
            self._command_step_id = expected_steps[-1] + 1
            self._submitted_step_ids.extend(expected_steps)
            self._packets_submitted += 1
            self._last_model_command = {
                "type": "joint_trajectory",
                "trajectory_id": trajectory_id,
                "cadence_hz": cadence_hz,
                "first_step_id": expected_steps[0],
                "last_step_id": expected_steps[-1],
                "waypoint_count": len(expected_steps),
                "provider": provider.public_config(),
            }
            self._last_action_submitted_monotonic = time.monotonic()
            self._interactions.add('packet_dispatched', 'AWS accepted the packet for dispatch; waiting for gateway acceptance',
                                   trajectory_id=trajectory_id, waypoint_count=len(waypoints))

    def _record_execution_time(self, trajectory, payload):
        start = trajectory.get('accepted_reported_at')
        end = payload.get('reported_at')
        if trajectory.get('execution_time_recorded') or not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            return
        elapsed = end - start
        if not math.isfinite(elapsed) or elapsed < 0:
            return
        trajectory['execution_robot_s'] = elapsed
        trajectory['execution_time_recorded'] = True
        self._run_metrics['execution_s'] += elapsed
        self._run_metrics['execution_packets'] += 1
        self._interactions.add('execution_timing', f'Robot execution: {elapsed:.2f}s', elapsed_s=elapsed,
                               trajectory_id=trajectory['trajectory_id'])

    def _trajectory_progress(self, payload: Mapping[str, Any]) -> None:
        with self._lock:
            trajectory = self._trajectory
            if trajectory is None:
                raise RuntimeError("Trajectory progress received without a local trajectory")
            if payload.get("trajectory_id") != trajectory["trajectory_id"]:
                raise RuntimeError("Trajectory progress belongs to another trajectory")
            if trajectory["state"] != "accepted":
                raise RuntimeError("Trajectory progress arrived before Jetson acceptance")
            step_id = payload.get("step_id")
            expected = trajectory["first_step_id"] + trajectory["progress_count"]
            if isinstance(step_id, bool) or not isinstance(step_id, int) or step_id != expected:
                raise RuntimeError(
                    f"Trajectory progress gap: expected {expected}, received {step_id}"
                )
            if not isinstance(payload.get("executed_at"), (int, float)):
                raise RuntimeError("Trajectory progress is missing executed_at")
            if self._analytics_run:
                self._analytics_run["execution_confirmed"] = True
            self._run_metrics['confirmed_waypoints'] += 1
            segments = trajectory.get('path_segments') or []
            if trajectory['progress_count'] < len(segments):
                segment = segments[trajectory['progress_count']]
                for side in ('left', 'right'):
                    self._run_metrics[side + '_path_m'] += segment.get(side + '_displacement_m', 0.0)
                self._run_metrics['distance_waypoints'] += 1
            trajectory["progress_count"] += 1
            trajectory["last_progress_step_id"] = step_id
            self._interactions.add('packet_progress',
                                   f'Executing waypoint {trajectory["progress_count"]}/{trajectory["waypoint_count"]}',
                                   trajectory_id=trajectory['trajectory_id'], step_id=step_id,
                                   progress_count=trajectory['progress_count'], waypoint_count=trajectory['waypoint_count'])

    def _trajectory_result(self, payload: Mapping[str, Any]) -> None:
        status = payload.get("status")
        with self._lock:
            result = {key: value for key, value in payload.items() if key != "replayed"}
            # Reconnecting replays the server's latest result even when we have
            # already validated that completion and dispatched the next packet.
            # Only an exact replay is redundant; unknown/changed results fail closed.
            if payload.get("replayed") is True and result == self._last_completed_trajectory_result:
                return
            trajectory = self._trajectory
            if trajectory is None:
                raise RuntimeError("Trajectory result received without a local trajectory")
            if payload.get("trajectory_id") != trajectory["trajectory_id"]:
                raise RuntimeError("Trajectory result belongs to another trajectory")
            if not isinstance(payload.get("reported_at"), (int, float)):
                raise RuntimeError("Trajectory result is missing reported_at")
            if status == "accepted":
                if trajectory["state"] not in {"dispatched", "accepted"}:
                    raise RuntimeError("Trajectory acceptance arrived out of order")
                self._apply_workspace_recovery(trajectory, payload.get("details") or {})
                if 'accepted_reported_at' not in trajectory:
                    trajectory['accepted_reported_at'] = payload['reported_at']
                    self._run_metrics['accepted_packets'] += 1
                trajectory.setdefault("accepted_monotonic", time.monotonic())
                trajectory["state"] = "accepted"
                self._interactions.add('packet_accepted', 'Gateway safety checks passed; executing packet',
                                       trajectory_id=trajectory['trajectory_id'])
                return
            if status in {"rejected", "aborted"}:
                self._record_execution_time(trajectory, payload)
                code = str(payload.get("code") or f"trajectory_{status}")
                message = str(payload.get("message") or status)
                self._interactions.add('packet_error', f'Gateway {status}: {code} — {message}',
                                       stage='gateway', code=code, status=status,
                                       reported_progress=trajectory['progress_count'],
                                       trajectory_id=trajectory['trajectory_id'])
                details = payload.get("details") or {}
                if (code in {"left_tip_outside_workspace", "right_tip_outside_workspace"}
                        and details.get("recoverable") is True):
                    count = trajectory["progress_count"]
                    if (details.get("workspace_recovery") != "held"
                            or details.get("hold") != "measured_position"
                            or details.get("next_step_id") != trajectory["last_step_id"] + 1
                            or type(details.get("executed_waypoints")) is not int
                            or details["executed_waypoints"] != count
                            or (status == "rejected" and (count != 0 or trajectory["state"] != "dispatched"))
                            or (status == "aborted" and (trajectory["state"] != "accepted"
                                or count > trajectory["waypoint_count"]
                                or payload.get("step_id") != min(trajectory["first_step_id"] + count,
                                                                 trajectory["last_step_id"])))):
                        raise RuntimeError("Workspace recovery has inconsistent hold or progress evidence")
                    failed = getattr(self._provider, "trajectory_failed", None)
                    if getattr(self._provider, 'supports_workspace_replanning', True) is False:
                        raise RuntimeError('Provider cannot revise a workspace-held trajectory; its cached packet will not be replayed')
                    if callable(failed):
                        failed(code, message, count, feedback=details)
                    self._workspace_feedback = dict(details, code=code, message=message)
                    self._workspace_replan_not_before = time.monotonic() + .25
                    self._last_completed_trajectory_result = deepcopy_dict(result)
                    self._trajectory = None
                    self._workspace_progress('Workspace boundary reached ('
                        + ', '.join(details.get('boundaries') or [code])
                        + '); holding measured pose and requesting a fresh plan', outcome='held')
                    return
                if (status == "aborted" and code == "joint_settle_timeout"
                        and (payload.get("details") or {}).get("recoverable") is True):
                    failed = getattr(self._provider, "trajectory_failed", None)
                    if (trajectory["state"] != "accepted"
                            or trajectory["progress_count"] != trajectory["waypoint_count"]
                            or payload.get("step_id") != trajectory["last_step_id"]
                            or not callable(failed)):
                        raise RuntimeError("Cannot safely return this settling failure to the model")
                    failed(code, message, trajectory["waypoint_count"])
                    self._last_completed_trajectory_result = deepcopy_dict(result)
                    self._trajectory = None
                    # The next measured observation triggers inference, with fresh images.
                    return
                raise RuntimeError(f"{code}: {message}")
            if status != "completed":
                raise RuntimeError(f"Unsupported trajectory result status: {status}")
            if trajectory["state"] != "accepted":
                raise RuntimeError("Trajectory completion arrived before acceptance")
            if trajectory["progress_count"] != trajectory["waypoint_count"]:
                raise RuntimeError("Trajectory completed before all waypoint progress")
            if trajectory["final_observation_received"] is not True:
                raise RuntimeError("Trajectory completed before its final settled observation")
            result_step = payload.get("step_id")
            if result_step is not None and result_step != trajectory["last_step_id"]:
                raise RuntimeError("Trajectory completion reported the wrong final step")
            self._record_execution_time(trajectory, payload)
            trajectory["state"] = "completed"
            self._last_completed_trajectory_result = deepcopy_dict(result)
            started = trajectory.get("dispatch_started_monotonic")
        if isinstance(started, (int, float)):
            self._note_latency("trajectory_total", (time.monotonic() - started) * 1000.0)
        with self._lock:
            final_payload = trajectory.get("final_payload")
            provider = self._provider
            self._trajectory = None
            mismatch = trajectory.get("final_position_mismatch")
            completed_at = time.monotonic()
            planning_started = trajectory.get("planning_started_monotonic")
            if isinstance(started, (int, float)) and isinstance(planning_started, (int, float)):
                timing = {
                    "step": trajectory["step_number"],
                    "planning_s": max(0.0, started - planning_started),
                    "model_s": trajectory.get("model_s"),
                    "execution_robot_s": trajectory.get("execution_robot_s"),
                    "path_m": sum(sum(segment.values()) for segment in trajectory['path_segments']) if len(trajectory.get('path_segments', [])) == trajectory['waypoint_count'] else None,
                    "arm_motion_s": max(0.0, completed_at - trajectory["accepted_monotonic"]) if "accepted_monotonic" in trajectory else None,
                    "movement_feedback_s": max(0.0, completed_at - started),
                    "total_s": max(0.0, completed_at - planning_started),
                    "gap_s": trajectory["gap_s"],
                    "outcome": "position_mismatch" if mismatch else "completed",
                }
                timing.update(left_displacement_m=None, right_displacement_m=None)
                measure = getattr(provider, "measured_step_displacement", None)
                if callable(measure) and final_payload:
                    try:
                        timing.update(measure(trajectory["start_feedback"], final_payload))
                    except Exception:
                        # Optional telemetry must never prevent feedback or the next step.
                        pass
                self._last_step_completed_monotonic = completed_at
                self._step_timings.append(timing)
                self._step_timings = self._step_timings[-200:]
                self._interactions.add("step_timing", f'Step {timing["step"]}: {timing["total_s"]:.2f}s', **timing)
            self._interactions.add('packet_error' if mismatch else 'packet_completed',
                                   mismatch['message'] if mismatch else f'Completed {trajectory["waypoint_count"]} waypoints; arms settled',
                                   trajectory_id=trajectory['trajectory_id'], waypoint_count=trajectory['waypoint_count'],
                                   feedback={k:final_payload.get(k) for k in ('left_joints_deg','right_joints_deg','left_gripper','right_gripper')} if final_payload else None)
        # A packet completing does not release the policy lease. Ask the policy
        # for its next packet using measured, settled feedback.
        if final_payload is not None:
            completed = getattr(provider, "trajectory_completed", None)
            if mismatch:
                provider.trajectory_failed("final_position_mismatch", mismatch["message"],
                                           trajectory["waypoint_count"], feedback=mismatch)
            elif callable(completed):
                completed(final_payload, trajectory["waypoint_count"])
            self._observation({}, final_payload)
            with self._lock:
                if self._trajectory is None and self._status == "stopped":
                    self._trajectory = trajectory
        else:
            raise RuntimeError("Completed packet has no measured final observation")

    def _apply_workspace_recovery(self, trajectory, details):
        if details.get("workspace_recovery") != "adjusted":
            return
        if trajectory.get("workspace_recovery") == details:
            return
        if trajectory.get("workspace_recovery") is not None:
            raise RuntimeError("Controller changed its workspace replacement")
        target = dict(trajectory["final_target"])
        for side, count in zip(("left", "right"), self._joint_counts):
            key = side + "_joints_deg"
            values = details.get(key)
            if (not isinstance(values, (list, tuple)) or len(values) != count
                    or any(type(value) not in (int, float) or not math.isfinite(value) for value in values)):
                raise RuntimeError("Workspace replacement is missing finite final joints")
            grip = details.get(side + "_gripper")
            if type(grip) not in (int, float) or not math.isfinite(grip) or not 0 <= grip <= 1:
                raise RuntimeError("Workspace replacement has an invalid gripper target")
            target[key], target[side + "_gripper"] = list(values), grip
        changed = details.get("changed_waypoints")
        if type(changed) is not int or not 1 <= changed <= trajectory["waypoint_count"]:
            raise RuntimeError("Workspace replacement has an invalid waypoint count")
        trajectory["final_target"] = target
        trajectory["workspace_recovery"] = deepcopy_dict(details)
        trajectory["path_segments"] = []  # Nominal path no longer describes execution.
        self._workspace_feedback = deepcopy_dict(details)
        adjusted = getattr(self._provider, "trajectory_adjusted", None)
        if callable(adjusted):
            adjusted(details)
        self._workspace_progress('Workspace boundary reached ('
            + ', '.join(details.get('boundaries') or ['boundary'])
            + '); executing a validated replacement', changed_waypoints=changed,
            orientation_relaxed=details.get('orientation_relaxed'), outcome='adjusted')

    def _workspace_progress(self, message, **details):
        sink = getattr(self._provider, 'interaction_sink', None)
        if callable(sink):
            sink('model_progress', message, progress_type='status', **details)
        else:
            self._interactions.add('model_progress', message, progress_type='status', **details)

    def _trajectory_final_observation(
        self,
        provider: ProviderAdapter,
        observation: Mapping[str, Any],
        observation_step: int,
    ) -> None:
        with self._lock:
            trajectory = self._trajectory
            if trajectory is None:
                raise RuntimeError("Final trajectory observation has no trajectory context")
            expected = trajectory["last_step_id"] + 1
            if observation_step != expected:
                raise RuntimeError(
                    f"Final trajectory observation gap: expected {expected}, received {observation_step}"
                )
            if trajectory["state"] != "accepted":
                raise RuntimeError("Final trajectory observation arrived before acceptance")
            if trajectory["progress_count"] != trajectory["waypoint_count"]:
                raise RuntimeError("Final trajectory observation arrived before all progress")
        if observation.get("settled") is not True:
            raise RuntimeError("Final trajectory observation must be settled")
        validator = getattr(provider, "validate_trajectory_final", None)
        if callable(validator):
            validator(observation)
        else:
            tolerance_deg = getattr(provider, "final_joint_tolerance_deg", math.degrees(.05))
            deviations = []
            for field in ("left_joints_deg", "right_joints_deg"):
                measured = observation.get(field)
                target = trajectory["final_target"][field]
                if not isinstance(measured, (list, tuple)) or len(measured) != len(target):
                    raise RuntimeError(f"Final trajectory observation missing {field}")
                if any(not math.isfinite(float(a)) for a in measured):
                    raise RuntimeError(f"Final trajectory observation has invalid {field}")
                for index, (actual, requested) in enumerate(zip(measured, target)):
                    delta = abs(float(actual) - float(requested))
                    if delta > tolerance_deg:
                        deviations.append(dict(joint=f"{field.split('_')[0]}_joint_{index}",
                                               measured_deg=float(actual), target_deg=float(requested),
                                               error_deg=delta))
            if deviations:
                if not callable(getattr(provider, "trajectory_failed", None)):
                    raise RuntimeError("Final trajectory position mismatch: provider cannot accept failed moves")
                message = "Final target not reached: " + "; ".join(
                    f"{d['joint']} measured {d['measured_deg']:.3f}°, requested {d['target_deg']:.3f}°, error {d['error_deg']:.3f}°"
                    for d in deviations)
                with self._lock:
                    trajectory["final_position_mismatch"] = dict(message=message, joints=deviations,
                        tolerance_deg=tolerance_deg,
                        measured={k:observation.get(k) for k in ('left_joints_deg','right_joints_deg','left_gripper','right_gripper')})
        with self._lock:
            assert self._trajectory is not None
            self._trajectory["final_observation_received"] = True

    def _recover_finished_trajectory(self) -> None:
        """Recover missed progress when a packet completed during disconnection.

        The server replays the final observation and result, but its snapshot no
        longer contains an active trajectory. Require the authenticated trace's
        acceptance and complete ordered progress before consuming that replay.
        """
        with self._lock:
            trajectory = self._trajectory
            session_id, episode_id, lease_id = self._session_id, self._episode_id, self._lease_id
        if trajectory is None or session_id is None:
            raise RuntimeError("Cannot recover an unknown completed trajectory")
        trace = self._session_api.get_episode_trace(session_id)
        trajectory_id = trajectory["trajectory_id"]

        def matching(field):
            values = trace.get(field, [])
            if not isinstance(values, list):
                raise RuntimeError("Trajectory recovery trace is malformed")
            matches = [v for v in values if isinstance(v, Mapping) and v.get("trajectory_id") == trajectory_id]
            for value in matches:
                if value.get("episode_id") != episode_id or value.get("lease_id") != lease_id:
                    raise RuntimeError("Trajectory recovery belongs to another episode or lease")
                if value.get("session_id", session_id) != session_id:
                    raise RuntimeError("Trajectory recovery belongs to another session")
            return matches

        results = matching("trajectory_results")
        failure = next((r for r in results if r.get("status") in {"rejected", "aborted", "stopped"}), None)
        workspace_failure = (failure is not None and failure.get('status') in {'rejected', 'aborted'}
                             and failure.get('code') in {'left_tip_outside_workspace', 'right_tip_outside_workspace'}
                             and (failure.get('details') or {}).get('recoverable') is True)
        recoverable = workspace_failure or (failure is not None and failure.get('status') == 'aborted'
                       and failure.get('code') == 'joint_settle_timeout'
                       and (failure.get('details') or {}).get('recoverable') is True)
        if failure is not None and not recoverable:
            raise RuntimeError(f"Trajectory failed while disconnected: {failure.get('code') or failure['status']}")
        statuses = (["rejected"] if workspace_failure and failure['status'] == 'rejected'
                    else ["accepted", "aborted" if recoverable else "completed"])
        if [r.get("status") for r in results] != statuses:
            raise RuntimeError("Trajectory recovery requires recorded acceptance and completion")
        progress = matching("trajectory_progress")
        count = ((failure.get('details') or {}).get('executed_waypoints') if workspace_failure
                 else trajectory['waypoint_count'])
        if type(count) is not int or not 0 <= count <= trajectory['waypoint_count']:
            raise RuntimeError("Workspace recovery trace has invalid progress")
        expected = list(range(trajectory["first_step_id"], trajectory["first_step_id"] + count))
        if [p.get("step_id") for p in progress] != expected:
            raise RuntimeError("Trajectory recovery has incomplete or unordered progress")
        if any(not isinstance(p.get("executed_at"), (int, float)) for p in progress):
            raise RuntimeError("Trajectory recovery is missing execution timestamps")
        with self._lock:
            trajectory["state"] = "dispatched" if statuses == ['rejected'] else "accepted"
            if statuses[0] == 'accepted':
                self._apply_workspace_recovery(trajectory, results[0].get('details') or {})
            trajectory["progress_count"] = len(progress)
            trajectory["last_progress_step_id"] = expected[-1] if expected else None
            # Validate the replayed settled observation through the normal path.
            trajectory["final_observation_received"] = False
        if recoverable:
            # Consume the authenticated failure before the replayed observation.
            self._trajectory_result(failure)

    def _recover_trajectory(self, active: Mapping[str, Any]) -> None:
        if active.get('state') == 'accepted':
            # Active snapshots omit accepted details. Read the authenticated
            # acceptance before validating a replayed final observation.
            trace = self._session_api.get_episode_trace(self._session_id)
            accepted = [r for r in trace.get('trajectory_results', [])
                        if r.get('trajectory_id') == active.get('trajectory_id') and r.get('status') == 'accepted']
            if len(accepted) != 1 or accepted[0].get('episode_id') != self._episode_id or accepted[0].get('lease_id') != self._lease_id:
                raise RuntimeError('Active trajectory has no authenticated acceptance')
            with self._lock:
                self._apply_workspace_recovery(self._trajectory, accepted[0].get('details') or {})
        with self._lock:
            trajectory = self._trajectory
            if trajectory is None:
                raise RuntimeError("Cannot recover an unknown active trajectory")
            for key in ("trajectory_id", "first_step_id", "last_step_id", "waypoint_count"):
                if active.get(key) != trajectory.get(key):
                    raise RuntimeError(f"Active trajectory snapshot changed {key}")
            state = active.get("state")
            if state not in {"dispatched", "accepted"}:
                raise RuntimeError("Active trajectory snapshot has an invalid state")
            progress_count = active.get("progress_count")
            if (
                isinstance(progress_count, bool)
                or not isinstance(progress_count, int)
                or not 0 <= progress_count <= trajectory["waypoint_count"]
            ):
                raise RuntimeError("Active trajectory snapshot has invalid progress")
            expected_last = None if progress_count == 0 else trajectory["first_step_id"] + progress_count - 1
            if active.get("last_progress_step_id") != expected_last:
                raise RuntimeError("Active trajectory snapshot progress cursor is inconsistent")
            if not isinstance(active.get("final_observation_received"), bool):
                raise RuntimeError("Active trajectory snapshot lacks final observation state")
            trajectory["state"] = state
            trajectory["progress_count"] = progress_count
            trajectory["last_progress_step_id"] = expected_last
            trajectory["final_observation_received"] = active["final_observation_received"]
            if isinstance(active.get("dispatched_at"), (int, float)):
                trajectory["dispatched_at"] = float(active["dispatched_at"])

    def _trajectory_status(self) -> dict[str, Any] | None:
        if self._trajectory is None:
            return None
        return {
            key: self._trajectory.get(key)
            for key in (
                "trajectory_id", "state", "cadence_hz", "first_step_id", "last_step_id",
                "waypoint_count", "progress_count", "last_progress_step_id",
                "final_observation_received", "dispatched_at",
            )
        }

    def _note_latency(self, stage: str, elapsed_ms: float) -> None:
        report: str | None = None
        with self._lock:
            stats = self._latency.setdefault(
                stage, {"count": 0, "total_ms": 0.0, "last_ms": 0.0, "max_ms": 0.0}
            )
            stats["count"] = int(stats["count"]) + 1
            stats["total_ms"] = float(stats["total_ms"]) + elapsed_ms
            stats["last_ms"] = elapsed_ms
            stats["max_ms"] = max(float(stats["max_ms"]), elapsed_ms)
            now = time.monotonic()
            if now - self._last_latency_log_monotonic >= 2.0:
                fields = []
                for name, values in sorted(self._latency.items()):
                    count = int(values["count"])
                    average = float(values["total_ms"]) / count
                    fields.append(
                        f"{name}={average:.1f}/{float(values['max_ms']):.1f}ms n={count}"
                    )
                report = "[lat] " + " ".join(fields)
                self._last_latency_log_monotonic = now
        if report:
            print(report, flush=True)

    def _latency_status(self) -> dict[str, dict[str, float | int]]:
        result: dict[str, dict[str, float | int]] = {}
        for name, values in self._latency.items():
            count = int(values["count"])
            result[name] = {
                "count": count,
                "last_ms": round(float(values["last_ms"]), 2),
                "avg_ms": round(float(values["total_ms"]) / count, 2),
                "max_ms": round(float(values["max_ms"]), 2),
            }
        return result

    @staticmethod
    def _public_observation(payload: Mapping[str, Any]) -> dict[str, Any]:
        def numbers(value: Any) -> list[float]:
            if not isinstance(value, (list, tuple)):
                return []
            return [float(item) for item in value if isinstance(item, (int, float))]

        images: dict[str, dict[str, str]] = {}
        raw_images = payload.get("images", {})
        if isinstance(raw_images, Mapping):
            for raw_name, raw_image in raw_images.items():
                url: Any = raw_image
                if isinstance(raw_image, Mapping):
                    url = raw_image.get("url") or raw_image.get("frame_url") or raw_image.get("image_url")
                if isinstance(url, str) and url.startswith(("/", "https://", "http://", "data:image/")):
                    images[str(raw_name)] = {"url": url}
        fallback_url = payload.get("frame_url") or payload.get("image_url") or payload.get("camera_url")
        if not images and isinstance(fallback_url, str) and fallback_url.startswith(("/", "https://", "http://", "data:image/")):
            images["camera"] = {"url": fallback_url}
        return {
            "jetson_id": payload.get("jetson_id") if isinstance(payload.get("jetson_id"), str) else None,
            "episode_id": payload.get("episode_id"),
            "step_id": payload.get("step_id"),
            "observed_at": payload.get("observed_at"),
            "source": payload.get("source") if payload.get("source") in {"simulation", "hardware"} else None,
            "mode": payload.get("mode"),
            "homed": payload.get("homed") if isinstance(payload.get("homed"), bool) else None,
            "settled": payload.get("settled") if isinstance(payload.get("settled"), bool) else None,
            "left_joints_deg": numbers(payload.get("left_joints_deg")),
            "right_joints_deg": numbers(payload.get("right_joints_deg")),
            "left_gripper": payload.get("left_gripper"),
            "right_gripper": payload.get("right_gripper"),
            "safety": {
                "ok": payload.get("safety", {}).get("ok") is True,
                "estop_engaged": payload.get("safety", {}).get("estop_engaged"),
                "contact_count": payload.get("safety", {}).get("contact_count"),
                "active_contacts": payload.get("safety", {}).get("active_contacts"),
                "reason": payload.get("safety", {}).get("reason"),
            } if isinstance(payload.get("safety"), Mapping) else None,
            "images": images,
        }

    def _run_loop(self, max_steps: int | None) -> None:
        with self._lock:
            provider = self._provider
            publisher = self._conversation_publisher
            # Native review happens after the control session has stopped.
            # Keep its public status stream open until that review completes.
            if callable(getattr(provider, 'review_after_session_stop', None)):
                self._conversation_review_publisher = publisher
            self._last_stop_reason=None
        try:
            while not self._stop_event.is_set():
                self._poll_home_scene()
                try:
                    self.process_next_event(0.5)
                except TimeoutError:
                    continue
                except ConnectionError as exc:
                    self._record_event_disconnect(exc)
                    if not self._reconnect_events():
                        return
                    continue
                with self._lock:
                    if max_steps is not None and self._command_step_id >= max_steps:
                        self.stop("max_steps")
                        return
        except Exception as exc:
            if self._stop_event.is_set():
                return
            # Inference/dispatch may fail after the robot has already expired
            # the session, before this worker can consume its queued timeout event.
            with self._lock:
                failed_session = self._session_id
                deadline_cancelled = (failed_session is not None and
                                      self._deadline_cancelled_session == failed_session)
            if deadline_cancelled:
                # The provider observed our selected-duration deadline before
                # the gateway's terminal event arrived. Preserve that cause.
                try:
                    self._session_api.stop_session(failed_session, reason='policy_runtime_timeout')
                except Exception:
                    pass
                self._lifecycle({}, {"state": "timed_out", "reason": "policy_runtime_timeout"})
                self._close_events()
                return
            if failed_session is not None:
                try:
                    terminal = self._session_api.get_session(failed_session)
                    if terminal.get("status") == "timed_out":
                        self._lifecycle({}, {"state": "timed_out", "reason": "session_timeout"})
                        self._close_events()
                        return
                    if terminal.get("status") == "safety_aborted":
                        # A controller-local policy blocks event consumption while
                        # polling. Its native abort can close the lease before the
                        # next poll; recover the saved cause instead of reporting
                        # the secondary inactive-session response.
                        try:
                            trace = self._session_api.get_episode_trace(failed_session)
                            errors = trace.get("errors") or []
                            if errors:
                                self._handle_error(dict(errors[-1], category="hardware_safety", terminal=True))
                        except Exception:
                            pass
                        self._lifecycle({}, {"state": "safety_aborted"})
                        self._close_events()
                        return
                except Exception:
                    pass  # No authoritative terminal state: retain the original error.
            with self._lock:
                session_id = self._session_id
                self._error = f"{type(exc).__name__}: {exc}"
                self._status = "disconnected" if isinstance(exc, ConnectionError) else "stopped"
                self._stop_event.set()
                self._interactions.add('error', self._error)
            if session_id is not None:
                try:
                    self._session_api.stop_session(session_id)
                except Exception:
                    pass
            self._close_events()
        finally:
            self._cancel_home_plan(provider)
            review = getattr(provider, 'review_after_session_stop', None)
            if callable(review):
                try:
                    provider.review_cancelled=lambda:(self._last_stop_reason!='policy_complete'
                        or bool(self._error) or self._operator_requested or self._provider is not provider)
                    review()
                except Exception as exc:
                    self._interactions.add('error', 'Post-session outcome review failed',
                                           error_type=type(exc).__name__)
            if publisher:
                publisher.close()
            with self._lock:
                if getattr(self, '_conversation_review_publisher', None) is publisher:
                    self._conversation_review_publisher = None


    def _record_event_disconnect(self, exc: ConnectionError) -> None:
        self._interactions.add('reconnecting', 'Server contact issue — reconnecting to the same session')
        # Exception messages may contain URLs/headers. Preserve diagnostic types
        # and numeric errno only, never credentials or arbitrary exception text.
        cause = exc.__cause__ or exc
        errno = getattr(cause, "errno", None)
        with self._lock:
            event = {
                "type": "event_stream_disconnect",
                "timestamp": time.time(),
                "cause_type": type(cause).__name__,
                "errno": errno if isinstance(errno, int) else None,
                "previous_event_type": self._last_event_type,
            }
            self._run_events.append(event)
            self._run_events = self._run_events[-512:]
        print(
            f"[connect] event_stream_disconnect cause={event['cause_type']} "
            f"errno={event['errno']} previous_event={event['previous_event_type']}",
            flush=True,
        )

    def _reconnect_events(self) -> bool:
        """Pause command processing and reconnect only to the same capability-scoped session."""
        last_error: Exception | None = None
        for attempt in range(3):
            if self._stop_event.is_set():
                return False
            with self._lock:
                session_id = self._session_id
            if session_id is None:
                return False
            try:
                state = self._session_api.get_session(session_id)
                status = str(state.get("status", ""))
                if self._is_terminal(status):
                    with self._lock:
                        self._status = status
                        self._stop_event.set()
                    self._close_events()
                    return False
                replacement = self._session_api.open_events(session_id)
                with self._lock:
                    previous, self._events = self._events, replacement
                if previous is not None:
                    previous.close()
                return True
            except Exception as exc:
                last_error = exc
                time.sleep(0.25 * (attempt + 1))
        raise ConnectionError(
            f"Server contact issue — event stream reconnect failed: {type(last_error).__name__}"
        ) from last_error

    @staticmethod
    def _is_terminal(status: str) -> bool:
        return status == "safety_aborted" or status in TERMINAL_STATES

    def _close_events(self) -> None:
        with self._lock:
            events, self._events = self._events, None
            if (self._conversation_publisher and self._conversation_publisher is not
                    getattr(self, '_conversation_review_publisher', None)):
                self._conversation_publisher.close()
        if events is not None:
            events.close()


def deepcopy_dict(value: Mapping[str, Any]) -> dict[str, Any]:
    return {key: deepcopy_dict(item) if isinstance(item, dict) else item for key, item in value.items()}


def safe_context(value: Any, depth: int = 0) -> Any:
    """Bound untrusted safety context while preserving useful local diagnostics."""
    if depth >= 4:
        return "[truncated]"
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, Mapping):
        return {
            str(key)[:100]: safe_context(item, depth + 1)
            for key, item in list(value.items())[:32]
        }
    if isinstance(value, (list, tuple)):
        return [safe_context(item, depth + 1) for item in value[:32]]
    return str(value)[:500]
