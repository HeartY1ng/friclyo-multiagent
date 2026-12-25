"""回环地址上的 OpenAI 兼容文本接口。服务自身的联网和模型来源须由操作者确认。"""
import http.client
import ipaddress
import json
import re
import socket
import threading
import time
import unicodedata


REQUEST_LIMIT = 1 << 20
RESPONSE_LIMIT = 4 << 20


class LocalError(Exception):
    """仅返回固定提示，不把输入、密钥、服务端原文或 URL 写进错误报告。"""


def _endpoint(value):
    # 整串匹配先排除认证、查询串、片段、控制字符及自定义路径。
    match = isinstance(value, str) and re.fullmatch(
        r'http://(localhost|127(?:\.\d{1,3}){3}|\[[0-9a-f:]+\])(?::(\d{1,5}))?(?:/v1)?/?',
        value, re.ASCII | re.IGNORECASE)
    if match:
        host = match[1].lower().strip('[]')
        port = int(match[2] or 80)
        try:
            # 固定 localhost 到数字地址，禁止对用户给出的名字做 DNS 查询。
            address = ipaddress.ip_address('127.0.0.1' if host == 'localhost' else host)
            # Python 各版本对 IPv4 映射 IPv6 的分类不同，IPv6 仅接受原生 ::1。
            if (address.is_loopback and (address.version == 4 or str(address) == '::1')
                    and 1 <= port <= 65535):
                return str(address), port
        except ValueError:
            pass
    raise LocalError('本地模型只允许 HTTP 回环地址，可保留 /v1，例如 http://127.0.0.1:11434/v1')


def _name(value):
    # 模型名会进入终端和回执，不接受控制符、双向文本指令及多行名称。
    return (isinstance(value, str) and 0 < len(value) <= 512 and value == value.strip()
            and all(c.isprintable() and unicodedata.category(c) != 'Cf' for c in value))


def _cloud(value):
    # Ollama 既能服务本地权重，也能代理云模型。过滤已知云标签，不能据此断言服务离线。
    return value.lower().endswith((':cloud', '-cloud'))


def _usage(data):
    # 只使用成对、可核对的整数，不用字符数猜 token，也不重复加缓存或思考量。
    if not isinstance(data, dict):
        return {}
    incoming, outgoing = data.get('prompt_tokens'), data.get('completion_tokens')
    if not all(type(n) is int and 0 <= n < 2 ** 53 for n in (incoming, outgoing)):
        return {}
    total = data.get('total_tokens', incoming + outgoing)
    if type(total) is not int or total != incoming + outgoing or total >= 2 ** 53:
        return {}
    return dict(input_tokens=incoming, output_tokens=outgoing, total_tokens=total)


def _interrupt(sock):
    # socket 自身的 timeout 只限制连续空闲。总时限到达时也要中止持续滴送的响应。
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


class LocalAPI:
    """无第三方依赖，使用固定路径，禁用自动重试与重定向。"""

    def __init__(self, base_url='http://127.0.0.1:11434/v1', timeout=120, api_key=None):
        self._host, self._port = _endpoint(base_url)
        if type(timeout) not in (int, float) or not 0 < timeout <= 600:
            raise LocalError('本地模型超时需大于 0 秒且不能超过 600 秒。')
        if api_key is not None and (not isinstance(api_key, str)
                                    or not re.fullmatch(r'[!-~]{0,4096}', api_key)):
            raise LocalError('本地模型密钥格式无效。')
        self._timeout = timeout
        self._key = api_key

    def _request(self, path, body=None):
        # HTTPConnection 直连固定的数字回环地址，忽略系统和环境中的代理。
        headers = {'Accept': 'application/json', 'Connection': 'close'}
        if body is not None:
            headers['Content-Type'] = 'application/json'
        if self._key:
            headers['Authorization'] = 'Bearer ' + self._key
        conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        deadline = time.monotonic() + self._timeout
        timer = None
        try:
            conn.connect()
            timer = threading.Timer(max(0, deadline - time.monotonic()), _interrupt, (conn.sock,))
            timer.daemon = True
            timer.start()
            conn.request('POST' if body is not None else 'GET', path, body=body, headers=headers)
            with conn.getresponse() as response:
                if 300 <= response.status < 400:
                    raise LocalError('本地模型返回重定向，已拒绝跳转。')
                if response.status in (401, 403):
                    raise LocalError('本地模型拒绝鉴权，请检查服务端设置与本地密钥。')
                if response.status != 200:
                    raise LocalError('本地模型请求失败（HTTP %d），请检查服务、模型名和接口。' % response.status)
                # 同时限制分块响应、无长度响应和长度声明，避免大包占满内存。
                expected = response.length
                if expected is not None and not 0 <= expected <= RESPONSE_LIMIT:
                    raise LocalError('本地模型响应超过 4 MiB。')
                raw = response.read(RESPONSE_LIMIT + 1)
            if time.monotonic() >= deadline:
                raise LocalError('本地模型请求超时。')
            if len(raw) > RESPONSE_LIMIT:
                raise LocalError('本地模型响应超过 4 MiB。')
            if expected is not None and expected != len(raw):
                raise LocalError('本地模型响应不完整。')
        except (socket.timeout, TimeoutError):
            raise LocalError('本地模型请求超时。') from None
        except (OSError, http.client.HTTPException, ValueError):
            if time.monotonic() >= deadline:
                raise LocalError('本地模型请求超时。') from None
            raise LocalError('无法访问本地模型，请确认服务已启动、端口正确且兼容 OpenAI API。') from None
        finally:
            if timer is not None:
                timer.cancel()
            conn.close()

        # 错误体可含输入与认证信息，只向上层返回固定提示。
        try:
            result = json.loads(raw.decode('utf-8'))
        except (ValueError, RecursionError):
            raise LocalError('本地模型未返回有效的 UTF-8 JSON。') from None
        if not isinstance(result, dict) or result.get('error') is not None:
            raise LocalError('本地模型返回异常，请检查服务与模型。')
        return result

    def models(self):
        rows = self._request('/v1/models').get('data')
        if not isinstance(rows, list):
            raise LocalError('本地模型列表格式不兼容。')
        names = {}
        for row in rows:
            if not isinstance(row, dict) or not _name(row.get('id')):
                raise LocalError('本地服务返回了无效的模型名称。')
            if not _cloud(row['id']):
                names[row['id']] = None
        return list(names)

    def chat(self, model, prompt, max_tokens=2048):
        if not _name(model) or _cloud(model):
            raise LocalError('请指定有效的本地模型，不能使用云模型标签。')
        if type(max_tokens) is not int or not 1 <= max_tokens <= 131072:
            raise LocalError('输出上限需为 1 到 131072 之间的整数。')
        if not isinstance(prompt, str) or len(prompt) > REQUEST_LIMIT or not prompt.strip():
            raise LocalError('提示词不能为空，请求体上限为 1 MiB。')

        # 只将明确提供的文本交给模型。禁用流式传输，不提供执行工具。
        payload = dict(model=model, messages=[dict(role='user', content=prompt)],
                       max_tokens=max_tokens, stream=False)
        try:
            body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        except UnicodeError:
            raise LocalError('提示词须为有效的 UTF-8 文本。') from None
        if len(body) > REQUEST_LIMIT:
            raise LocalError('本地模型请求体超过 1 MiB。')
        choices_reply = self._request('/v1/chat/completions', body)
        choices = choices_reply.get('choices')
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LocalError('本地模型未返回可用的对话结果。')
        choice = choices[0]
        if choice.get('finish_reason') == 'length':
            raise LocalError('本地模型输出被截断，请增加输出上限或缩短任务。')
        message = choice.get('message')
        if (choice.get('finish_reason', 'stop') != 'stop' or not isinstance(message, dict)
                or message.get('tool_calls') or message.get('function_call')):
            raise LocalError('本地模型未正常完成文本回答。')
        text = message.get('content')
        if not isinstance(text, str) or not text.strip() or re.search(r'[\ud800-\udfff]', text):
            raise LocalError('本地模型没有给出有效文本，请检查输出上限。')
        return dict(text=text, usage=_usage(choices_reply.get('usage')))
