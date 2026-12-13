"""Real controller lifecycle tests through the hosted ASGI HTTP boundary."""
import asyncio
import io
import json
from pathlib import Path
import shutil
import sys
import time
import unittest
from unittest.mock import patch
from urllib import error, request

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import playground as hosted
from remote_yam.providers import ScriptedAdapter, PolicyComplete, OpenAIAdapter
from remote_yam.session import MockSessionAPI
from remote_yam.cameras import CameraFrame


class HeldProvider(ScriptedAdapter):
    def __init__(self, key):
        super().__init__([])
        self._api_key = key


class HostedTests(unittest.IsolatedAsyncioTestCase):
    async def test_camera_preview_script_is_public_without_starting_a_visitor_or_robot(self):
        initial_apis = len(self.apis)
        code, document, _ = await self.call('/')
        self.assertEqual(code, 200)
        self.assertIn(b'src="/static/camera-preview.js"', document)
        code, script, headers = await self.call('/static/camera-preview.js')
        self.assertEqual(code, 200)
        self.assertEqual(script, (ROOT / 'static/camera-preview.js').read_bytes())
        self.assertEqual(headers[b'content-type'], b'text/javascript; charset=utf-8')
        self.assertNotIn(b'set-cookie', headers)
        for path, method in (('/static/camera-preview.js', 'POST'),
                ('/static/camera-preview.js/extra', 'GET'), ('/static/unknown.js', 'GET'),
                ('/api/stop', 'POST'), ('/api/status', 'GET')):
            with self.subTest(path=path, method=method):
                self.assertEqual((await self.call(path, method=method))[0], 401)
        self.assertEqual((await self.call('/static/camera-preview.js', extra={'host':'other.invalid'}))[0], 421)
        self.assertFalse(self.app.visitors)
        self.assertFalse(self.providers)
        self.assertEqual(len(self.apis), initial_apis)
        for api in self.apis:
            self.assertFalse(api.create_requests or api.action_log or api.trajectory_log)

    async def test_hosted_works_gallery_has_public_snapshots_without_robot_sessions(self):
        from html.parser import HTMLParser
        class Links(HTMLParser):
            def __init__(self):
                super().__init__(); self.images = []
            def handle_starttag(self, tag, attrs):
                if tag == 'img' and dict(attrs).get('src'):
                    self.images.append(dict(attrs)['src'])
        initial_apis = len(self.apis)
        for route in ('/hosted_works', '/hosted_works/'):
            code, body, _ = await self.call(route, extra={'sec-fetch-site':'cross-site'})
            self.assertEqual(code, 200)
            self.assertIn(b'Hosted Works', body)
        links = Links(); links.feed(body.decode())
        self.assertEqual(len(links.images), 3)
        for removed in (b'RoboHarness', b'RoboSkills', b'EmbodiedEvo', b'MEMO', b'Agent as Policy'):
            self.assertNotIn(removed, body)
        for retained in (b'ClawMetry', b'Spotter', b'Completion-Aware Guidance'):
            self.assertIn(retained, body)
        for route in ('/research', '/research/'):
            code, _, headers = await self.call(route, extra={'sec-fetch-site':'cross-site'})
            self.assertEqual(code, 308)
            self.assertEqual(headers[b'location'], b'/hosted_works/')
        for asset in links.images + ['/static/research/gallery.css', '/static/research/gallery.js']:
            code, data, headers = await self.call(asset)
            self.assertEqual(code, 200, asset)
            self.assertTrue(data)
        for forbidden in ('../hosted.html', '%2e%2e/hosted.html', 'missing.webp', 'index.html'):
            self.assertEqual((await self.call('/static/research/' + forbidden))[0], 404)
        self.assertEqual((await self.call('/api/robots', extra={'sec-fetch-site':'cross-site'}))[0], 403)
        self.assertFalse(self.app.visitors)
        self.assertEqual(len(self.apis), initial_apis)

    async def test_task_suggestions_follow_robot_and_saved_overrides_without_starting_run(self):
        from remote_yam.task_suggestions import DEFAULTS, save_suggestions
        path = self.app.root / 'task-suggestions.sqlite3'
        with patch.dict('os.environ', {'YAM_TASK_SUGGESTIONS_DATABASE': str(path)}):
            code, data, _ = await self.call('/api/task-suggestions')
            self.assertEqual((code, data), (200, {'robot_id':'yam-1', 'suggestions':DEFAULTS['yam-1']}))
            values = ['Lift the apple', 'Move the markers', 'Stack two blocks']
            save_suggestions(path, 'yam-1', values)
            self.assertEqual((await self.call('/api/task-suggestions'))[1]['suggestions'], values)
            self.app.robot_id = 'yam-2'
            self.assertEqual((await self.call('/api/task-suggestions'))[1]['suggestions'], DEFAULTS['yam-2'])
            self.assertEqual((await self.call('/api/task-suggestions', extra={'sec-fetch-site':'cross-site'}))[0], 403)
            self.assertEqual((await self.call('/api/task-suggestions', method='POST'))[0], 401)
            self.assertFalse(self.app.visitors)
            self.assertFalse(self.providers)

    async def test_live_viewers_only_count_watching_sessions_and_deduplicate_tabs(self):
        first, second = await self.session(), await self.session()
        code, data, _ = await self.call('/api/status')
        self.assertEqual(code, 401)
        _, data, _ = await self.call('/api/status', **first)
        self.assertEqual(data['live_viewer_count'], 0)
        for _ in range(2):
            _, data, _ = await self.call('/api/status', extra={'x-yam-watching':'1'}, **first)
            self.assertEqual(data['live_viewer_count'], 1)
        # A background tab sharing the first cookie must not remove its visible tab.
        _, data, _ = await self.call('/api/status', extra={'x-yam-watching':'0'}, **first)
        self.assertEqual(data['live_viewer_count'], 1)
        _, data, _ = await self.call('/api/status', extra={'x-yam-watching':'1'}, **second)
        self.assertEqual(data['live_viewer_count'], 2)
        self.assertFalse(self.providers, 'Watching must never start a robot policy')
        self.assertNotIn('cookie', data)
        self.assertNotIn('watchers', data)

    async def test_live_viewers_expire_without_a_visible_heartbeat(self):
        first, second = await self.session(), await self.session()
        await self.call('/api/status', extra={'x-yam-watching':'1'}, **first)
        await self.call('/api/status', extra={'x-yam-watching':'1'}, **second)
        first_visitor, second_visitor = self.app.visitors.values()
        first_visitor.last_watched -= hosted.LIVE_VIEWER_SECONDS
        _, data, _ = await self.call('/api/status', extra={'x-yam-watching':'0'}, **first)
        self.assertEqual(data['live_viewer_count'], 1)
        second_visitor.retired = True
        _, data, _ = await self.call('/api/status', **first)
        self.assertEqual(data['live_viewer_count'], 0)
        second_visitor.retired = False

    async def test_live_viewer_script_is_publicly_served(self):
        code, body, _ = await self.call('/static/live-viewers.js')
        self.assertEqual(code, 200)
        self.assertIn(b'window.yamLiveViewers', body)

    async def test_public_label_export_is_separate_from_runner_assessments(self):
        code, data, _ = await self.call('/api/run-labels')
        self.assertEqual(code, 200)
        self.assertEqual(data['version'], 1)
        self.assertEqual(len(data['runs']), 416)
        self.assertEqual(self.app.run_assessments.summaries(), {})
        code, _, _ = await self.call('/static/run-labels.js')
        self.assertEqual(code, 200)

    async def test_cloud_label_summary_preserves_outcomes_and_scoped_replay_evidence(self):
        code, full, _ = await self.call('/api/run-labels')
        self.assertEqual(code, 200)
        code, compact, _ = await self.call('/api/run-labels', query='summary=1')
        self.assertEqual(code, 200)
        self.assertEqual(len(compact['runs']), len(full['runs']))
        self.assertLess(len(json.dumps(compact)), len(json.dumps(full)) / 4)
        for original, row in zip(full['runs'], compact['runs']):
            self.assertEqual(row['episode_id'], original['episode_id'])
            self.assertEqual(row['robot_id'], original['robot_id'])
            self.assertEqual(row['auto_assessment'], {key:original['auto_assessment'][key] for key in ('label', 'model')})
            self.assertEqual(row['human_review'], {'label':original['human_review']['label']} if original['human_review'] else None)
        run = full['runs'][0]
        from urllib.parse import urlencode
        query = urlencode({key:run[key] for key in ('episode_id', 'robot_id')})
        self.assertEqual((await self.call('/api/run-labels', query=query))[1]['runs'], [run])
        self.assertEqual((await self.call('/api/run-labels', query=query+'&robot_id=wrong'))[0], 400)
        self.assertEqual((await self.call('/api/run-labels', query='episode_id='+run['episode_id']+'&robot_id=other'))[1]['runs'], [])
        self.assertFalse(self.app.visitors)
        self.assertEqual(self.app.run_assessments.summaries(), {})

    async def test_model_catalog_requires_session_csrf_and_keeps_keys_private(self):
        with patch('remote_yam.model_catalog.discover_models', return_value={
                'models':[{'id':'gpt-6.1-sol','label':'Sol 6.1'}], 'source':'provider'}) as discover:
            payload = {'provider':'openai','api_key':'private-catalog-key'}
            self.assertEqual((await self.call('/api/models', method='POST', payload=payload))[0], 401)
            browser = await self.session()
            self.assertEqual((await self.call('/api/models', method='POST', payload=payload,
                cookie=browser['cookie'], csrf='wrong'))[0], 403)
            discover.assert_not_called()
            code, data, _ = await self.call('/api/models', method='POST', payload=payload, **browser)
            self.assertEqual(code, 200)
            discover.assert_called_once_with('openai','private-catalog-key')
            self.assertNotIn('private-catalog-key', json.dumps(data))
            visitor = list(self.app.visitors.values())[-1]
            self.assertFalse(visitor.saved_keys)
            self.assertEqual(visitor.controller.status()['status'], 'idle')
            self.assertFalse(self.providers)
            visitor.saved_keys['openai'] = 'saved-private-key'
            await self.call('/api/models', method='POST', payload={'provider':'openai'}, **browser)
            discover.assert_called_with('openai','saved-private-key')
            self.assertEqual((await self.call('/api/models', method='POST',
                payload={'provider':'codex'}, **browser))[0], 400)

    async def test_new_model_reaches_verification_and_provider_without_replacement(self):
        self.app.local_codex = True
        browser = await self.session()
        calls = []
        original = self.app.provider_factory
        def factory(name, key, model, directory):
            calls.append((name, model))
            return original(name, key, model, directory)
        self.app.provider_factory = factory
        with patch('remote_yam.subscription_setup.verify_subscription', return_value={
                'ready':True,'setup_prompt':''}) as verify:
            code, _, _ = await self.call('/api/codex/check', method='POST',
                payload={'model':'gpt-6.1-sol'}, **browser)
            self.assertEqual(code, 200)
            verify.assert_called_with('codex', 'gpt-6.1-sol')
            code, _, _ = await self.call('/api/run', method='POST', payload={
                'provider':'codex','model':'gpt-6.1-sol','prompt':'Move the block'}, **browser)
            self.assertEqual(code, 200)
            verify.assert_called_with('codex', 'gpt-6.1-sol')
        self.assertEqual(calls, [('codex','gpt-6.1-sol')])
        self.assertEqual(hosted.model_display_name({'provider':'codex','model':'gpt-6.1-sol'}), 'gpt-6.1-sol')

    async def test_queue_notification_uses_effective_provider_model(self):
        browser = await self.session()
        original = self.app.provider_factory
        def factory(name, key, model, directory):
            provider = original(name, key, model, directory)
            provider.model = 'configured-checkpoint'
            return provider
        self.app.provider_factory = factory
        code, result, _ = await self.call('/api/run', method='POST', payload={
            'provider': 'openai', 'api_key': 'private-key', 'prompt': 'Move block'}, **browser)
        self.assertEqual(code, 200, result)
        self.assertEqual(self.apis[-1].create_requests[0]['model'], 'configured-checkpoint')

    async def test_model_floor_cannot_be_bypassed_by_manually_entered_id(self):
        browser = await self.session()
        for provider, model in [('openai','gpt-6-sol'),('anthropic','claude-opus-5-4'),
                                ('anthropic','claude-sonnet-6')]:
            code, _, _ = await self.call('/api/run', method='POST', payload={
                'provider':provider,'model':model,'api_key':'private-key','prompt':'Move block'}, **browser)
            self.assertEqual(code, 400)
        self.assertFalse(self.providers)

    async def asyncSetUp(self):
        self.apis, self.providers = [], []
        def api_factory():
            api = MockSessionAPI(auto_activate=False)
            self.apis.append(api)
            return api
        def provider_factory(name, key, model, directory):
            provider = HeldProvider(key)
            self.providers.append(provider)
            return provider
        self.app = hosted.HostedRunner(public_origin="https://robot.example", session_api="https://session.example",
                                       camera_origin="https://session.example", api_factory=api_factory,
                                       provider_factory=provider_factory)
        from remote_yam.past_runs import RunNames
        self.app.run_names = RunNames(self.app.root/'names.sqlite3')
        from remote_yam.run_assessments import RunAssessments
        self.app.run_assessments = RunAssessments(self.app.root/'assessments.sqlite3')

    async def test_private_transport_is_attached_before_queue_and_closed_after_stop(self):
        _,visitor=self.app.new_visitor()
        calls=[]
        def transform(provider):
            calls.append(visitor.controller.busy())
            provider.close_transport=lambda:calls.append('closed')
            provider._api_key=''
            return provider
        self.app.launch(visitor,{'provider':'openai','api_key':'placeholder','model':'gpt-6-astra','prompt':'Move'},
                        paid=True,provider_transform=transform)
        self.assertEqual(calls,[False])
        self.assertEqual(visitor.saved_keys,{})
        visitor.controller.stop()
        for _ in range(50):
            if not visitor.controller.busy(): break
            await asyncio.sleep(.02)
        self.assertIn('closed',calls)

    async def test_configured_policy_joins_queue_without_browser_key_and_disables_internal_sharing(self):
        _, visitor = self.app.new_visitor()
        provider = HeldProvider('server-secret')
        provider.share_conversation = False
        self.app.extra_providers['private_test'] = lambda model, directory: provider
        self.app.launch(visitor, dict(provider='private_test', model='right', prompt='Move the duck'))
        self.assertEqual(visitor.controller.status()['status'], 'queued')
        self.assertFalse(visitor.controller._share_conversation)
        self.assertNotIn('private_test', visitor.saved_keys)
        visitor.controller.stop()

    async def test_groot_joins_same_queue_without_visitor_key_and_starts_preparation(self):
        keyfile = self.app.root/'groot-test-key'
        keyfile.write_text('service-secret')
        self.app.groot_key_file = str(keyfile)
        capability, visitor = self.app.new_visitor()
        prepared = []
        from remote_yam.groot_policy import GrootAdapter
        def prepare(provider, cancelled):
            prepared.append((visitor.controller.status()['status'], cancelled))
        with patch.object(GrootAdapter, 'start_preparation', prepare):
            result = self.app.launch(visitor, {'provider':'groot', 'model':'groot-reviewed-step10000',
                'prompt':'Put the orange block in the purple bin', 'runner_name':'Tester', 'run_duration_s':300})
        self.assertTrue(result['ok'])
        self.assertEqual(prepared[0][0], 'queued')
        self.assertNotIn('groot', visitor.saved_keys)
        self.assertNotIn('service-secret', str(visitor.controller.status()))
        self.assertEqual(visitor.controller.status()['provider']['provider'], 'groot')
        visitor.controller.stop()
        self.assertTrue(prepared[0][1]())


    async def test_subscription_effort_reaches_provider_and_invalid_values_are_rejected(self):
        self.app.local_codex = self.app.local_claude = True
        for name in ('codex', 'claude'):
            efforts = ('none', 'minimal', 'low', 'medium', 'high', 'xhigh', 'max', 'ultra') if name == 'codex' else ('low', 'medium', 'high', 'xhigh', 'max')
            for effort in efforts:
                _, visitor = self.app.new_visitor()
                with patch('remote_yam.subscription_setup.verify_subscription',
                           return_value={'ready': True, 'setup_prompt': ''}):
                    self.app.launch(visitor, {'provider': name, 'prompt': 'Move block',
                                             'reasoning_effort': effort})
                self.assertEqual(self.providers[-1].reasoning_effort, effort)
                visitor.controller.stop()
            invalid_efforts = ('unknown', '', None, []) + (('none', 'minimal', 'ultra') if name == 'claude' else ())
            for invalid in invalid_efforts:
                _, visitor = self.app.new_visitor()
                with self.assertRaises(hosted.RequestError) as caught:
                    self.app.launch(visitor, {'provider': name, 'prompt': 'Move block',
                                             'reasoning_effort': invalid})
                self.assertEqual(caught.exception.status, 400)

    async def test_public_robot_selector_catalog(self):
        self.app.robots = [
            {"id": "yam-1", "name": "YAM", "url": "https://robot.example/", "private": "excluded"},
            {"id": "isaac", "name": "Isaac", "url": "https://isaac.example/"}]
        code, data, _ = await self.call('/api/robots')
        self.assertEqual(code, 200)
        self.assertEqual(data['selected'], 'yam-1')
        self.assertEqual(len(data['robots']), 2)
        self.assertNotIn('private', data['robots'][0])
        self.assertEqual(data['robots'][1]['url'], 'https://isaac.example/')

    async def test_contact_save_failure_keeps_accepted_session_queued(self):
        browser = await self.session()
        with patch.object(hosted, 'save_handles', side_effect=OSError('read-only filesystem')):
            code, data, _ = await self.launch(browser)
        self.assertEqual(code, 200)
        visitor = list(self.app.visitors.values())[-1]
        state = visitor.controller.status()
        self.assertEqual(state['status'], 'queued')
        self.assertIsNotNone(state['session_id'])
        self.assertTrue(visitor.controller.busy())

    async def test_past_runs_public_names_and_invalid_page(self):
        from unittest.mock import Mock
        self.app.past_runs.page = Mock(return_value={'runs':[{'episode_id':'ep_known'}], 'next_offset':None})
        self.app.run_names.remember('ep_known', 'Alex')
        code, data, _ = await self.call('/api/past-runs')
        self.assertEqual(code, 200)
        self.assertEqual(data['runs'][0]['runner_name'], 'Alex')

    async def test_name_storage_failure_does_not_block_stop(self):
        from unittest.mock import Mock
        _, visitor = self.app.new_visitor()
        visitor.runner_session_id = 'session-test'
        visitor.controller.status = Mock(return_value={'episode_id':'ep_test', 'session_id':'session-test'})
        self.app.run_names.remember = Mock(side_effect=PermissionError('read only'))
        self.app.remember_runner(visitor)

    async def asyncTearDown(self):
        for visitor in list(self.app.visitors.values()):
            await asyncio.to_thread(visitor.close)
        if self.app.cleanups:
            await asyncio.gather(*self.app.cleanups)
        shutil.rmtree(self.app.root, ignore_errors=True)

    async def call(self, path, *, method="GET", payload=None, cookie="", csrf="", origin="https://robot.example", extra=None, raw=None, query=""):
        headers = {"host": "robot.example", "origin": origin, "content-type": "application/json",
                   "cookie": cookie, "x-yam-runner-token": csrf}
        headers.update(extra or {})
        scope = {"type": "http", "method": method, "path": path, "query_string": query.encode(),
                 "headers": [(k.encode(), v.encode()) for k, v in headers.items()]}
        received = False
        async def receive():
            nonlocal received
            if received:
                return {"type": "http.disconnect"}
            received = True
            return {"type": "http.request", "body": raw if raw is not None else json.dumps(payload or {}).encode()}
        sent = []
        async def send(message):
            sent.append(message)
        await self.app(scope, receive, send)
        status = sent[0]["status"]
        result_headers = dict(sent[0]["headers"])
        body = b"".join(m.get("body", b"") for m in sent[1:])
        result = json.loads(body) if result_headers[b"content-type"] == b"application/json" else body
        return status, result, result_headers

    async def session(self):
        code, config, headers = await self.call("/api/session", method="POST")
        self.assertEqual(code, 200)
        cookie = headers[b"set-cookie"].decode().split(";", 1)[0]
        return {"cookie": cookie, "csrf": config["csrf"]}

    async def launch(self, browser, secret="test-visitor-key"):
        return await self.call("/api/run", method="POST", payload={
            "provider": "openai", "model": "gpt-6.1-sol", "api_key": secret, "prompt": "Private task"}, **browser)

    async def test_claude_api_joins_queue_and_retains_only_its_own_key(self):
        browser = await self.session()
        code, result, _ = await self.call('/api/run', method='POST', payload={
            'provider':'anthropic', 'model':'claude-opus-5-5', 'api_key':'claude-test-key',
            'prompt':'Move block'}, **browser)
        self.assertEqual(code, 200, result)
        visitor = next(iter(self.app.visitors.values()))
        self.assertEqual(visitor.controller.status()['status'], 'queued')
        self.assertEqual(visitor.saved_keys, {'anthropic':'claude-test-key'})
        self.assertFalse(self.app.local_claude)
        other = await self.session()
        code, _, _ = await self.call('/api/run', method='POST', payload={
            'provider':'anthropic', 'model':'claude-opus-5-5', 'prompt':'Move block'}, **other)
        self.assertEqual(code, 400)

    async def test_legacy_controller_without_analytics_keeps_queued_run(self):
        browser = await self.session()
        visitor = next(iter(self.app.visitors.values()))
        controller = visitor.controller

        class LegacyController:
            def __getattr__(self, name):
                if name == '_analytics_run':
                    raise AttributeError(name)
                return getattr(controller, name)

        visitor.controller = LegacyController()
        code, result, _ = await self.launch(browser)
        self.assertEqual(code, 200, result)
        self.assertEqual(controller.status()['status'], 'queued')
        self.assertTrue(visitor.runner_session_id)
        self.assertFalse(any(e['kind'] == 'disconnect' for e in
                             controller._interactions.snapshot()['events']))




    async def test_builtin_cannot_publish_an_unrelated_object_task(self):
        browser = await self.session()
        code, _, _ = await self.call('/api/run', method='POST', payload={
            'provider':'local_raise_lower', 'prompt':'move the apple out of the plate',
            'runner_name':'Fixture'}, **browser)
        self.assertEqual(code, 200)
        visitor = next(v for v in self.app.visitors.values() if v.runner_session_id)
        self.assertEqual(visitor.runner_task, 'Raise and lower both arms for three cycles.')
        self.assertEqual(visitor.controller._prompt, visitor.runner_task)

    async def test_policy_preparation_is_public_before_a_robot_session_exists(self):
        browser=await self.session()
        _,owner=self.app.new_visitor()
        owner.runner_task='Stack two blocks';owner.runner_name='Fixture'
        self.assertIsNone(owner.runner_session_id)
        current=owner.controller.status()
        progress={'task':'Stack two blocks','updates':[{'happened':'Writing code','changed':'New behavior needed','next_action':'Test plan'}]}
        with patch.object(owner.controller,'status',return_value={**current,'status':'preparing',
                'attempt_id':'new-preparation','source_conversation_attempt_id':'new-preparation','provider':{'task_progress':progress}}):
            code,state,_=await self.call('/api/status',**browser)
        self.assertEqual(code,200)
        self.assertEqual(state['public_run']['task_progress'],progress)
        self.assertEqual(state['public_run']['status'],'preparing')
        self.assertEqual(state['public_run']['attempt_id'],'new-preparation')
        self.assertIsNone(state['public_run']['episode_id'])
        self.assertEqual(state['whats_running'][0]['task'],'Stack two blocks')

    async def test_launch_returns_attempt_identity_used_by_own_and_public_status(self):
        browser=await self.session()
        code,accepted,_=await self.launch(browser)
        self.assertEqual(code,200)
        self.assertTrue(accepted['attempt_id'])
        self.assertEqual(accepted['status'],'queued')
        code,state,_=await self.call('/api/status',**browser)
        self.assertEqual(state['attempt_id'],accepted['attempt_id'])
        visitor=next(iter(self.app.visitors.values()))
        visitor.controller._status='preparing'
        code,state,_=await self.call('/api/status',**browser)
        self.assertEqual(state['public_run']['attempt_id'],accepted['attempt_id'])

    async def test_prior_active_shared_snapshot_cannot_replace_new_prequeue_attempt(self):
        browser=await self.session();_,owner=self.app.new_visitor()
        owner.runner_task='Same prompt';owner.launch_requested_at=200
        self.app.queue={'schema_version':1,'type':'queue_snapshot','entries':[],'stations':[],
            'public_run':{'run_id':'prior-episode','status':'running','task':'Same prompt',
                'error':'Prior error','run_started_at':100}}
        current=owner.controller.status()
        with patch.object(owner.controller,'status',return_value={**current,'status':'preparing',
                'attempt_id':'new-attempt','source_conversation_attempt_id':'new-attempt','provider':{'task_progress':{'task':'Same prompt'}}}):
            state=(await self.call('/api/status',**browser))[1]
        self.assertEqual(state['public_run']['attempt_id'],'new-attempt')
        self.assertIsNone(state['public_run']['error'])

    async def test_old_stopped_shared_run_does_not_hide_new_preparation_or_failure(self):
        browser=await self.session()
        _,owner=self.app.new_visitor()
        owner.runner_task='Stack two blocks.'
        owner.runner_name='Fixture'
        owner.launch_requested_at=200
        progress={'task':owner.runner_task,'updates':[{'happened':'Writing code','changed':'New stacking code','next_action':'Test plan'}]}
        self.app.queue={'schema_version':1,'type':'queue_snapshot','entries':[],'stations':[],
            'public_run':{'task':'Old stopped task','status':'stopped','run_started_at':100}}
        owner.controller.update_queue_snapshot(self.app.queue)
        current=owner.controller.status()
        for status in ('preparing','failed'):
            with self.subTest(status=status), patch.object(owner.controller,'status',return_value={
                    **current,'status':status,'provider':{'task_progress':progress}}):
                code,state,_=await self.call('/api/status',**browser)
            self.assertEqual(code,200)
            self.assertEqual(state['public_run']['task'],owner.runner_task)
            self.assertEqual(state['public_run']['status'],status)
            self.assertEqual(state['public_run']['task_progress'],progress)
            self.assertIsNone(state['public_run']['run_started_at'])
        # A genuinely later station run still replaces an old local result.
        self.app.queue['public_run']['run_started_at']=300
        with patch.object(owner.controller,'status',return_value={
                **current,'status':'failed','provider':{'task_progress':progress}}):
            state=(await self.call('/api/status',**browser))[1]
        self.assertEqual(state['public_run']['task'],'Old stopped task')

    async def test_named_run_is_visible_to_other_visitors(self):
        a, b = await self.session(), await self.session()
        payload = dict(provider='openai', model='gpt-6.1-sol', api_key='test-visitor-key',
                       prompt='Place green block', runner_name='Andrew')
        self.assertEqual((await self.call('/api/run', method='POST', payload={**payload, 'runner_name':'x'*33}, **a))[0], 400)
        self.assertEqual((await self.call('/api/run', method='POST', payload=payload, **a))[0], 200)
        owner = next(v for v in self.app.visitors.values() if v.runner_session_id)
        owner.controller._interactions.add('model_response', 'Picking up the block', private_path='/private/test', api_key='never-share')
        current = owner.controller.status()
        timings = [dict(step=1, planning_s=2.0, movement_feedback_s=3.0, total_s=5.0, gap_s=None, outcome='completed')]
        with patch.object(owner.controller, 'status', return_value={**current, 'status':'running', 'step_timings':timings}):
            code, state, _ = await self.call('/api/status', **b)
        self.assertEqual(code, 200)
        self.assertEqual(state['whats_running'], [dict(runner_name='Andrew', task='Place green block', status='running')])
        self.assertEqual(state['public_run']['step_timings'], timings)
        self.assertEqual(state['public_run']['task'], 'Place green block')
        self.assertEqual(state['public_run']['events'][-1]['message'], 'Picking up the block')
        self.assertNotIn('never-share', json.dumps(state))
        self.assertNotIn('/private/test', json.dumps(state))
        self.assertNotIn('test-visitor-key', json.dumps(state))
        self.assertEqual((await self.call('/api/status', **b))[1]['whats_running'], [])

    async def test_conversation_sharing_opt_out_and_local_snapshot_precedence(self):
        browser = await self.session()
        payload = dict(provider='openai', model='gpt-6.1-sol', api_key='test-visitor-key',
                       prompt='Place green block', runner_name='Andrew', share_conversation=False)
        self.assertEqual((await self.call('/api/run', method='POST', payload={**payload, 'share_conversation':'false'}, **browser))[0], 400)
        self.assertEqual((await self.call('/api/run', method='POST', payload=payload, **browser))[0], 200)
        owner = next(v for v in self.app.visitors.values() if v.runner_session_id)
        self.assertFalse(owner.controller._share_conversation)
        owner.controller._interactions.add('model_response', 'Full local answer')
        current = owner.controller.status()
        shared = dict(run_id='episode-one', status='running', events=[], model_name='Cloud copy')
        self.app.queue = {'schema_version':1, 'type':'queue_snapshot', 'entries':[], 'stations':[], 'public_run':shared}
        owner.controller.update_queue_snapshot(self.app.queue)
        with patch.object(owner.controller, 'status', return_value={**owner.controller.status(), 'status':'running', 'episode_id':'episode-one'}):
            state = (await self.call('/api/status', **browser))[1]
        self.assertEqual(state['public_run']['events'], [])
        self.assertIn('Full local answer', json.dumps(state['interactions']['events']))

    async def test_run_error_is_shared_with_all_spectators_and_clears(self):
        owner_browser, b, c = await self.session(), await self.session(), await self.session()
        await self.launch(owner_browser)
        owner = next(v for v in self.app.visitors.values() if v.runner_session_id)
        current = owner.controller.status()
        for phase in ('running', 'stopped'):
            with patch.object(owner.controller, 'status', return_value={
                    **current, 'status':phase, 'error':'RuntimeError: fixture worker exited; api_key=private-key /private/path'}):
                for viewer in (b,c):
                    state = (await self.call('/api/status', **viewer))[1]
                    self.assertEqual(state['public_run']['error'], 'RuntimeError: fixture worker exited; api_key=[redacted] [private path]')
                    self.assertNotIn('private-key', json.dumps(state))
                    self.assertNotIn('/private/path', json.dumps(state))
        with patch.object(owner.controller, 'status', return_value={**current, 'status':'running', 'error':None}):
            self.assertIsNone((await self.call('/api/status', **b))[1]['public_run']['error'])

    async def test_stream_health_endpoint_validates_and_logs_no_private_fields(self):
        browser = await self.session()
        report = {'state':'stalled', 'transport':'webrtc', 'fps':0, 'frame_age_ms':8000, 'delay_ms':None}
        with self.assertLogs('remote_yam.stream_health', level='WARNING') as captured:
            self.assertEqual((await self.call('/api/stream-health', method='POST', payload=report, **browser))[0], 200)
        self.assertIn('state=stalled', captured.output[0])
        self.assertEqual((await self.call('/api/stream-health', method='POST', payload={**report,'private':'secret'}, **browser))[0],400)
        self.assertEqual((await self.call('/api/stream-health', method='POST', payload={**report,'state':{}}, **browser))[0],400)
        self.assertEqual((await self.call('/api/stream-health', method='POST', payload=report, cookie=browser['cookie'],csrf='wrong'))[0],403)
        self.assertEqual((await self.call('/static/stream-health.js'))[0],200)

    async def test_social_handles_are_private_and_retained_after_session_cleanup(self):
        import sqlite3
        self.app.social_database = self.app.root / 'socials.sqlite3'
        a, b = await self.session(), await self.session()
        payload = dict(provider='local_raise_lower', prompt='Raise arms', runner_name='Runner',
                       x_handle=' @runner_x ', instagram_handle='@runner.insta', email='runner@example.com')
        for invalid in ('https://example.com', '<script>', ['name']):
            self.assertEqual((await self.call('/api/run', method='POST', payload={**payload, 'x_handle':invalid}, **a))[0], 400)
        self.assertEqual((await self.call('/api/run', method='POST', payload=payload, **a))[0], 200)
        owner = next(v for v in self.app.visitors.values() if v.runner_session_id)
        session_id = owner.runner_session_id
        public = json.dumps((await self.call('/api/status', **b))[1])
        self.assertNotIn('runner_x', public)
        self.assertNotIn('runner.insta', public)
        self.assertNotIn('runner@example.com', public)
        submitted = owner.controller._session_api.api.create_requests[-1]
        self.assertEqual(submitted['runner_name'], 'Runner')
        self.assertEqual(submitted['email'], 'runner@example.com')
        await asyncio.to_thread(owner.close)
        with sqlite3.connect(self.app.social_database) as db:
            self.assertEqual(db.execute('SELECT session_id, runner_name, x_handle, instagram_handle FROM run_socials').fetchone(),
                             (session_id, 'Runner', 'runner_x', 'runner.insta'))

    async def test_shared_chat_is_bounded_and_session_protected(self):
        a, b = await self.session(), await self.session()
        payload = {"name": "Andrew", "text": "Hello <script>world</script>"}
        self.assertEqual((await self.call('/api/chat', method='POST', payload=payload))[0], 401)
        self.assertEqual((await self.call('/api/chat', method='POST', payload=payload, cookie=a['cookie']))[0], 403)
        self.assertEqual((await self.call('/api/chat', method='POST', payload=payload, **a))[0], 200)
        data = (await self.call('/api/chat', **b))[1]
        self.assertEqual(data['messages'][0]['text'], payload['text'])
        self.assertNotEqual(data['messages'][0]['visitor'], data['visitor'])
        self.assertNotIn(a['csrf'], json.dumps(data))
        self.assertEqual((await self.call('/api/chat', method='POST', payload=payload, **a))[0], 429)
        self.assertEqual((await self.call('/api/chat', method='POST', payload={'name':'x','text':'x'*1001}, **b))[0], 400)
        visitor = self.app.visitors[a['cookie'].split('=',1)[1]]
        for _ in range(101):
            visitor.last_chat = -float('inf')
            self.assertEqual((await self.call('/api/chat', method='POST', payload=payload, **a))[0], 200)
        self.assertEqual(len((await self.call('/api/chat', **b))[1]['messages']), 100)

    async def test_reactions_reach_two_visitors_without_entering_chat_history(self):
        a, b = await self.session(), await self.session()
        code, sent, _ = await self.call('/api/reactions', method='POST', payload={'emoji':'😂'}, **a)
        self.assertEqual(code, 200)
        for browser in (a, b):
            data = (await self.call('/api/chat', **browser))[1]
            self.assertEqual(data['messages'], [])
            self.assertEqual(data['reactions'][0]['id'], sent['reaction']['id'])
            self.assertEqual(data['reactions'][0]['emoji'], '😂')
            self.assertNotIn(a['csrf'], json.dumps(data))
        # New pages baseline their cursor so recently sent reactions do not replay.
        config = (await self.call('/api/session', method='POST'))[1]
        self.assertEqual(config['reaction_cursor'], sent['reaction']['id'])
        self.app.reactions.clock = lambda: time.monotonic() + 6
        self.assertEqual((await self.call('/api/chat', **b))[1]['reactions'], [])
        self.assertEqual(self.app.chat_history.messages(), [])

    async def test_reactions_require_session_csrf_origin_and_allowlisted_emoji(self):
        a = await self.session()
        payload = {'emoji':'🙂'}
        for kwargs, status in (({}, 401), ({'cookie':a['cookie']}, 403),
                               ({**a, 'origin':'https://other.example'}, 403),
                               ({**a, 'extra':{'content-type':'text/plain'}}, 415)):
            self.assertEqual((await self.call('/api/reactions', method='POST', payload=payload, **kwargs))[0], status)
        for emoji in ('<script>', '👍', '', None, [], {}):
            self.assertEqual((await self.call('/api/reactions', method='POST', payload={'emoji':emoji}, **a))[0], 400)
        self.assertEqual(self.app.reactions.snapshot(), [])
        self.assertEqual((await self.call('/api/reactions', method='POST', payload=payload, **a))[0], 200)
        self.assertEqual((await self.call('/api/reactions', method='POST', payload=payload, **a))[0], 429)
        # Reaction throttling does not prevent ordinary chat messages or other visitors.
        self.assertEqual((await self.call('/api/chat', method='POST', payload={'name':'A','text':'Hello'}, **a))[0], 200)
        b = await self.session()
        self.assertEqual((await self.call('/api/reactions', method='POST', payload={'emoji':'😢'}, **b))[0], 200)

    async def test_sessions_and_keys_never_cross_visitors(self):
        a, b = await self.session(), await self.session()
        secret = "test-secret-not-in-browser-responses"
        self.assertEqual((await self.launch(a, secret))[0], 200)
        code, state, _ = await self.call("/api/status", **a)
        self.assertEqual(state["status"], "queued")
        self.assertTrue(state["key_configured"])
        self.assertNotIn(secret, json.dumps(state))
        self.assertEqual((await self.call("/api/status", **b))[1]["status"], "idle")
        self.assertEqual((await self.call("/api/recordings", **b))[1]["runs"], [])
        self.assertEqual((await self.call("/api/stop", method="POST", **b))[0], 200)
        self.assertEqual(self.providers[0]._api_key, secret)
        self.assertEqual((await self.call("/api/stop", method="POST", cookie=b["cookie"], csrf=a["csrf"]))[0], 403)
        records = (await self.call("/api/recordings", **a))[1]["runs"]
        self.assertTrue(records)
        other_run = records[0]["run_id"]
        self.assertEqual((await self.call(f"/api/recordings/{other_run}/interactions", **b))[0], 404)
        self.assertEqual((await self.call(f"/api/recordings/{other_run}/log.zip", **b))[0], 404)
        for path in self.app.root.rglob("*.jsonl"):
            self.assertNotIn(secret, path.read_text())
        self.assertNotIn(secret, json.dumps(self.apis[1].create_requests))

    async def test_key_reused_after_stop_refresh_and_replaced(self):
        browser = await self.session()
        other = await self.session()
        visitor = self.app.visitors[browser['cookie'].split('=', 1)[1]]
        for key, expected in [('first-test-key', 'first-test-key'), ('', 'first-test-key'), ('replacement-test-key', 'replacement-test-key')]:
            visitor.last_launch = -float('inf')
            code, data, _ = await self.launch(browser, key)
            self.assertEqual(code, 200, data)
            self.assertEqual(self.providers[-1]._api_key, expected)
            await self.call('/api/stop', method='POST', **browser)
            for _ in range(100):
                if not visitor.controller.busy(): break
                await asyncio.sleep(.01)
            state = (await self.call('/api/status', **browser))[1]
            self.assertEqual(state['saved_key_providers'], ['openai'])
            self.assertNotIn(expected, json.dumps(state))
        self.assertEqual((await self.launch(other, ''))[0], 400)
        await self.call('/api/credentials/clear', method='POST', **browser)
        visitor.last_launch = -float('inf')
        self.assertEqual((await self.launch(browser, ''))[0], 400)
        self.assertEqual(visitor.saved_keys, {})


    async def test_normal_stop_is_distinct_from_forgetting_credentials(self):
        for path, reason in [("/api/stop", "user_requested"),
                             ("/api/credentials/clear", "browser_stop_or_forget")]:
            with self.subTest(path=path):
                browser = await self.session()
                await self.launch(browser)
                visitor = self.app.visitors[browser['cookie'].split('=', 1)[1]]
                api = visitor.controller._session_api.api
                with patch.object(api, 'stop_session', wraps=api.stop_session) as stop:
                    self.assertEqual((await self.call(path, method='POST', **browser))[0], 200)
                self.assertEqual(stop.call_args.kwargs['reason'], reason)

    async def test_forget_stops_run_and_clears_retained_key(self):
        browser = await self.session()
        await self.launch(browser)
        self.assertEqual((await self.call("/api/credentials/clear", method="POST", **browser))[0], 200)
        self.assertEqual(self.providers[0]._api_key, "")
        state = (await self.call("/api/status", **browser))[1]
        self.assertFalse(state["key_configured"])
        self.assertNotIn(state["status"], hosted.ACTIVE)

    async def test_leave_queue_cancels_only_own_waiting_run(self):
        first, second = await self.session(), await self.session()
        await self.launch(first)
        await self.launch(second)
        self.assertEqual((await self.call('/api/stop', method='POST', **first))[0], 200)
        a = (await self.call('/api/status', **first))[1]
        b = (await self.call('/api/status', **second))[1]
        self.assertNotIn(a['status'], hosted.ACTIVE)
        self.assertEqual(b['status'], 'queued')
        self.assertTrue(a['key_configured'])
        self.assertEqual(list(self.app.visitors.values())[0].controller._session_api.get_queue_snapshot()['entries'], [])

    async def test_startup_fault_reaches_waiting_visitor_and_clears(self):
        browser = await self.session()
        # Public Session API fixture; controller-side formatting is tested in blupe-evals.
        reason = ('Right gripper feedback 1.020001 is outside the accepted range '
                  '[-0.02, 1.02]. Robot unavailable; operator attention needed.')
        observation = self.app.monitor_api.get_robot_observation('yam-1')
        payload = observation.get('observation') or observation.get('payload') or observation
        payload.update(mode='FAULT', safety={'ok':False, 'estop_engaged':False,
                                             'reason':reason})
        self.app.observation = observation
        state = (await self.call('/api/status', **browser))[1]
        self.assertIn('Right gripper feedback 1.020001', state['robot_fault'])
        payload['safety']['reason'] = 'private traceback /home/secret'
        self.assertIsNone((await self.call('/api/status', **browser))[1]['robot_fault'])
        payload['mode'] = 'DISABLED'
        self.assertIsNone((await self.call('/api/status', **browser))[1]['robot_fault'])

    async def test_worker_completion_and_exception_release_key(self):
        for fail in (False, True):
            browser = await self.session()
            controller = list(self.app.visitors.values())[-1].controller
            controller._session_api._auto_activate = True
            outcome = RuntimeError("simulated provider failure") if fail else PolicyComplete("done")
            with patch.object(HeldProvider, "infer", side_effect=outcome):
                self.assertEqual((await self.launch(browser))[0], 200)
                deadline = time.monotonic() + 2
                while controller.busy() and time.monotonic() < deadline:
                    await asyncio.sleep(.01)
                self.assertFalse(controller.busy())
            self.assertEqual(controller._provider._api_key, "")
            self.assertEqual(controller.status()["status"], "stopped")
            self.assertEqual(controller._session_api.action_log, [])

    async def test_reload_preserves_session_but_expiry_cancels_and_releases(self):
        browser = await self.session()
        await self.launch(browser)
        config = (await self.call("/api/session", method="POST", **browser))[1]
        self.assertEqual(config["csrf"], browser["csrf"])
        self.assertEqual(len(self.app.visitors), 1)
        visitor = next(iter(self.app.visitors.values()))
        visitor.born -= self.app.lifetime_seconds + 1
        self.assertEqual((await self.call("/api/status", **browser))[0], 401)
        self.assertEqual(self.providers[0]._api_key, "")
        await asyncio.gather(*self.app.cleanups)
        self.assertFalse(visitor.directory.exists())

    async def test_launch_failure_releases_key_without_echoing_upstream_error(self):
        browser = await self.session()
        visitor = next(iter(self.app.visitors.values()))
        with patch.object(visitor.controller, "join_and_run", side_effect=RuntimeError("secret-upstream-token")):
            status, result, _ = await self.launch(browser)
        self.assertEqual(status, 503)
        self.assertNotIn("secret-upstream-token", json.dumps(result))
        self.assertEqual(self.providers[0]._api_key, "")

    async def test_duplicate_launch_keeps_original_key_and_one_queue_entry(self):
        browser = await self.session()
        await self.launch(browser, "first-visitor-key")
        self.assertEqual((await self.launch(browser, "second-visitor-key"))[0], 409)
        self.assertEqual(len(self.providers), 1)
        self.assertEqual(len(self.apis[1].create_requests), 1)
        self.assertEqual(self.providers[0]._api_key, "first-visitor-key")

    async def test_auth_origin_host_body_limits_and_endpoint_restrictions(self):
        browser = await self.session()
        self.assertEqual((await self.call("/api/status"))[0], 401)
        self.assertEqual((await self.call("/api/session", method="POST", origin="https://evil.example"))[0], 403)
        self.assertEqual((await self.call("/", extra={"host": "evil.example"}))[0], 421)
        self.assertEqual((await self.call("/", extra={"sec-fetch-site": "cross-site"}))[0], 200)
        self.assertEqual((await self.call("/api/run", method="POST", raw=b"x"*24001, **browser))[0], 413)
        self.assertEqual((await self.call("/api/run", method="POST", raw=b"[]", **browser))[0], 400)
        self.assertEqual((await self.call("/api/run", method="POST", payload={"provider":"openai", "api_key":"key-value", "model":"test", "prompt":"task", "endpoint":"http://169.254.169.254"}, **browser))[0], 400)
        self.assertEqual((await self.call("/api/run", method="POST", payload={"provider":"openai", "api_key":"key\r\nvalue", "prompt":"task"}, **browser))[0], 400)
        self.assertEqual(self.providers, [])

    async def test_cookie_and_cache_security_and_session_cap(self):
        status, data, headers = await self.call("/api/session", method="POST")
        cookie = headers[b"set-cookie"].decode()
        for value in ("__Host-", "HttpOnly", "Secure", "SameSite=Strict", "Path=/"):
            self.assertIn(value, cookie)
        self.assertEqual(headers[b"cache-control"], b"no-store")
        self.app.max_sessions = 1
        self.assertEqual((await self.call("/api/session", method="POST"))[0], 503)

    async def test_reset_runs_recovers_cap_without_replacing_session_or_history(self):
        browser = await self.session()
        visitor = next(iter(self.app.visitors.values()))
        visitor.launches = 19
        self.assertEqual((await self.launch(browser))[0], 200)
        self.assertEqual(visitor.launches, 20)
        visitor.controller.stop()
        await asyncio.to_thread(visitor.controller._worker.join, 2)
        self.assertFalse(visitor.controller.busy())
        visitor.last_launch = -float('inf')
        before_status = visitor.controller.status()
        before_runs = (await self.call('/api/recordings', **browser))[1]
        self.assertTrue(before_runs['runs'])
        before_files = {p.relative_to(visitor.directory): p.read_bytes()
                        for p in visitor.directory.rglob('*') if p.is_file()}
        settings = (visitor.saved_keys.copy(), visitor.runner_name, visitor.runner_task,
                    visitor.runner_session_id, visitor.born, visitor.last_launch)
        _, rejoined, _ = await self.call('/api/session', method='POST', cookie=browser['cookie'])
        self.assertEqual(rejoined['csrf'], browser['csrf'])
        code, blocked, _ = await self.launch(browser)
        self.assertEqual(code, 429)
        self.assertIn('Reset runs', blocked['error'])
        providers_before = len(self.providers)
        with patch.object(visitor.controller, 'forget_key') as forget, \
                patch.object(visitor.controller, 'disconnect') as disconnect:
            code, result, headers = await self.call('/api/runs/reset', method='POST', **browser)
        self.assertEqual((code, result), (200, {'ok': True}))
        forget.assert_not_called(); disconnect.assert_not_called()
        self.assertNotIn(b'set-cookie', headers)
        self.assertEqual(visitor.launches, 0)
        self.assertFalse(visitor.retired)
        self.assertEqual(len(self.app.visitors), 1)
        self.assertEqual(len(self.providers), providers_before)
        self.assertEqual(visitor.controller.status(), before_status)
        self.assertEqual((visitor.saved_keys, visitor.runner_name, visitor.runner_task,
                          visitor.runner_session_id, visitor.born, visitor.last_launch), settings)
        self.assertEqual((await self.call('/api/recordings', **browser))[1], before_runs)
        self.assertEqual({p.relative_to(visitor.directory): p.read_bytes()
                          for p in visitor.directory.rglob('*') if p.is_file()}, before_files)
        self.assertEqual((await self.launch(browser))[0], 200)
        self.assertEqual(visitor.launches, 1)

    async def test_reset_runs_is_authenticated_and_scoped_to_cookie_visitor(self):
        path = '/api/runs/reset'
        self.assertEqual((await self.call(path, method='POST'))[0], 401)
        browser = await self.session()
        visitor = next(iter(self.app.visitors.values()))
        other_cookie, other = self.app.new_visitor()
        visitor.launches = other.launches = 20
        for overrides, expected in [({'csrf':'wrong'}, 403),
                ({'origin':'https://evil.example'}, 403),
                ({'extra':{'host':'evil.example'}}, 421),
                ({'extra':{'sec-fetch-site':'cross-site'}}, 403)]:
            self.assertEqual((await self.call(path, method='POST', **{**browser, **overrides}))[0], expected)
            self.assertEqual(visitor.launches, 20)
        self.assertEqual((await self.call(path, **browser))[0], 404)
        # A body-selected target must not override cookie authority.
        self.assertEqual((await self.call(path, method='POST',
            payload={'visitor':other_cookie}, **browser))[0], 200)
        self.assertEqual(visitor.launches, 0)
        self.assertEqual(other.launches, 20)
        visitor.retired = True
        self.assertEqual((await self.call(path, method='POST', **browser))[0], 401)

    async def test_reset_runs_rejects_active_or_still_exiting_workers_and_keeps_cooldown(self):
        browser = await self.session()
        visitor = next(iter(self.app.visitors.values()))
        visitor.launches = 20
        for status, busy in [('queued', False), ('preparing', False), ('running', False), ('stopped', True)]:
            with patch.object(visitor.controller, 'busy', return_value=busy), \
                    patch.object(visitor.controller, 'status', return_value={'status':status}):
                code, result, _ = await self.call('/api/runs/reset', method='POST', **browser)
            self.assertEqual(code, 409)
            self.assertIn('Stop', result['error'])
            self.assertEqual(visitor.launches, 20)
        visitor.last_launch = time.monotonic()
        self.assertEqual((await self.call('/api/runs/reset', method='POST', **browser))[0], 200)
        self.assertEqual((await self.launch(browser))[0], 429)

    async def test_camera_uses_trusted_named_route_and_shared_cache(self):
        browser = await self.session()
        self.app.observation = {"images": {"left": {"url": "https://session.example/left.jpg"}}}
        frame = CameraFrame("left", b"\xff\xd8test\xff\xd9", time.time())
        with patch.object(self.app.camera_source, "fetch", return_value=frame) as fetch:
            for _ in range(2):
                status, body, _ = await self.call("/api/monitor/cameras/left", **browser)
                self.assertEqual(status, 200)
                self.assertEqual(body, frame.jpeg)
            self.assertEqual(fetch.call_count, 1)
        with self.assertRaises(ValueError):
            self.app.camera_source.fetch("left", "http://169.254.169.254/latest/meta-data")

    async def test_no_key_is_loaded_from_host_environment(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY":"host-secret", "ASTRA_API_KEY":"host-secret"}):
            browser = await self.session()
            result = await self.call("/api/run", method="POST", payload={"provider":"openai", "prompt":"task"}, **browser)
            self.assertEqual(result[0], 400)
            self.assertEqual(self.providers, [])

    def test_inflight_error_redacts_request_key_after_revocation(self):
        provider = OpenAIAdapter("old-request-key", "test-model")
        req = request.Request("https://api.openai.com/v1/responses", headers={"Authorization":"Bearer old-request-key"})
        provider._api_key = ""
        response = error.HTTPError(req.full_url, 401, "Unauthorized", {}, io.BytesIO(b'{"error":{"message":"Invalid old-request-key"}}'))
        with patch("remote_yam.providers.request.urlopen", side_effect=response):
            with self.assertRaises(RuntimeError) as caught:
                provider._send_json(req)
        self.assertNotIn("old-request-key", str(caught.exception))

    def test_failed_event_connection_cancels_known_queue_entry(self):
        api = hosted.HostedSessionAPI("https://session.example")
        with patch.object(hosted.HttpSessionAPI, "open_events", side_effect=ConnectionError()), patch.object(api, "stop_session") as stop:
            with self.assertRaises(ConnectionError):
                api.open_events("sess_known")
            stop.assert_called_once_with("sess_known")


if __name__ == "__main__":
    unittest.main()
