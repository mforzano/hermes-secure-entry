"""Opt-in acceptance on stock Hermes 1.1.1: python tests/stock_dm_acceptance.py."""
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def loopback_port():
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        last = (body.get('messages') or [{}])[-1]
        message = {'role': 'assistant', 'content': 'fixture turn complete'}
        if last.get('role') == 'user' and 'fixture' in str(last['content']):
            words = str(last['content'])
            name, args = 'secure_entry_request', {'operation': 'add_card', 'origin': 'https://merchant.invalid'}
            for action in ('status', 'cancel'):
                match = re.search(r'fixture ' + action + r' ([a-f0-9]{32})', words)
                if match:
                    name, args = 'secure_entry_' + action, {'request_id': match.group(1)}
            if 'fixture list held cards' in words:
                name, args = 'secure_entry_card_list', {}
            message = {'role': 'assistant', 'content': None, 'tool_calls': [
                {'id': 'call_fixture', 'index': 0, 'type': 'function',
                 'function': {'name': name, 'arguments': json.dumps(args)}}]}
        if last.get('role') == 'tool':
            self.server.results.append(json.loads(last['content']))
        self.server.bodies.append(body)
        streamed = body.get('stream')
        choice = {'index': 0, ('delta' if streamed else 'message'): message,
                  'finish_reason': 'tool_calls' if 'tool_calls' in message else 'stop'}
        result = json.dumps({'id': 'fixture', 'choices': [choice]})
        data = ('data: ' + result + '\n\ndata: [DONE]\n\n' if streamed else result).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if streamed else 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def until(fn, timeout=45):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if (value := fn()) is not None:
                return value
        except OSError:
            pass
        time.sleep(.1)
    raise AssertionError('Timed out waiting for the isolated fixture')


def main():
    from hermes_cli.plugins_manifest import running_hermes_version
    assert running_hermes_version() == '1.1.1'
    repo = Path(__file__).resolve().parents[1]
    scratch = Path(os.environ['TMPDIR']).resolve()
    with tempfile.TemporaryDirectory(prefix='secure-dm-', dir=scratch) as directory, \
            ThreadingHTTPServer(('127.0.0.1', 0), Model) as peer:
        root = Path(directory)
        home = root / 'home'
        plugins = home / 'plugins'
        candidate = plugins / 'secure-entry'
        ordinary = plugins / 'fixturechat'
        candidate.mkdir(parents=True)
        ordinary.mkdir()
        for name in ('__init__.py', 'plugin.yaml'):
            shutil.copyfile(repo / name, candidate / name)
        shutil.copytree(repo / 'secure_entry', candidate / 'secure_entry', ignore=shutil.ignore_patterns('__pycache__'))
        shutil.copyfile(repo / 'tests/fixtures/ordinary_dm.py', ordinary / '__init__.py')
        (ordinary / 'plugin.yaml').write_text('name: fixturechat\nversion: 1.0.0\ndescription: Ordinary test adapter\nkind: platform\n', encoding='utf-8')
        adapter_port, form_port, api_port = (loopback_port() for _ in range(3))
        bearer = secrets.token_urlsafe(32)
        api_key = secrets.token_urlsafe(32)
        cfg = {'model': {'provider': 'custom', 'default': 'fixture-model',
                         'base_url': f'http://127.0.0.1:{peer.server_port}/v1'},
               'gateway': {'multiplex_profiles': False}, 'terminal': {'cwd': str(root)},
               'auxiliary': {'title_generation': {'enabled': False}},
               'platforms': {'fixturechat': {'enabled': True, 'token': bearer, 'extra': {'port': adapter_port}}},
               'platform_toolsets': {'fixturechat': ['secure_entry']},
               'plugins': {'enabled': ['secure-entry', 'fixturechat'], 'isolation': 'in_process',
                           'secure-entry': {'port': form_port, 'public_base_url': 'https://forms.example.invalid'}}}
        (home / 'config.yaml').write_text(json.dumps(cfg), encoding='utf-8')
        (home / 'models_dev_cache.json').write_text('{"fixture":{"id":"fixture","env":[],"models":{}}}', encoding='utf-8')
        keep = ('PATH', 'LANG', 'TZ', 'SYSTEMROOT', 'SYSTEMDRIVE', 'WINDIR', 'COMSPEC', 'PATHEXT',
                'USERPROFILE', 'HOMEDRIVE', 'HOMEPATH', 'PROGRAMDATA', 'PYTHONPATH', 'NUMBER_OF_PROCESSORS')
        env = {k: os.environ[k] for k in keep if k in os.environ}
        for folder in ('temp', 'appdata', 'localappdata', 'runtime', 'install', 'locks'):
            (root / folder).mkdir()
        env.update(HOME=str(home), HERMES_HOME=str(home), TEMP=str(root / 'temp'), TMP=str(root / 'temp'),
                   TMPDIR=str(root / 'temp'), LOCALAPPDATA=str(root / 'localappdata'), APPDATA=str(root / 'appdata'),
                   HERMES_RUNTIME_DIR=str(root / 'runtime'), HERMES_INSTALL_STATE_DIR=str(root / 'install'),
                   HERMES_GATEWAY_LOCK_DIR=str(root / 'locks'), HERMES_DISABLE_LAZY_INSTALLS='1',
                   PYTHONUTF8='1', PYTHONUNBUFFERED='1', PYTHONDONTWRITEBYTECODE='1',
                   FIXTURECHAT_ALLOWED_USERS='first,second', OPENAI_API_KEY='loopback-fixture-only',
                   API_SERVER_ENABLED='true', API_SERVER_HOST='127.0.0.1', API_SERVER_KEY=api_key,
                   API_SERVER_PORT=str(api_port))
        peer.results, peer.bodies = [], []
        peer_thread = threading.Thread(target=peer.serve_forever, daemon=True)
        peer_thread.start()
        model_log = root / 'gateway.log'

        def adapter(path, body=None, key=bearer):
            data = json.dumps(body).encode() if body is not None else None
            request = urllib.request.Request(f'http://127.0.0.1:{adapter_port}/{path}', data=data,
                headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
            with urllib.request.urlopen(request, timeout=3) as response:
                return json.load(response)

        def turn(text, chat='first-dm', user='first', kind='dm'):
            index = len(peer.results)
            def finishes():
                return sum(c == chat and text == 'fixture turn complete' for c, text in adapter('messages'))

            before = finishes()
            adapter('message', {'text': text, 'chat': chat, 'user': user, 'type': kind})
            result = until(lambda: peer.results[index] if len(peer.results) > index else None)
            until(lambda: True if finishes() > before else None)
            return result

        def auth_probe(key):
            url = f'http://127.0.0.1:{api_port}/plugins/fixturechat/auth-probe'
            # A body claiming a session is still just data at the stock API hook.
            request = urllib.request.Request(url, data=b'{"session_id":"a-guessed-session"}',
                headers={'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json'})
            with urllib.request.urlopen(request, timeout=3) as response:
                return response.read()

        with model_log.open('w', encoding='utf-8') as log:
            command = [sys.executable, '-c', 'import asyncio; from gateway.run import start_gateway; '
                       'raise SystemExit(not asyncio.run(start_gateway(force=True)))']
            process = subprocess.Popen(command, env=env, cwd=root, stdin=subprocess.DEVNULL, stdout=log,
                                       stderr=subprocess.STDOUT)
            try:
                until(lambda: adapter('messages'))
                try:
                    adapter('messages', key='wrong')
                except urllib.error.HTTPError as exc:
                    assert exc.code == 401
                else:
                    raise AssertionError('Unauthenticated fixture peer admitted')
                issued = turn('fixture save the dummy card')
                assert issued.get('status') == 'pending' and 'url' not in issued, issued.get('status')
                notices = [row for row in until(lambda: adapter('messages')) if '/r/' in row[1]]
                assert len(notices) == 1 and notices[0][0] == 'first-dm'
                token = re.search(r'/r/([\w-]+)', notices[0][1]).group(1)
                rid = issued['request_id']
                assert turn('fixture status ' + rid, chat='other-dm', user='second')['status'] == 'unavailable'
                assert turn('fixture cancel ' + rid, chat='other-dm', user='second')['status'] == 'unavailable'
                local = f'http://127.0.0.1:{form_port}/r/{token}'
                pan = '4111111111111111'
                cvc = '931'
                with urllib.request.urlopen(local, timeout=3) as response:
                    html = response.read().decode()
                csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
                fields = {'card_number': pan, 'exp_year': '2031', 'exp_month': '7', 'cvc': cvc,
                          'cardholder_name': 'Fixture Customer', 'billing_postal_code': '10001'}
                data = urllib.parse.urlencode({'csrf': csrf, 'action': 'submit', **fields}).encode()
                if '--browser' in sys.argv:
                    from playwright.sync_api import sync_playwright
                    with sync_playwright() as playwright:
                        browser = playwright.chromium.launch(channel='chrome', headless=True)
                        try:
                            page = browser.new_page()
                            page.goto(local)
                            for name, value in fields.items():
                                page.locator(f'#{name}').fill(value)
                            page.get_by_role('button', name='Continue securely').click()
                            assert page.get_by_role('status').text_content() == 'saved'
                            html = page.content()
                        finally:
                            browser.close()
                else:
                    with urllib.request.urlopen(local, data=data, timeout=3) as response:
                        html = response.read().decode()
                assert 'Saved in the native encrypted vault' in html
                assert turn('fixture status ' + rid)['status'] == 'saved'
                with urllib.request.urlopen(local, data=data, timeout=3) as response:
                    assert 'Saved in the native encrypted vault' in response.read().decode()
                assert len(turn('fixture list held cards')['cards']) == 1
                assert turn('fixture try from the group', chat='test-group', kind='group')['status'] == 'unavailable'
                assert all(chat != 'test-group' for chat, text in adapter('messages') if '/r/' in text)
                second = turn('fixture issue again')
                assert second['status'] == 'pending'
                assert turn('fixture cancel ' + second['request_id'])['status'] == 'cancelled'
                second_notice = [row for row in adapter('messages') if '/r/' in row[1]][-1]
                assert second_notice[0] == 'first-dm'
                cancelled = re.search(r'/r/([\w-]+)', second_notice[1]).group(1)
                with urllib.request.urlopen(f'http://127.0.0.1:{form_port}/r/{cancelled}', timeout=3) as response:
                    assert '<p role="status">cancelled</p>' in response.read().decode()
                try:
                    auth_probe('wrong-key')
                except urllib.error.HTTPError as exc:
                    assert exc.code == 401
                else:
                    raise AssertionError('Unauthenticated SDK route admitted')
                assert auth_probe(api_key) == b'no-native-turn'
                voice_or_text = json.dumps(peer.bodies)
                assert all(value not in voice_or_text for value in (pan, token, cancelled, api_key))
                assert all(value not in model_log.read_text(encoding='utf-8', errors='replace')
                           for value in (pan, token, cancelled, api_key))
                for path in home.rglob('*'):
                    if path.is_file() and (path.suffix in ('.db', '.jsonl', '.log') or path.name.endswith('-wal')):
                        payload = path.read_bytes()
                        assert all(value.encode() not in payload for value in (pan, token, cancelled, api_key)), path.name
                print('Stock Hermes DM, real registered tool, HTTP form, saved card, scoped status/cancel, replay and model/log isolation verified.')
                print('The stock SDK route rejected the wrong API key; a valid key did not bind a human turn.')
            except Exception:
                # Report fixed diagnostic categories only; fixture service logs may contain private test data.
                print('fixture gateway exited:', process.poll(), 'model requests:', len(peer.bodies),
                      'model results:', len(peer.results))
                raise
            finally:
                process.terminate()
                process.wait(20)
                peer.shutdown()


if __name__ == '__main__':
    main()
