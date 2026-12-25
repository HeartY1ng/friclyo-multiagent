"""B169 专用合成 TLS 夹具：标准库生成公开测试密钥，不读取任何真实凭据。"""
import base64
import functools
import hashlib
import math
import random
from pathlib import Path


# 以下 DER 编码只用于生成测试证书，不参与生产密码学；长度和标签均由夹具控制。
def der(tag, body):
    length = len(body)
    encoded = bytes([length]) if length < 128 else bytes([128 + (length.bit_length() + 7) // 8]) + length.to_bytes((length.bit_length() + 7) // 8, 'big')
    return bytes([tag]) + encoded + body


def seq(*items):
    return der(0x30, b''.join(items))


def integer(value):
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), 'big')
    return der(2, b'\0' + raw if raw[0] & 128 else raw)


def pem(label, data):
    encoded = base64.b64encode(data).decode('ascii')
    return '-----BEGIN %s-----\n%s\n-----END %s-----\n' % (
        label, '\n'.join(encoded[i:i + 64] for i in range(0, len(encoded), 64)), label)


@functools.lru_cache(maxsize=1)
def test_rsa():
    # 固定种子使测试密钥可复现且明确没有保密用途；不调用 openssl 或第三方库。
    rng = random.Random(169)
    bases = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37, 41, 43, 47, 53)
    def prime():
        while True:
            n = rng.getrandbits(1024) | (1 << 1023) | 1
            if math.gcd(n - 1, 65537) != 1 or any(n % p == 0 for p in bases):
                continue
            d, s = n - 1, 0
            while d % 2 == 0:
                d //= 2
                s += 1
            for a in bases:
                x = pow(a, d, n)
                if x in (1, n - 1):
                    continue
                for _ in range(s - 1):
                    x = pow(x, 2, n)
                    if x == n - 1:
                        break
                else:
                    break
            else:
                return n
    p, q = prime(), prime()
    n, e = p * q, 65537
    d = pow(e, -1, (p - 1) * (q - 1))
    private = seq(*(integer(x) for x in (0, n, e, d, p, q, d % (p - 1), d % (q - 1), pow(q, -1, p))))
    return n, e, d, pem('RSA PRIVATE KEY', private)


def certificates(directory, hosts=('api.deepseek.com',)):
    # 自签证书仅在本次客户端上下文显式信任；SAN 决定允许的官方主机名。
    n, e, d, private = test_rsa()
    sha256_rsa = seq(der(6, bytes.fromhex('2a864886f70d01010b')), der(5, b''))
    rsa = seq(der(6, bytes.fromhex('2a864886f70d010101')), der(5, b''))
    name = seq(der(0x31, seq(der(6, b'\x55\x04\x03'), der(12, b'B169 synthetic fixture'))))
    validity = seq(der(0x17, b'200101000000Z'), der(0x17, b'491231235959Z'))
    public = seq(rsa, der(3, b'\0' + seq(integer(n), integer(e))))
    san = seq(der(6, b'\x55\x1d\x11'), der(4, seq(*(der(0x82, h.encode('ascii')) for h in hosts))))
    ca = seq(der(6, b'\x55\x1d\x13'), der(1, b'\xff'), der(4, seq(der(1, b'\xff'))))
    tbs = seq(der(0xa0, integer(2)), integer(169), sha256_rsa, name, validity, name, public, der(0xa3, seq(ca, san)))
    digest = bytes.fromhex('3031300d060960864801650304020105000420') + hashlib.sha256(tbs).digest()
    size = (n.bit_length() + 7) // 8
    encoded = b'\0\x01' + b'\xff' * (size - len(digest) - 3) + b'\0' + digest
    signature = pow(int.from_bytes(encoded, 'big'), d, n).to_bytes(size, 'big')
    cert = pem('CERTIFICATE', seq(tbs, sha256_rsa, der(3, b'\0' + signature)))
    cert_path, key_path = Path(directory) / 'synthetic-cert.pem', Path(directory) / 'synthetic-key.pem'
    cert_path.write_text(cert, encoding='ascii')
    key_path.write_text(private, encoding='ascii')
    return cert_path, key_path

# 测试文件自带合成证书夹具，整棵框架复制后可独立运行，不依赖交付目录。
import contextlib
import importlib.util
import io
import os
import socket
import ssl
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
HOSTS = ('api.deepseek.com', 'api.moonshot.cn', 'api.xiaomimimo.com', 'api.z.ai', 'open.bigmodel.cn')
FAKE_DNS = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('198.18.0.15', 443))]


@contextlib.contextmanager
def runtime():
    # 隔离框架模块缓存；前后各组测试可能使用不同临时副本，不能复用已删除路径。
    previous_path = sys.path[:]
    previous = {k: v for k, v in sys.modules.items() if k == 'frclyo' or k.startswith('frclyo.')}
    for k in previous:
        del sys.modules[k]
    sys.path.insert(0, str(ROOT / 'bin'))
    try:
        spec = importlib.util.spec_from_file_location('b169_proxy', ROOT / 'bin/allowlist-proxy.py')
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        from frclyo import config, execution, keys
        yield module, config, execution, keys
    finally:
        for k in list(sys.modules):
            if k == 'frclyo' or k.startswith('frclyo.'):
                del sys.modules[k]
        sys.modules.update(previous)
        sys.path[:] = previous_path


class ConnectedSocket:
    # 用真实 socketpair 代替 TCP 拨号，记录目的地址；隧道字节与 TLS 仍走真实 socket。
    def __init__(self, raw):
        self.raw = raw
        self.endpoint = None

    def connect(self, endpoint):
        self.endpoint = endpoint

    def __getattr__(self, name):
        return getattr(self.raw, name)


class UpstreamTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.proxy, self.config, self.execution, self.keys = self.stack.enter_context(runtime())

    def connection(self, host, value):
        # 模拟代理端再次校验，再使用原有默认 TLS 上下文。
        conn = self.proxy.open_upstream(host)
        conn.loopback_proxy = self.config.loopback_http_proxy(value)
        self.addCleanup(conn.close)
        return conn

    def test_all_five_hosts_send_connect_and_preserve_tls(self):
        for host in HOSTS:
            with self.subTest(host=host):
                raw = mock.Mock()
                raw.recv.side_effect = [bytes([b]) for b in b'HTTP/1.1 204 Tunnel\r\nX-Proxy: local\r\n\r\n']
                conn = self.connection(host, 'http://127.0.0.2:7897')
                self.assertTrue(conn._context.check_hostname)
                self.assertEqual(conn._context.verify_mode, ssl.CERT_REQUIRED)
                with mock.patch.object(self.proxy.socket, 'socket', return_value=raw) as dial, \
                     mock.patch.object(self.proxy, 'direct_connect') as direct, \
                     mock.patch.object(conn._context, 'wrap_socket') as wrap:
                    conn.connect()
                dial.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
                raw.connect.assert_called_once_with(('127.0.0.2', 7897))
                raw.sendall.assert_called_once_with(('CONNECT %s:443 HTTP/1.1\r\nHost: %s:443\r\n\r\n' % (host, host)).encode())
                wrap.assert_called_once_with(raw, server_hostname=host)
                direct.assert_not_called()
        self.assertEqual(self.proxy.CONNECT_HOSTS, frozenset(HOSTS))

    def test_connect_reason_tab_preserves_tunnel_bytes_and_tls(self):
        # 合法原因短语中的制表符应进入 TLS；响应头后的字节不能被握手读取吞掉。
        raw = mock.Mock()
        payload = b'tunnel-after-header'
        data = iter(bytes([b]) for b in b'HTTP/1.1 200 Connection\tEstablished\r\n\r\n' + payload)
        raw.recv.side_effect = lambda n: next(data, b'')
        conn = self.connection(HOSTS[0], 'http://127.0.0.1:7897')
        with mock.patch.object(self.proxy.socket, 'socket', return_value=raw), \
             mock.patch.object(self.proxy, 'direct_connect') as direct, \
             mock.patch.object(conn._context, 'wrap_socket') as wrap:
            conn.connect()
        wrap.assert_called_once_with(raw, server_hostname=HOSTS[0])
        direct.assert_not_called()
        self.assertEqual(b''.join(data), payload)
        raw.close.assert_not_called()

    def test_padded_decimal_proxy_ports_are_normalized_with_bounded_length(self):
        # 数值范围覆盖两端和常用端口；64 位含零输入可接受，仍按回环 IP 解析。
        for authority, host in (('127.0.0.1', '127.0.0.1'), ('[::1]', '::1')):
            for digits, port in (('007897', 7897), ('00001', 1), ('0065535', 65535),
                                 ('0' * 59 + '65535', 65535)):
                with self.subTest(authority=authority, digits=digits), \
                     contextlib.redirect_stderr(io.StringIO()) as error:
                    self.assertEqual(self.config.loopback_http_proxy(
                        'http://%s:%s' % (authority, digits)), (host, port))
                self.assertEqual(error.getvalue(), '')

    def test_ipv6_literal_endpoint(self):
        raw = mock.Mock()
        raw.recv.side_effect = [bytes([b]) for b in b'HTTP/1.0 200 OK\r\n\r\n']
        conn = self.connection(HOSTS[0], 'http://[0:0:0:0:0:0:0:1]:7897')
        with mock.patch.object(self.proxy.socket, 'socket', return_value=raw) as dial, \
             mock.patch.object(conn._context, 'wrap_socket'):
            conn.connect()
        dial.assert_called_once_with(socket.AF_INET6, socket.SOCK_STREAM)
        raw.connect.assert_called_once_with(('::1', 7897))

    def test_nonlisted_host_and_no_proxy_still_reject_fake_dns(self):
        for host, value in (('example.org', 'http://127.0.0.1:7897'), (HOSTS[0], '')):
            with self.subTest(host=host, value=value), \
                 mock.patch.object(self.proxy.socket, 'getaddrinfo', return_value=FAKE_DNS), \
                 mock.patch.object(self.proxy.socket, 'socket') as dial, \
                 mock.patch.object(self.proxy, 'tunnel_connect') as tunnel:
                with self.assertRaisesRegex(OSError, '非公网解析'):
                    self.connection(host, value).connect()
                dial.assert_not_called()
                tunnel.assert_not_called()

    def test_no_proxy_still_uses_public_dns_ip_with_official_sni(self):
        conn = self.connection(HOSTS[0], '')
        dns = [(socket.AF_INET, socket.SOCK_STREAM, 6, '', ('8.8.8.8', 443))]
        with mock.patch.object(self.proxy.socket, 'getaddrinfo', return_value=dns) as resolve, \
             mock.patch.object(self.proxy.socket, 'socket') as dial, \
             mock.patch.object(conn._context, 'wrap_socket') as wrap, \
             mock.patch.object(self.proxy, 'tunnel_connect') as tunnel:
            conn.connect()
        resolve.assert_called_once_with(HOSTS[0], 443, type=socket.SOCK_STREAM)
        dial.return_value.connect.assert_called_once_with(('8.8.8.8', 443))
        wrap.assert_called_once_with(dial.return_value, server_hostname=HOSTS[0])
        tunnel.assert_not_called()

    def test_invalid_proxy_warns_without_value_and_keeps_direct_rejection(self):
        values = ('http://8.8.8.8:80', 'https://127.0.0.1:7897', 'socks5://127.0.0.1:7897',
                  'http://user:password@127.0.0.1:7897', 'http://127.0.0.1:7897/',
                  'http://127.0.0.1:7897/path', 'http://localhost:7897', 'http://[::2]:7897',
                  'http://[::ffff:127.0.0.1]:7897', 'http://127.0.0.1:0', 'http://127.0.0.1:65536',
                  'http://127.0.0.1:port', 'http://127.0.0.1', 'http://127.0.0.1:7897?x',
                  'http://127.0.0.1:7897#x', ' http://127.0.0.1:7897', 'http://127.0.0.1:7897\n',
                  'http://127.1:7897', 'http://127.000.0.1:7897', 'http://127.256.0.1:7897',
                  # 补零不能放宽数值、ASCII 数字或总长度边界，拒绝后仍保留直连检查。
                  'http://127.0.0.1:000000', 'http://127.0.0.1:0065536',
                  'http://127.0.0.1:100000', 'http://127.0.0.1:+007897',
                  'http://127.0.0.1:００７８９７', 'http://127.0.0.1:',
                  'http://127.0.0.1:' + '0' * 64 + '1',
                  'http://127.0.0.1:' + '9' * 5000)
        for value in values:
            with self.subTest(value=value), contextlib.redirect_stderr(io.StringIO()) as output, \
                 mock.patch.object(self.proxy.socket, 'getaddrinfo', return_value=FAKE_DNS), \
                 mock.patch.object(self.proxy, 'tunnel_connect') as tunnel:
                with self.assertRaisesRegex(OSError, '非公网解析'):
                    self.connection(HOSTS[0], value).connect()
                self.assertIn('已忽略', output.getvalue())
                self.assertNotIn(value, output.getvalue())
                self.assertEqual(len(output.getvalue().splitlines()), 1)
                tunnel.assert_not_called()

    def test_failed_connect_never_falls_back_and_closes_raw_socket(self):
        responses = (b'HTTP/1.1 407 Auth\r\n\r\n', b'HTTP/1.1 502 Failure\r\n\r\n',
                     b'HTTP/1.1 101 Switching\r\n\r\n', b'nonsense\r\n\r\n',
                     b'HTTP/1.1 2000 OK\r\n\r\n', b'HTTP/1.1 200 OK\r\nBad header\r\n\r\n',
                     # HTAB 仅在原因短语中合法，分隔符和其他控制字符仍应拒绝。
                     b'HTTP/1.1\t200 OK\r\n\r\n', b'HTTP/1.1 200\tOK\r\n\r\n',
                     b'HTTP/1.1 200 Bad\x00Reason\r\n\r\n',
                     b'HTTP/1.1 200 Bad\x7fReason\r\n\r\n',
                     b'HTTP/1.1 200 OK\r\nX: bad\x00\r\n\r\n',
                     b'HTTP/1.1 200 OK\r\n folded\r\n\r\n',
                     b'HTTP/1.1 200 OK\r\nX: ' + b'x' * self.proxy.CONNECT_MAX_HEADER + b'\r\n\r\n',
                     b'HTTP/1.1 200 OK\r\n', b'')
        for response in responses:
            with self.subTest(response=response[:50]):
                raw = mock.Mock()
                data = iter(bytes([b]) for b in response)
                raw.recv.side_effect = lambda n: next(data, b'')
                conn = self.connection(HOSTS[0], 'http://127.0.0.1:7897')
                with mock.patch.object(self.proxy.socket, 'socket', return_value=raw), \
                     mock.patch.object(self.proxy, 'direct_connect') as direct, \
                     mock.patch.object(conn._context, 'wrap_socket') as wrap:
                    with self.assertRaises(OSError):
                        conn.connect()
                direct.assert_not_called()
                wrap.assert_not_called()
                raw.close.assert_called_once()
                self.assertLessEqual(raw.recv.call_count, self.proxy.CONNECT_MAX_HEADER)

    def test_timeout_is_total_and_socket_errors_close_without_fallback(self):
        # 不等待十秒：控制单调时钟证明逐字节读不能续期，并覆盖 connect/send/recv 的异常。
        for phase in ('deadline', 'connect', 'sendall', 'recv'):
            with self.subTest(phase=phase):
                raw = mock.Mock()
                raw.recv.return_value = b'H'
                conn = self.connection(HOSTS[0], 'http://127.0.0.1:7897')
                with contextlib.ExitStack() as stack:
                    stack.enter_context(mock.patch.object(self.proxy.socket, 'socket', return_value=raw))
                    direct = stack.enter_context(mock.patch.object(self.proxy, 'direct_connect'))
                    if phase == 'deadline':
                        stack.enter_context(mock.patch.object(self.proxy.time, 'monotonic', side_effect=[0, 0, 1, 2, 11]))
                    else:
                        getattr(raw, phase).side_effect = TimeoutError()
                    with self.assertRaises(TimeoutError):
                        conn.connect()
                raw.close.assert_called_once()
                direct.assert_not_called()

    def tls_exchange(self, hosts, expected_error=None, trust=True):
        # socketpair 中跑真实 CONNECT 字节和 TLS；只替换 TCP 拨号，不替换证书校验器。
        with tempfile.TemporaryDirectory(dir=str(Path(os.environ['TMPDIR']).resolve())) as directory:
            cert, key = certificates(directory, hosts)
            server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server_context.load_cert_chain(cert, key)
            raw, peer = socket.socketpair()
            peer.settimeout(3)
            connected = ConnectedSocket(raw)
            requests, failures = [], []
            def serve():
                try:
                    with peer:
                        data = b''
                        while not data.endswith(b'\r\n\r\n'):
                            block = peer.recv(1)
                            if not block:
                                raise EOFError()
                            data += block
                        requests.append(data)
                        peer.sendall(b'HTTP/1.1 200 Connection established\r\n\r\n')
                        with server_context.wrap_socket(peer, server_side=True) as tls:
                            tls.sendall(b'B169 TLS OK')
                except ssl.SSLError:
                    if expected_error is None:
                        failures.append('unexpected TLS failure')
                except Exception as error:
                    failures.append(type(error).__name__)
            thread = threading.Thread(target=serve)
            conn = self.connection(HOSTS[0], 'http://127.0.0.1:7897')
            if trust:
                conn._context.load_verify_locations(cafile=str(cert))
            thread.start()
            try:
                with mock.patch.object(self.proxy.socket, 'socket', return_value=connected), \
                     mock.patch.object(self.proxy.socket, 'getaddrinfo', return_value=FAKE_DNS) as dns, \
                     mock.patch.object(self.proxy, 'direct_connect') as direct:
                    if expected_error:
                        with self.assertRaises(ssl.SSLCertVerificationError) as raised:
                            conn.connect()
                        self.assertIn(expected_error.replace('-', ' '), raised.exception.verify_message.lower().replace('-', ' '))
                    else:
                        conn.connect()
                        self.assertEqual(conn.sock.recv(64), b'B169 TLS OK')
                    direct.assert_not_called()
                    dns.assert_not_called()
                self.assertEqual(connected.endpoint, ('127.0.0.1', 7897))
                self.assertTrue(conn._context.check_hostname)
                self.assertEqual(conn._context.verify_mode, ssl.CERT_REQUIRED)
            finally:
                conn.close()
                raw.close()
                thread.join(4)
                peer.close()
            self.assertFalse(thread.is_alive())
            self.assertEqual(failures, [])
            self.assertEqual(requests, [b'CONNECT api.deepseek.com:443 HTTP/1.1\r\nHost: api.deepseek.com:443\r\n\r\n'])

    def test_real_tls_trusted_official_hostname_succeeds(self):
        self.tls_exchange((HOSTS[0],))

    def test_real_tls_hostname_mismatch_is_rejected(self):
        self.tls_exchange(('wrong.example',), 'hostname mismatch')

    def test_real_tls_untrusted_certificate_is_rejected(self):
        self.tls_exchange((HOSTS[0],), 'self-signed', trust=False)

    def test_start_proxy_uses_argument_empty_environment_and_key_pipe(self):
        # mock 配置和 key 源；真实匿名管道用于检查交接，永不读取宿主配置或钥匙串。
        # 补零端口必须规范化进 argv，IPv4 与 IPv6 均不能因文本宽度退回直连。
        for value, expected in (('http://127.0.0.1:7897', 'http://127.0.0.1:7897'),
                                ('http://127.0.0.1:007897', 'http://127.0.0.1:7897'),
                                ('http://[::1]:007897', 'http://[::1]:7897'),
                                ('http://[::1]:7897', 'http://[::1]:7897'), ('', None),
                                ('http://user:password@127.0.0.1:7897', None)):
            with self.subTest(value=value):
                handoff = []
                def capture(fd, target, inheritable):
                    self.assertEqual(target, 0)
                    handoff.append(os.read(fd, 4096))
                with mock.patch.object(self.config, 'load', return_value={'codex': {'proxy': value}}), \
                     mock.patch.object(self.keys, 'get_key', return_value='SYNTHETIC-B169-KEY'), \
                     mock.patch.object(self.execution.os, 'getppid', return_value=123), \
                     mock.patch.object(self.execution.os, 'dup2', side_effect=capture), \
                     mock.patch.object(self.execution.os, 'execve', side_effect=SystemExit) as execute, \
                     mock.patch.dict(os.environ, {'HTTPS_PROXY': 'http://other.invalid:99'}), \
                     contextlib.redirect_stderr(io.StringIO()) as error:
                    with self.assertRaises(SystemExit):
                        self.execution.start_proxy('deepseek', '/synthetic-control', '123')
                command, environment = execute.call_args.args[1:]
                self.assertEqual(environment, {})
                self.assertEqual(handoff, [b'SYNTHETIC-B169-KEY\n'])
                self.assertNotIn('SYNTHETIC-B169-KEY', repr(execute.call_args))
                self.assertNotIn('password', repr(execute.call_args) + error.getvalue())
                self.assertNotIn('other.invalid', repr(execute.call_args))
                if expected:
                    self.assertEqual(command[-2:], ['--loopback-http-proxy', expected])
                else:
                    self.assertNotIn('--loopback-http-proxy', command)

    def test_proxy_revalidates_cli_value_before_dialing(self):
        # 不监听端口；只屏蔽服务器基类初始化，实际执行 Proxy 的参数校验。
        with tempfile.TemporaryDirectory(dir=str(Path(os.environ['TMPDIR']).resolve())) as directory:
            for value, expected in (('http://127.0.0.1:7897', ('127.0.0.1', 7897)),
                                    ('http://remote.invalid:7897', None)):
                with mock.patch.object(self.proxy.socketserver.ThreadingTCPServer, '__init__', return_value=None), \
                     contextlib.redirect_stderr(io.StringIO()):
                    server = self.proxy.Proxy('deepseek', 'SYNTHETIC', Path(directory) / 'proxy.log', value)
                self.assertEqual(server.loopback_proxy, expected)
                server.log.close()

    def test_handler_connect_failure_returns_502_without_direct_dial(self):
        # 真实 Handler 与 CONNECT 失败路径串起来，确认既有对外失败语义仍为 502。
        raw = mock.Mock()
        raw.recv.side_effect = [bytes([b]) for b in b'HTTP/1.1 502 Failed\r\n\r\n']
        client = mock.Mock()
        client.recv.return_value = (b'GET /deepseek/v1/models HTTP/1.1\r\nHost: 127.0.0.1:12345\r\n\r\n')
        server = types.SimpleNamespace(host=HOSTS[0], mount='/deepseek', prefix='/v1',
            auth_header='Authorization', auth_prefix='Bearer ', key='SYNTHETIC',
            server_address=('127.0.0.1', 12345), loopback_proxy=('127.0.0.1', 7897),
            lock=threading.Lock(), connections=set(), stopping=threading.Event(), reject=mock.Mock())
        with mock.patch.object(self.proxy.socket, 'socket', return_value=raw), \
             mock.patch.object(self.proxy, 'direct_connect') as direct:
            self.proxy.Handler(client, ('127.0.0.1', 1), server)
        direct.assert_not_called()
        self.assertIn(b'502 Bad Gateway', client.sendall.call_args.args[0])


if __name__ == '__main__':
    unittest.main(verbosity=2)
