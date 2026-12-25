"""用临时数据根和合成模型检查跨平台 CLI；--loopback 另走一次真实本机 HTTP。"""
from contextlib import redirect_stdout, redirect_stderr
import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'bin'))
from frclyo import config, dispatch, ledger, local
from frclyo.local_api import LocalError
sys.path.pop(0)
MODEL = 'demo/model:4b'
BODY = '统计样例，文本不进入回执'
ANSWER = '四道题，完成三道。'
USAGE = dict(input_tokens=31, output_tokens=10, total_tokens=41)


class LocalFixture(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / '测试 空格'
        self.card = self.root / '说明.txt'
        self.cfg = self.root / '配置/config.json'
        # 测试环境绝不沿用用户的模型、账户或旧配置。
        env = {k: v for k, v in os.environ.items() if not k.startswith(('FRCLYO_', 'WORKER_'))}
        env.update(FRCLYO_HOME=str(self.root), FRCLYO_CONFIG=str(self.cfg))
        change = patch.dict(os.environ, env, clear=True)
        change.start()
        self.addCleanup(change.stop)
        self.addr = 'http://127.0.0.1:1234/v1'

    def invoke(self, *args, ok=True):
        command = [sys.executable, '-I', '-X', 'utf8', '-B', str(ROOT / 'bin/aw')]
        p = subprocess.run(command + list(args), capture_output=True, encoding='utf-8', timeout=35)
        self.assertEqual(p.returncode == 0, ok, (args, p.stdout, p.stderr))
        self.assertNotIn('Traceback', p.stderr)
        return p.stdout.strip()

    def create(self):
        task = self.invoke('ledger', 'new', '--project', '离线验证', '--title', '本地测试', '--source', 'ZZ')
        self.card.write_text(BODY, encoding='utf-8-sig')
        return task

    def call(self, *args, ok=True, command=local.main):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(out):
            rc = command(list(args))
        self.assertEqual(rc == 0, ok, out.getvalue())
        return out.getvalue()


class LocalCLI(LocalFixture):
    def test_read_only_probe_never_loads_or_downloads(self):
        with patch.object(local.LocalAPI, 'models', return_value=[MODEL]) as listing, \
                patch.object(local.LocalAPI, 'chat', side_effect=AssertionError):
            text = self.call('doctor')
            self.assertEqual(listing.call_count, 3)
            self.assertIn(MODEL, text)
            self.assertIn('未试答', text)
            self.assertFalse(self.root.exists())
        with patch.object(local.LocalAPI, 'models', return_value=[]):
            self.assertIn('没有可选', self.call('doctor', ok=False))
        with patch.object(local.LocalAPI, 'models', side_effect=LocalError('不可达')):
            self.assertIn('未找到', self.call('doctor', ok=False))

    def test_probe_only_configured_model_and_timeout(self):
        # 探测中只有第二个服务具备所需模型。自定义超时不能遮掉该服务。
        self.cfg.parent.mkdir(parents=True)
        for settings, args, expected in [
            ({'model': MODEL}, [], 2),
            ({'timeout': 15}, [], 15),
            ({'model': MODEL, 'timeout': 15}, ['--timeout', '1'], 1),
        ]:
            self.cfg.write_text(json.dumps({'local': settings}), encoding='utf-8')
            with self.subTest(settings=settings), patch.object(local, 'LocalAPI') as cls:
                cls.return_value.models.side_effect = [[], [MODEL], []]
                text = self.call('doctor', *args)
                self.assertIn('lmstudio (1234)', text)
                self.assertIn('--server lmstudio', text)
                self.assertEqual(cls.return_value.models.call_count, 3)
                self.assertEqual([(c.args[0], c.kwargs['timeout']) for c in cls.call_args_list[-3:]],
                                 [(local._url(name), expected) for name in local.SERVERS])
                cls.return_value.chat.assert_not_called()
        for invalid in (True, 0, 0.5, 15.0, 601, '15', None):
            self.cfg.write_text(json.dumps({'local': {'timeout': invalid}}), encoding='utf-8')
            with self.subTest(invalid=invalid), patch.object(local, 'LocalAPI') as cls:
                self.assertIn('整数秒', self.call('doctor', ok=False))
                cls.assert_not_called()

    def test_local_config_and_no_silent_credentials(self):
        self.cfg.parent.mkdir(parents=True)
        self.cfg.write_text(json.dumps({'local': {'base_url': self.addr, 'model': MODEL}}), encoding='utf-8')
        with patch.object(local, 'LocalAPI') as cls:
            cls.return_value.models.return_value = [MODEL]
            os.environ['FRCLYO_LOCAL_API_KEY'] = 'test-credential'
            self.call('doctor')
            cls.assert_called_once_with(self.addr, 120, None)
            os.environ['FRCLYO_LOCAL_URL'] = self.addr
            self.call('models')
            cls.assert_called_with(self.addr, 120, 'test-credential')
            self.call('models', '--server', 'ollama')
            cls.assert_called_with('http://127.0.0.1:11434/v1', 120, None)
        with patch('socket.socket', side_effect=AssertionError):
            self.call('models', '--url', 'https://example.invalid', ok=False)
            self.call('ask', 'test', '--model', 'demo:cloud', ok=False)

    def test_failure_receipt_no_overwrite_and_no_prompt_leak(self):
        task = self.create()
        args = ['run', task, 'r1', '--model', MODEL, '--card', str(self.card)]
        with patch.object(local.LocalAPI, 'chat', side_effect=LocalError('本地模型请求超时。')) as send:
            self.call(*args, ok=False)
            self.call(*args, ok=False)
            self.assertEqual(send.call_count, 1)
        path = self.root / '交付' / task / 'r1'
        raw = (path / '回执.json').read_text(encoding='utf-8')
        self.assertNotIn(BODY, raw)
        self.assertEqual(json.loads(raw)['状态'], '超时')
        self.assertFalse((path / '结果.txt').exists())
        self.invoke('ledger', 'block', task, '待复核')
        with patch('socket.socket', side_effect=AssertionError):
            self.call('run', task, 'r2', '--card', str(self.card), '--model', MODEL, ok=False)
        self.assertFalse((path.parent / 'r2').exists())

    def test_dispatch_validation_and_serial_path(self):
        task = self.create()
        cfg = config.load()
        job = {'任务': task, '工人': 'local', '模型': MODEL, '卡': str(self.card)}
        jobs, errors = dispatch.validate_queue([job], cfg)
        self.assertFalse(errors, errors)
        self.assertEqual(jobs[0]['超时'], 120)
        cfg['local'] = {'timeout': 15}
        jobs, errors = dispatch.validate_queue([job], cfg)
        self.assertFalse(errors, errors)
        self.assertEqual(jobs[0]['超时'], 15)
        self.assertEqual(dispatch.validate_queue([{**job, '超时': 30}], cfg)[0][0]['超时'], 30)
        for extra in [dict(输入=str(self.root)), dict(网页=1), dict(超时=601), dict(轮='..'),
                      dict(模型='any:cloud'), dict(url=self.addr), dict(档位='high')]:
            self.assertTrue(dispatch.validate_queue([{**job, **extra}], cfg)[1], extra)
        with patch.object(local.LocalAPI, 'chat', return_value=dict(text=ANSWER, usage=USAGE)):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(dispatch.windows_dispatch(jobs, cfg), 0)
        journal = next((self.root/'运行时/派活').glob('*.jsonl'))
        row = json.loads(journal.read_text(encoding='utf-8'))
        self.assertEqual((row['状态'], dispatch.token_count(row)), ('完成', 41))
        self.assertNotIn(BODY, str(row))
        self.assertEqual(ledger.fold(ledger.read_events(self.root/'账本.jsonl'))[task]['状态'], '开卡')


if __name__ == '__main__' and '--loopback' in sys.argv:
    sys.argv.remove('--loopback')

    class FullPath(LocalFixture):
        def test_cli_to_http_and_back(self):
            requests = []

            class Model(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def reply(self, payload):
                    raw = json.dumps(payload, ensure_ascii=False).encode()
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                def do_GET(self):
                    requests.append(self.path)
                    self.reply(dict(data=[dict(id=MODEL)]))

                def do_POST(self):
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    requests.append((self.path, body['model'], body['messages'][0]['content']))
                    self.reply(dict(choices=[dict(message=dict(content=ANSWER), finish_reason='stop')],
                                    usage=dict(prompt_tokens=31, completion_tokens=10, total_tokens=41)))

            with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Model) as srv:
                thread = threading.Thread(target=srv.serve_forever, daemon=True)
                thread.start()
                try:
                    os.environ.update(FRCLYO_LOCAL_URL='http://127.0.0.1:%d' % srv.server_port,
                                      FRCLYO_LOCAL_MODEL=MODEL)
                    self.assertIn(MODEL, self.invoke('local', 'doctor'))
                    self.assertEqual(requests, ['/v1/models'])
                    # Windows 实机再从两个批处理入口体检，回车只用来结束 pause。
                    if os.name == 'nt':
                        for command in (['aw.cmd', 'local', 'doctor'], ['check-local.cmd']):
                            p = subprocess.run(['cmd.exe', '/d', '/c', *command], cwd=ROOT,
                                               capture_output=True, input=b'\r\n', timeout=35)
                            self.assertEqual(p.returncode, 0, (command, p.stdout, p.stderr))
                            self.assertIn(MODEL.encode('ascii'), p.stdout)
                        self.assertEqual(requests, ['/v1/models'] * 3)
                    prior = len(requests)
                    self.assertIn('试答成功', self.invoke('local', 'doctor', '--live'))
                    self.assertEqual(self.invoke('local', 'ask', '中文'), ANSWER)
                    task = self.create()
                    self.invoke('run', 'local', task, 'r1', str(self.card), MODEL)
                    folder = self.root / '交付' / task
                    receipt = json.loads((folder/'r1/回执.json').read_bytes())
                    self.assertEqual(receipt['结果sha256'], hashlib.sha256(ANSWER.encode()).hexdigest())
                    self.assertEqual(receipt['用量'], USAGE)
                    self.assertEqual(requests[-1], ('/v1/chat/completions', MODEL, local.RULE+'\n\n'+BODY))
                    queue = self.root / 'queue.json'
                    queue.write_text(json.dumps([dict(任务=task, 轮='r2', 卡=str(self.card),
                                                      模型=MODEL, 工人='local')]), encoding='utf-8-sig')
                    self.invoke('dispatch', str(queue), '--dry-run')
                    self.assertFalse((folder/'r2').exists())
                    self.invoke('dispatch', str(queue))
                    self.assertEqual((folder/'r2/结果.txt').read_text(encoding='utf-8'), ANSWER)
                    self.assertIn('review', self.invoke('handoff', task, '--json'))
                    self.invoke('ledger', 'done', task, '--结论', '通过')
                    self.assertIn('done', self.invoke('handoff', task, '--json'))
                    self.assertEqual(len(requests) - prior, 5)
                finally:
                    srv.shutdown()
                    thread.join(timeout=3)


if __name__ == '__main__':
    unittest.main()
