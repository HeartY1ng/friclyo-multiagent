"""默认测试无需端口与模型。加 --loopback 可在本机随机端口上执行一次真实 HTTP 往返。"""
import http.server
import io
import json
import os
from pathlib import Path
import socket
import sys
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'bin'))
try:
    from frclyo.local_api import LocalAPI, LocalError, REQUEST_LIMIT, RESPONSE_LIMIT
finally:
    sys.path.pop(0)


def reply(text='测试完成', reason='stop', **fields):
    return dict(choices=[dict(message={'content': text}, finish_reason=reason)], **fields)


def wire(data, status=200, length=None):
    # 直接交给标准库做 HTTP 解析，保留状态码、长度和编码检查。
    if not isinstance(data, bytes):
        data = json.dumps(data, ensure_ascii=False).encode()
    if length is None:
        length = len(data)
    return ('HTTP/1.1 %d status\r\nContent-Length: %d\r\n\r\n' % (status, length)).encode() + data


class MemorySocket:
    """在套接字边界截获 HTTP 报文；离线组不调用真实的 connect 或 bind。"""

    def __init__(self, raw):
        self.sent = bytearray()
        self.raw = raw

    def makefile(self, mode):
        return io.BytesIO(self.raw)

    def setsockopt(self, *args):
        pass

    def sendall(self, data):
        self.sent.extend(data)

    def close(self):
        pass


class LocalApiTest(unittest.TestCase):
    def setUp(self):
        # 拒绝任何意料之外的真实网络请求。
        guard = patch.object(socket, 'create_connection', side_effect=AssertionError('网络访问'))
        self.connect = guard.start()
        self.addCleanup(guard.stop)

    def respond(self, raw):
        self.connect.side_effect = None
        self.connect.return_value = channel = MemorySocket(raw)
        return channel

    def test_model_list_and_address(self):
        data = {'data': [{'id': name} for name in ['小模型:7b', 'demo/model', '小模型:7b',
                                                  'x:cloud', 'y:13b-cloud']]}
        with patch.dict(os.environ, {'HTTP_PROXY': 'http://proxy.invalid:8080',
                                     'http_proxy': 'http://proxy.invalid:8080'}):
            for url, addr in [('http://localhost:11434', ('127.0.0.1', 11434)),
                              ('http://localhost:1234/v1/', ('127.0.0.1', 1234)),
                              ('http://127.0.0.1:8080/', ('127.0.0.1', 8080)),
                              ('http://[::1]:8080/v1', ('::1', 8080))]:
                with self.subTest(url=url):
                    channel = self.respond(wire(data))
                    self.assertEqual(LocalAPI(url).models(), ['小模型:7b', 'demo/model'])
                    self.assertEqual(self.connect.call_args.args[0], addr)
                    self.assertTrue(channel.sent.startswith(b'GET /v1/models HTTP/1.1\r\n'))
                    self.assertNotIn(b'Authorization:', channel.sent)
        self.respond(wire({'data': []}))
        self.assertEqual(LocalAPI().models(), [])

    def test_invalid_base(self):
        for value in (None, '', 'not-local', 'http://example.invalid/v1', 'https://localhost',
                      'http://127.0.0.1:0', 'http://localhost:65536', 'http://localhost:1/v2',
                      'http://127.0.0.1:123/v1?secret', 'http://127.0.0.1:123/v1#x',
                      'http://user@localhost/v1', 'http://localhost:1@other.invalid',
                      'http://localhost.evil.invalid', 'http://localhost\\@other.invalid/',
                      'http://localhost\n', 'http://[::]', 'http://[::1%lo0]', 'http://127.999',
                      'http://2130706433', 'http://[::ffff:7f00:1]', 'file:///v1'):
            with self.subTest(value=value), self.assertRaises(LocalError) as error:
                LocalAPI(value)
            self.assertNotIn('secret', str(error.exception))
        self.connect.assert_not_called()

    def test_reject_invalid_request_before_io(self):
        for t in (True, 0, float('nan'), float('inf'), 601, '1'):
            with self.assertRaises(LocalError):
                LocalAPI(timeout=t)
        for key in ('x\nextra: y', ' x', 'x\t', '中文', 42):
            with self.assertRaises(LocalError):
                LocalAPI(api_key=key)
        for name in ('', 'x\n', 'x\x1b', 'x\u202e', 'x:cloud', 'x:7b-CLOUD', 4):
            with self.assertRaises(LocalError):
                LocalAPI().chat(name, 'hello')
        for prompt in (None, ' ', '\ud800', 'x' * REQUEST_LIMIT, '例' * (REQUEST_LIMIT // 2)):
            with self.assertRaises(LocalError):
                LocalAPI().chat('m', prompt)
        for count in (0, True, 1.5, 131073):
            with self.assertRaises(LocalError):
                LocalAPI().chat('m', 'hello', count)
        self.connect.assert_not_called()

    def test_utf8_and_usage(self):
        channel = self.respond(wire(reply(usage={'prompt_tokens': 4, 'completion_tokens': 5,
                                                  'total_tokens': 9, 'cache_hits': 4})))
        result = LocalAPI(api_key='local-fixture').chat('幻象:1b', '第一行\n第二行', max_tokens=12)
        self.assertEqual(result, {'text': '测试完成',
                                  'usage': {'input_tokens': 4, 'output_tokens': 5, 'total_tokens': 9}})
        headers, body = channel.sent.split(b'\r\n\r\n')
        self.assertTrue(headers.startswith(b'POST /v1/chat/completions HTTP/1.1'))
        self.assertIn(b'Authorization: Bearer local-fixture', headers)
        self.assertEqual(json.loads(body), dict(model='幻象:1b', max_tokens=12, stream=False,
                                                messages=[dict(role='user', content='第一行\n第二行')]))

    def test_missing_or_invalid_usage(self):
        for invalid in (None, [], {}, {'prompt_tokens': 1}, {'total_tokens': 3},
                        {'prompt_tokens': True, 'completion_tokens': 1},
                        {'prompt_tokens': 1, 'completion_tokens': -1},
                        {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 4},
                        {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3.0}):
            self.respond(wire(reply(usage=invalid)))
            self.assertEqual(LocalAPI().chat('m', 'test')['usage'], {})
        self.respond(wire(reply(usage={'prompt_tokens': 3, 'completion_tokens': 0})))
        self.assertEqual(LocalAPI().chat('m', 'test')['usage']['total_tokens'], 3)

    def test_malformed_model_list(self):
        for invalid in (None, {}, {'data': [None]}, {'data': [{'id': 'model\nname'}]},
                        {'data': 'broken'}, {'error': 'private', 'data': []}):
            self.respond(wire(invalid))
            with self.assertRaises(LocalError):
                LocalAPI().models()

    def test_unsafe_or_incomplete_response(self):
        tool = reply()
        tool['choices'][0]['message']['tool_calls'] = [{'id': 'tool'}]
        for bad in (reply('  '), reply('private', reason='length'), reply(reason='tool_calls'),
                    tool, {'choices': [{}]}, {'choices': []}, {'error': 'private'},
                    b'\xff', b'not json', b'{"choices":[{"message":{"content":"\\ud800"}}]}'):
            self.respond(wire(bad))
            with self.assertRaises(LocalError) as error:
                LocalAPI().chat('m', 'private')
            self.assertNotIn('private', str(error.exception))

    def test_http_errors_no_retry_or_leaks(self):
        for raw in (b'HTTP/1.1 302 Found\r\nLocation: http://external.invalid/\r\n\r\n',
                    wire(b'private', 401), wire(b'private', 503), b'private\r\n',
                    wire(reply(), length=RESPONSE_LIMIT + 1), wire(reply(), length=2000),
                    b'HTTP/1.0 200 OK\r\n\r\n' + b' ' * (RESPONSE_LIMIT + 1)):
            self.connect.reset_mock()
            self.respond(raw)
            with self.assertRaises(LocalError) as error:
                LocalAPI(api_key='private').chat('m', 'private')
            self.assertNotIn('private', str(error.exception))
            self.connect.assert_called_once()

    def test_timeout_and_connect_errors(self):
        for problem in (ConnectionRefusedError('private'), socket.timeout('private')):
            self.connect.side_effect = problem
            with self.assertRaises(LocalError) as error:
                LocalAPI().models()
            self.assertNotIn('private', str(error.exception))

    def test_total_timeout(self):
        self.respond(wire({'data': []}))
        with patch('frclyo.local_api.time.monotonic', side_effect=[0, 0, 10]):
            with self.assertRaisesRegex(LocalError, '超时'):
                LocalAPI(timeout=2).models()


if __name__ == '__main__' and '--loopback' in sys.argv:
    # 仅显式直跑该选项时才监听，避免影响无网络权限的离线总验收。
    sys.argv.remove('--loopback')

    class LoopbackTest(unittest.TestCase):
        def test_loopback(self):
            class Handler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    if self.path == '/v1/models':
                        self.wfile.write(wire({'data': [{'id': 'toy'}]}))
                    else:
                        self.send_error(404)

                def do_POST(self):
                    body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                    if self.path == '/v1/chat/completions' and body.get('model') == 'toy':
                        self.wfile.write(wire(reply(body['messages'][0]['content'])))
                    else:
                        self.send_error(404)

            with http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
                thread = threading.Thread(target=server.serve_forever, daemon=True)
                thread.start()
                try:
                    api = LocalAPI('http://localhost:%d' % server.server_port, timeout=3)
                    self.assertEqual(api.models(), ['toy'])
                    self.assertEqual(api.chat('toy', '你好'), {'text': '你好', 'usage': {}})
                finally:
                    server.shutdown()
                    thread.join(timeout=3)


if __name__ == '__main__':
    unittest.main()
