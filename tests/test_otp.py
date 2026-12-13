"""Registered OTP through stock capture, approval, DM delivery and real HTTP/Chrome."""
import importlib.util
import json
import re
import sys
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from native_transport import synthetic_bot_network, synthetic_gateway_run


class OtpTests(unittest.TestCase):
    code = '047281'

    def setUp(self):
        from gateway.config import GatewayConfig, PlatformConfig
        from gateway.outbound import send as sender
        from gateway.platforms.base import BasePlatformAdapter
        from gateway.session_context import clear_session_vars, set_session_vars
        from hermes_cli.plugins import PluginContext, PluginManifest, get_plugin_manager
        from hermes_constants import get_hermes_home, profile_name_for_home
        from test_payment_browser import PaymentBrowserTests
        from tools import approval
        from tools.registry import registry

        self.fixture = PaymentBrowserTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.page = self.fixture.page
        self.messages, self.prompts = [], []
        self.choice, self.action = 'once', 'submit'
        self.before_answer = self.after_delivery = lambda: None
        self.chat = '2468101214'
        tokens = set_session_vars(platform='discord', chat_type='dm', chat_id=self.chat,
            user_id='synthetic-owner', session_key='synthetic-otp-key', session_id='synthetic-otp-session',
            profile=profile_name_for_home(get_hermes_home()) or '', cron_session='')
        self.addCleanup(clear_session_vars, tokens)

        root = Path(__file__).resolve().parents[1]
        name = '_secure_entry_otp_test'
        spec = importlib.util.spec_from_file_location(name, root / '__init__.py', submodule_search_locations=[str(root)])
        plugin = importlib.util.module_from_spec(spec)
        sys.modules[name] = plugin
        self.addCleanup(lambda: [sys.modules.pop(k) for k in list(sys.modules) if k == name or k.startswith(name + '.')])
        spec.loader.exec_module(plugin)
        ctx = PluginContext(PluginManifest(name='synthetic-otp'), get_plugin_manager())
        # Keep native registry/dispatch, but dispose all records from this test.
        register = ctx.register_tool
        def track(**kw):
            registration = register(**kw)
            self.addCleanup(registration.dispose)
            if kw['name'] == 'secure_entry_otp_fill':
                self.service = kw['handler'].__self__
        self.enterContext(patch.object(ctx, 'register_tool', side_effect=track))
        self.enterContext(patch.object(ctx, 'register_hook'))
        middleware = ctx.register_middleware
        def track_middleware(*args, **kwargs):
            registration = middleware(*args, **kwargs)
            self.addCleanup(registration.dispose)
            return registration
        self.enterContext(patch.object(ctx, 'register_middleware', side_effect=track_middleware))
        self.enterContext(patch.object(ctx, 'on_unload', side_effect=self.addCleanup))
        self.enterContext(patch.object(ctx, 'get_config', side_effect=lambda key, default=None: 0 if key == 'port' else default))
        plugin.register(ctx)
        self.ctx = ctx
        self.assertIsNotNone(registry.get_entry('secure_entry_otp_fill'), 'plugin did not register manual OTP')

        def notify(data):
            self.prompts.append(data)
            self.before_answer()
            approval.resolve_gateway_approval('synthetic-otp-key', self.choice, request_id=data['request_id'])
        approval.register_gateway_notify('synthetic-otp-key', notify)
        self.addCleanup(approval.unregister_gateway_notify, 'synthetic-otp-key')

        platform = sender._platform_enum('discord')[0]
        class Adapter(BasePlatformAdapter):
            async def connect(self, **kw): return True
            async def disconnect(self): pass
            async def send(self, **kw): raise AssertionError('expected standalone sender')
            async def get_chat_info(self, chat_id): return {'id': chat_id, 'type': 'dm'}
        cfg = PlatformConfig(enabled=True, token='SYNTHETIC-ONLY')
        adapter = Adapter(cfg, platform)
        gateway = ModuleType('gateway.run')
        gateway._gateway_runner_ref = lambda: SimpleNamespace(adapters={platform: adapter})
        self.enterContext(synthetic_gateway_run(gateway))
        self.enterContext(synthetic_bot_network('discord', self.deliver))
        self.enterContext(patch('gateway.config.load_gateway_config', return_value=GatewayConfig(platforms={platform: cfg})))
        self.enterContext(patch.object(sender, '_mirror_sent_message', return_value=False))

    async def deliver(self, chat_id, content):
        self.messages.append((chat_id, content))
        self.assertEqual(chat_id, self.chat)
        link = re.search(r'https://[^\s]+/r/[\w-]+', content).group()
        url = f'http://127.0.0.1:{self.service.server.httpd.server_port}' + urlsplit(link).path
        with urlopen(url, timeout=5) as page:
            csrf = re.search(r'name="csrf" value="([^"]+)"', page.read().decode()).group(1)
        with urlopen(Request(url, data=urlencode({'action': self.action, 'csrf': csrf, 'code': self.code}).encode()), timeout=5) as reply:
            self.assertNotIn(self.code, reply.read().decode())
        self.after_delivery()

    def install(self, markup):
        self.page.evaluate('html=>document.body.innerHTML=html', markup)
        self.page.evaluate("""()=>{window.submits=0;window.writes=0;
            document.body.addEventListener('submit',e=>{e.preventDefault();window.submits++});
            document.body.oninput=()=>window.writes++;}""")
        session = self.fixture.context.new_cdp_session(self.page)
        try:
            root = session.send('DOM.getDocument')['root']['nodeId']
            ids = session.send('DOM.querySelectorAll', {'nodeId': root, 'selector': '[data-otp]'})['nodeIds']
            nodes = [session.send('DOM.describeNode', {'nodeId': node})['node']['backendNodeId'] for node in ids]
            frame = session.send('Page.getFrameTree')['frameTree']['frame']['id']
        finally:
            session.detach()
        return dict(parent=self.fixture.parent, frame=frame, origin='https://merchant.test',
                    frame_origin='https://merchant.test', otp_nodes=nodes)

    def tool(self, name, args, turn):
        from model_tools import handle_function_call
        return json.loads(handle_function_call(name, args, task_id='synthetic-payment',
            session_id='synthetic-otp-session', turn_id=turn))

    def fill(self, args, *, turn=None):
        from uuid import uuid4
        result = self.tool('secure_entry_otp_fill', args, turn or uuid4().hex)
        self.assertNotIn(self.code, json.dumps(result) + str(self.messages) + str(self.prompts))
        return result

    def assert_fields(self, expected):
        self.assertTrue(self.page.evaluate("""expected=>{
            const fields=[...document.querySelectorAll('[data-otp]')];
            return fields.length===expected.length && fields.every((e,i)=>e.value===expected[i]) && window.submits===0 &&
                [...document.querySelectorAll('input:not([data-otp])')].every(e=>e.value==='leave');
        }""", expected))

    def test_registered_single_otp(self):
        args = self.install('<form><input data-otp autocomplete="one-time-code"><input name="promo" value="leave"></form>')
        result = self.fill(args)
        self.assertEqual(result.get('status'), 'filled', result)
        self.assertEqual(result.get('filled_fields'), 1)
        self.assertIs(result.get('submitted'), False)
        self.assert_fields([self.code])
        self.assertEqual((len(self.prompts), len(self.messages)), (1, 1))
        self.assertEqual(self.page.evaluate('window.writes'), 1)
        self.assertEqual(next(iter(self.service.broker.requests.values())).status, 'filled')

    def test_closed_default_tab_reports_session_failure_before_consent(self):
        capture = self.fixture.capture
        default = capture.call('Target.getTargetInfo', {}, session_id=capture.page_session_id)['result']['targetInfo']
        selected = self.fixture.context.new_page()
        selected.goto('https://merchant.test/otp')
        self.page = selected
        session = self.fixture.context.new_cdp_session(selected)
        try:
            selected_id = session.send('Target.getTargetInfo')['targetInfo']['targetId']
        finally:
            session.detach()
        self.assertNotEqual(selected_id, default['targetId'])
        args = dict(self.install('<input data-otp type="number" aria-label="Verification Code">'),
                    parent=selected_id)
        capture.call('Target.closeTarget', {'targetId': default['targetId']})
        self.assertTrue(capture.is_valid())
        with self.assertRaises(RuntimeError):
            capture.call('Target.getTargetInfo', {}, session_id=capture.page_session_id)
        self.assertEqual(self.fill(args), {'success': False, 'status': 'refused',
                                           'stage': 'target_binding', 'error_type': 'default_page_session'})
        self.assertEqual((self.prompts, self.messages), ([], []))
        self.assert_fields([''])

    def test_binding_diagnostic_distinguishes_node_resolution_and_origin(self):
        args = self.install('<input data-otp type="number">')
        for overrides, expected in (
            ({'otp_nodes': [2147483647]}, 'node_resolution'),
            ({'frame_origin': 'https://elsewhere.test'}, 'document_origin'),
            ({'parent': '0' * 32}, 'selected_page'),
            ({'frame': '0' * 32}, 'frame_lineage'),
        ):
            with self.subTest(expected=expected):
                result = self.fill({**args, **overrides})
                self.assertEqual(result, {'success': False, 'status': 'refused',
                                          'stage': 'target_binding', 'error_type': expected})
        self.assertEqual((self.prompts, self.messages), ([], []))
        self.assert_fields([''])

    def test_preconsent_diagnostic_distinguishes_capture_transport_and_session_loss(self):
        from tools.browser_supervisor import SUPERVISOR_REGISTRY

        args = self.install('<input data-otp type="number">')
        cls = type(self.fixture.capture)
        native_call = cls.call

        for error, expected in ((TimeoutError, 'cdp_timeout'), (ConnectionError, 'cdp_connection_lost')):
            with self.subTest(expected=expected):
                def transport_failure(capture, method, *args, **kwargs):
                    if method == 'Target.getTargetInfo':
                        raise error('SYNTHETIC_PRIVATE_TRANSPORT_MESSAGE')
                    return native_call(capture, method, *args, **kwargs)

                with patch.object(cls, 'call', transport_failure):
                    self.assertEqual(self.fill(args), {'success': False, 'status': 'refused',
                                                       'stage': 'target_binding', 'error_type': expected})

        def lose_capture(capture, method, *args, **kwargs):
            if method == 'Target.getTargetInfo':
                SUPERVISOR_REGISTRY.stop('synthetic-payment')
            return native_call(capture, method, *args, **kwargs)

        with patch.object(cls, 'call', lose_capture):
            self.assertEqual(self.fill(args), {'success': False, 'status': 'refused',
                                               'stage': 'target_binding', 'error_type': 'capture_invalidated'})
        self.assertEqual(self.fill(args), {'success': False, 'status': 'refused',
                                           'stage': 'browser_capture', 'error_type': 'capture_unavailable'})
        self.assertEqual((self.prompts, self.messages), ([], []))
        self.assert_fields([''])

    def test_unwritable_exact_input_reports_field_binding_without_consent(self):
        args = self.install('<input data-otp type="number" readonly>')
        self.assertEqual(self.fill(args), {'success': False, 'status': 'refused',
                                           'stage': 'target_binding', 'error_type': 'field_binding'})
        self.assertEqual((self.prompts, self.messages), ([], []))
        self.assert_fields([''])

    @staticmethod
    def numbered(positions=range(1, 7)):
        return ''.join(f'<input data-otp aria-label="Enter code Enter digit {i} of 6">' for i in positions)

    def test_explicit_digit_count_and_complete_splits(self):
        for markup, expected in (
            ('<label for="challenge">Enter the 6-digit code</label><input data-otp id="challenge">', [self.code]),
            ('<section>' + self.numbered() + '</section>', list(self.code)),
            ('<form>' + '<input data-otp name="otp" maxlength="1">'*6 + '</form>', list(self.code)),
            ('<div><input data-otp autocomplete="one-time-code" maxlength="1">'
             + '<input data-otp inputmode="numeric" maxlength="1">'*5 + '</div>', list(self.code)),
        ):
            with self.subTest(markup=markup):
                self.prompts.clear()
                self.messages.clear()
                args = self.install(markup + '<input name="postal-code" value="leave">')
                result = self.fill(args)
                self.assertEqual(result['status'], 'filled', result)
                self.assert_fields(expected)
                self.assertEqual((len(self.prompts), len(self.messages)), (1, 1))

    def test_incomplete_duplicate_reordered_and_mixed_targets_refuse_before_consent(self):
        fields = '<input data-otp>' * 6
        cases = (
            ('<section>' + fields + '</section>', lambda a: a[1:]),
            ('<section>' + fields + '</section>', lambda a: a[:-1]),
            ('<section>' + fields + '</section>', lambda a: a[:2] + a[3:]),
            ('<section>' + fields + '</section>', lambda a: [a[0]] + a),
            ('<section>' + fields + '</section>', lambda a: a[::-1]),
            ('<section><form>' + fields + '</form><form><input data-otp></form></section>', list),
            ('<section><input data-otp readonly><input data-otp></section>', list),
            ('<section><input data-otp disabled><input data-otp></section>', list),
        )
        for markup, select in cases:
            with self.subTest(markup=markup, select=select):
                args = self.install(markup)
                initial_count = len(args['otp_nodes'])
                args['otp_nodes'] = select(args['otp_nodes'])
                self.assertEqual(self.fill(args)['status'], 'refused')
                self.assert_fields([''] * initial_count)
        self.assertEqual((len(self.prompts), len(self.messages)), (0, 0))

    def test_new_member_invalidates_retained_group_before_private_entry(self):
        args = self.install('<section>' + '<input data-otp>'*6 + '</section>')
        capture = self.fixture.capture
        self.before_answer = lambda: capture.call('Runtime.evaluate', {
            'expression': "document.querySelector('section').append(document.createElement('input')); true",
        }, session_id=capture.page_session_id)
        result = self.fill(args)
        self.assertEqual((result['status'], result['stage']), ('refused', 'postconsent_target'))
        self.assertEqual((len(self.prompts), len(self.messages)), (1, 0))
        self.assertEqual(self.page.evaluate('window.writes'), 0)

    def test_single_field_passes_code_unchanged_for_site_validation(self):
        self.code = 'Ab-72!'
        args = self.install('<input data-otp aria-label="Enter the 6-digit code" pattern="[0-9]{6}">')
        self.assertEqual(self.fill(args)['status'], 'filled')
        self.assert_fields([self.code])

    def test_single_number_preserves_exact_digits_with_controlled_input(self):
        args = self.install('<label for="verification">Verification Code</label>'
                            '<input data-otp type="number" id="verification">')
        self.page.evaluate("""()=>{
            const field = document.querySelector('[data-otp]');
            const native = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value');
            let state = field.value;
            Object.defineProperty(field, 'value', {
                get() { return native.get.call(this); },
                set(v) { state = v; native.set.call(this, v); }
            });
            field.addEventListener('input', () => { state = field.value; });
            field.addEventListener('change', () => { field.value = state; });
        }""")
        self.assertEqual(self.fill(args)['status'], 'filled')
        self.assert_fields([self.code])  # A leading zero must survive exactly.
        self.assertEqual(self.page.evaluate('window.writes'), 1)

    def test_single_number_write_diagnostics_distinguish_setter_and_event_resets(self):
        for code, event, diagnostic in (
            ('047-281', None, 'setter_value_mismatch'),
            (self.code, 'input', 'input_value_mismatch'),
            (self.code, 'change', 'change_value_mismatch'),
        ):
            with self.subTest(diagnostic=diagnostic):
                self.code = code
                self.prompts.clear()
                self.messages.clear()
                args = self.install('<input data-otp type="number" aria-label="Verification Code">')
                if event:
                    self.page.evaluate("event => document.querySelector('[data-otp]')"
                                       ".addEventListener(event, e => { e.target.value = ''; })", event)
                result = self.fill(args)
                self.assertEqual(result, {'success': False, 'status': 'write_unknown',
                                          'stage': 'write', 'error_type': diagnostic})
                self.assert_fields([''])
                self.assertEqual(self.page.evaluate('window.writes'), 1)
                self.assertEqual((len(self.prompts), len(self.messages)), (1, 1))

    def test_length_mismatch_ends_after_one_prompt_without_writes(self):
        self.code = '04728'
        for markup in (
            '<section>' + self.numbered() + '</section>',
            '<form>' + '<input data-otp name="otp" maxlength="1">'*6 + '</form>',
        ):
            with self.subTest(markup=markup):
                self.prompts.clear()
                self.messages.clear()
                args = self.install(markup)
                result = self.fill(args)
                self.assertEqual(result['status'], 'code_mismatch', result)
                self.assert_fields(['']*len(args['otp_nodes']))
                self.assertEqual((len(self.prompts), len(self.messages)), (1, 1))

    def test_private_cancel_and_target_changes(self):
        def replace():
            capture = self.fixture.capture
            capture.call('Runtime.evaluate', {'expression': "{const e=document.querySelector('[data-otp]');e.replaceWith(e.cloneNode())}"},
                         session_id=capture.page_session_id)

        for before, after, choice, action, links, status in (
            (None, None, 'deny', 'submit', 0, 'consent_declined'),
            (replace, None, 'once', 'submit', 0, 'refused'),
            (None, None, 'once', 'cancel', 1, 'cancelled'),
            (None, replace, 'once', 'submit', 1, 'refused'),
            (None, lambda: self.service.stopped(session_id='synthetic-otp-session'), 'once', 'submit', 1, 'cancelled'),
        ):
            with self.subTest(status=status, links=links):
                self.prompts.clear()
                self.messages.clear()
                self.choice, self.action = choice, action
                self.before_answer, self.after_delivery = before or (lambda: None), after or (lambda: None)
                args = self.install('<input data-otp autocomplete="one-time-code">')
                result = self.fill(args)
                self.assertEqual(result['status'], status, result)
                self.assert_fields([''])
                self.assertEqual((len(self.prompts), len(self.messages)), (1, links))

    def test_lost_write_reply_is_not_retried(self):
        from importlib import import_module
        cls = import_module('_secure_entry_otp_test.secure_entry.otp').OtpTarget
        original = cls.invoke
        def invoke(target, sid, obj, js, args=()):
            result = original(target, sid, obj, js, args)
            if 'this.write' in js:
                raise TimeoutError('synthetic lost reply')
            return result
        args = self.install('<input data-otp autocomplete="one-time-code">')
        with patch.object(cls, 'invoke', invoke):
            result = self.fill(args, turn='ambiguous')
        self.assertEqual(result['status'], 'write_unknown', result)
        self.assertEqual(result['error_type'], 'write_dispatch_unconfirmed')
        for retry in (self.fill(args, turn='ambiguous'), self.native_code('ambiguous')):
            self.assertEqual(retry.get('error_type'), 'otp_prompt_already_attempted', retry)
        self.assert_fields([self.code])
        self.assertEqual(self.page.evaluate('window.writes'), 1)
        self.assertEqual((len(self.prompts), len(self.messages)), (1, 1))
        self.assertEqual(next(iter(self.service.broker.requests.values())).status, 'write_unknown')
        self.assertEqual(self.fill(args, turn='new-turn')['status'], 'filled')

    def test_takeover_and_handback_before_entry_refuses(self):
        from tools.bot_desktop import lease

        def takeover():
            lease.acquire('synthetic-otp-viewer')
            lease.release('synthetic-otp-viewer')

        self.before_answer = takeover
        args = self.install('<input data-otp autocomplete="one-time-code">')
        self.assertEqual(self.fill(args)['status'], 'refused')
        self.assert_fields([''])
        self.assertEqual((len(self.prompts), len(self.messages)), (1, 0))

    def test_framework_edit_after_write_before_readback_is_unknown(self):
        from importlib import import_module

        cls = import_module('_secure_entry_otp_test.secure_entry.otp').OtpTarget
        original = cls.invoke
        capture = self.fixture.capture

        def invoke(target, sid, obj, js, args=()):
            result = original(target, sid, obj, js, args)
            if 'this.write' in js:
                capture.call('Runtime.evaluate', {'expression': "document.querySelector('[data-otp]').value=''"},
                             session_id=capture.page_session_id)
            return result

        args = self.install('<input data-otp type="number" aria-label="Verification Code">')
        with patch.object(cls, 'invoke', invoke):
            result = self.fill(args)
        self.assertEqual(result['status'], 'write_unknown', result)
        self.assertEqual(result['error_type'], 'readback_value_mismatch')
        self.assert_fields([''])
        self.assertEqual(self.page.evaluate('window.writes'), 1)

    def test_unexpected_write_reply_is_not_exposed(self):
        from importlib import import_module

        cls = import_module('_secure_entry_otp_test.secure_entry.otp').OtpTarget
        original = cls.invoke

        def invoke(target, sid, obj, js, args=()):
            reply = original(target, sid, obj, js, args)
            return f'unexpected synthetic reply: {self.code}' if 'this.write' in js else reply

        args = self.install('<input data-otp type="number" aria-label="Verification Code">')
        with patch.object(cls, 'invoke', invoke):
            result = self.fill(args)
        self.assertEqual(result, {'success': False, 'status': 'write_unknown',
                                  'stage': 'write', 'error_type': 'write_unverified'})
        self.assert_fields([self.code])
        self.assertEqual(self.page.evaluate('window.writes'), 1)

    def native_code(self, turn):
        from unittest.mock import patch
        from tools import browser_vault_tool

        # Do not look up any native backends in this manual-code test.
        with patch.object(browser_vault_tool, '_saved_login', return_value=(None, None)):
            return self.tool('browser_vault', {'action': 'enter_code'}, turn)

    def test_manual_consent_denial_blocks_both_routes_until_next_turn(self):
        args = self.install('<input data-otp autocomplete="one-time-code">')
        self.choice = 'deny'
        self.assertEqual(self.fill(args, turn='first')['status'], 'consent_declined')
        self.choice = 'once'
        repeat = self.fill(args, turn='first')
        crossed = self.native_code('first')
        self.assertEqual((len(self.prompts), len(self.messages)), (1, 0))
        self.assertEqual(repeat.get('error_type'), 'otp_prompt_already_attempted', repeat)
        self.assertEqual(crossed.get('error_type'), 'otp_prompt_already_attempted', crossed)
        self.assertEqual(self.fill(args, turn='second')['status'], 'filled')
        self.assertEqual((len(self.prompts), len(self.messages)), (2, 1))

    def test_native_cancellation_blocks_both_routes_until_next_turn(self):
        args = self.install('<input data-otp autocomplete="one-time-code">')
        self.action = 'cancel'
        first = self.native_code('first')
        self.assertEqual(first['status'], 'cancelled', first)
        self.action = 'submit'
        repeat = self.native_code('first')
        crossed = self.fill(args, turn='first')
        self.assertEqual((len(self.prompts), len(self.messages)), (0, 1))
        self.assertEqual(repeat.get('error_type'), 'otp_prompt_already_attempted', repeat)
        self.assertEqual(crossed.get('error_type'), 'otp_prompt_already_attempted', crossed)
        self.assertEqual(self.fill(args, turn='second')['status'], 'filled')

    def test_native_no_field_leaves_same_turn_available(self):
        self.install('<input name="search">')
        first = self.native_code('first')
        self.assertEqual(first.get('error_type'), 'no_code_field', first)
        self.assertEqual((len(self.prompts), len(self.messages)), (0, 0))
        args = self.install('<input data-otp autocomplete="one-time-code">')
        self.assertEqual(self.fill(args, turn='first')['status'], 'filled')

    def test_wire_debug_refuses_before_prompt(self):
        import logging

        logger = logging.getLogger('websockets.client')
        args = self.install('<input data-otp autocomplete="one-time-code">')
        old = logger.level
        try:
            logger.setLevel(logging.DEBUG)
            self.assertEqual(self.fill(args)['status'], 'refused')
        finally:
            logger.setLevel(old)
        self.assert_fields([''])
        self.assertEqual((len(self.prompts), len(self.messages)), (0, 0))

    def test_ambiguous_delivery_never_retries_or_uses_received_input(self):
        from gateway.outbound import send as sender

        original = sender.send_message_tool
        def lost_reply(args):
            original(args)
            raise TimeoutError('synthetic lost send reply')

        args = self.install('<input data-otp autocomplete="one-time-code">')
        with patch.object(sender, 'send_message_tool', side_effect=lost_reply) as send:
            self.assertEqual(self.fill(args)['status'], 'cancelled')
        send.assert_called_once()
        self.assert_fields([''])
        self.assertEqual((len(self.prompts), len(self.messages)), (1, 1))

    def cross_origin_otp(self):
        url = 'https://provider.test/otp'
        self.fixture.context.route(url, lambda r: r.fulfill(content_type='text/html',
            body='<input id="otp" autocomplete="one-time-code">'))
        self.page.evaluate("url=>document.body.innerHTML=`<input id='parent' autocomplete='one-time-code'><iframe src='${url}'></iframe>`", url)
        self.page.frame_locator('iframe').locator('#otp').wait_for()
        child = self.page.frame(url=url)
        self.assertIsNotNone(child)
        session = self.fixture.context.new_cdp_session(child)
        try:
            root = session.send('DOM.getDocument')['root']['nodeId']
            node = session.send('DOM.querySelector', {'nodeId':root, 'selector':'#otp'})['nodeId']
            backend = session.send('DOM.describeNode', {'nodeId':node})['node']['backendNodeId']
            frame = session.send('Page.getFrameTree')['frameTree']['frame']['id']
        finally:
            session.detach()
        args = dict(parent=self.fixture.parent, frame=frame, origin='https://merchant.test',
                    frame_origin='https://provider.test', otp_nodes=[backend])
        return args, child

    def test_split_cross_origin_same_renderer_does_not_require_field_hints(self):
        # Same site, different origin: create the child world through the
        # parent session explicitly, proving this is not an OOPIF fallback.
        origin = 'https://widget.merchant.test'
        url = origin + '/otp'
        markup = '<section>' + ''.join(
            f'<input id="otp-{i}" aria-label="{i + 1} digit"'
            + (' autocomplete="one-time-code"' if i == 0 else '') + '>'
            for i in range(6)
        ) + '</section>'
        self.fixture.context.route(url, lambda r: r.fulfill(content_type='text/html', body=markup))
        self.page.evaluate("url=>document.body.innerHTML=`<input id='parent'><iframe src='${url}'></iframe>`", url)
        self.page.frame_locator('iframe').locator('#otp-5').wait_for()
        child = self.page.frame(url=url)
        session = self.fixture.context.new_cdp_session(self.page)
        try:
            frame = session.send('Page.getFrameTree')['frameTree']['childFrames'][0]['frame']['id']
            world = session.send('Page.createIsolatedWorld', {'frameId': frame})['executionContextId']
            root = session.send('DOM.getDocument')['root']['nodeId']
            parent_node = session.send('DOM.querySelector', {'nodeId': root, 'selector': '#parent'})['nodeId']
            foreign = session.send('DOM.describeNode', {'nodeId': parent_node})['node']['backendNodeId']
            nodes = []
            for i in range(6):
                ref = session.send('Runtime.evaluate', {
                    'contextId': world, 'expression': f'document.getElementById("otp-{i}")',
                })['result']['objectId']
                nodes.append(session.send('DOM.describeNode', {'objectId': ref})['node']['backendNodeId'])
        finally:
            session.detach()
        args = dict(parent=self.fixture.parent, frame=frame, origin='https://merchant.test',
                    frame_origin=origin, otp_nodes=nodes)
        self.assertTrue(child.evaluate("[...document.querySelectorAll('input')].every(e=>e.maxLength===-1)"))
        for bad in (dict(args, otp_nodes=[foreign, *nodes[1:]]),
                    dict(args, frame_origin='https://merchant.test')):
            result = self.fill(bad, turn='same-renderer')
            self.assertEqual((result['status'], result['stage']), ('refused', 'target_binding'))
        self.assertEqual((len(self.prompts), len(self.messages)), (0, 0))
        result = self.fill(args, turn='same-renderer')
        self.assertEqual(result['status'], 'filled', result)
        self.assertTrue(child.evaluate("code=>[...document.querySelectorAll('input')].every((e,i)=>e.value===code[i])", self.code))
        self.assertTrue(self.page.evaluate('document.querySelector("#parent").value===""'))
        self.assertEqual((len(self.prompts), len(self.messages)), (1, 1))

    def test_explicit_mapping_leaves_format_validation_to_site(self):
        self.code = 'Ab-72!'
        args = self.install('<section>' + '<input data-otp pattern="[0-9]">'*6 + '</section>')
        result = self.fill(args)
        self.assertEqual(result['status'], 'filled', result)
        self.assert_fields(list(self.code))

    def test_parent_change_after_child_readback_is_unknown(self):
        from importlib import import_module

        cls = import_module('_secure_entry_otp_test.secure_entry.otp').OtpTarget
        original = cls.invoke
        args, child = self.cross_origin_otp()
        capture = self.fixture.capture

        def invoke(target, sid, obj, js, args=()):
            result = original(target, sid, obj, js, args)
            if 'this.verify' in js and result is True:
                capture.call('Runtime.evaluate', {'expression': "history.pushState(null, '', '#changed')"},
                             session_id=target.psid)
            return result

        with patch.object(cls, 'invoke', invoke):
            result = self.fill(args)
        self.assertEqual(result['status'], 'write_unknown', result)
        self.assertEqual(result['error_type'], 'parent_postflight_unverified')
        self.assertTrue(child.evaluate('code=>document.querySelector("#otp").value===code', self.code))

    def test_only_selected_cross_origin_document_receives_code(self):
        args, child = self.cross_origin_otp()
        result = self.fill(args)
        self.assertEqual(result['status'], 'filled', result)
        self.assertTrue(child.evaluate('code=>document.querySelector("#otp").value===code', self.code))
        self.assertTrue(self.page.evaluate('document.querySelector("#parent").value===""'))
        self.assertEqual((len(self.prompts), len(self.messages)), (1, 1))
