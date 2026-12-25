#!/usr/bin/env python3
"""显式选择的本机额度预览。只在任务请求到达时同步读取已运行看板的缓存。"""
import http.client
import io
import json
from pathlib import Path
import signal
import socket
import sys
from threading import Lock
import time

import preview
import quota_view

INTERVAL = 30
RETRY_INTERVAL = 5
TIMEOUT = 2.5
MAX_BODY = 4 * 1024 * 1024
REQUEST = (b"GET /api/state HTTP/1.0\r\nHost: 127.0.0.1:8789\r\n"
           b"Accept: application/json\r\nConnection: close\r\n\r\n")


class _Stream(io.RawIOBase):
    """给标准库 HTTP 解析器提供有总时限的流，分片慢读也不能续期。"""

    def __init__(self, sock):
        self.sock = sock
        self.deadline = time.monotonic() + TIMEOUT
        self.budget = 16 * 1024  # 响应头，解析后再放行正文。

    def timeout(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.sock.settimeout(remaining)

    def makefile(self, mode):
        return io.BufferedReader(self)

    def readable(self):
        return True

    def readinto(self, target):
        if self.budget <= 0:
            raise ValueError
        self.timeout()
        n = self.sock.recv_into(target, min(len(target), self.budget))
        self.budget -= n
        return n


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(value):
    raise ValueError


def _read():
    # 数字 IPv4 直连，不经过域名解析、代理、重定向或认证处理。
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        stream = _Stream(sock)
        stream.timeout()
        sock.connect(("127.0.0.1", 8789))
        stream.timeout()
        sock.sendall(REQUEST)
        with http.client.HTTPResponse(stream) as response:
            response.begin()
            headers = response.headers
            length = response.length
            if (response.status != 200 or headers.defects
                    or headers.get_content_type() != "application/json"
                    or len(headers.get_all("Content-Type", [])) != 1
                    or "Transfer-Encoding" in headers or "Content-Encoding" in headers
                    or length is None or not 0 < length <= MAX_BODY
                    or headers.get_all("Content-Length") != [str(length)]):
                raise ValueError
            stream.budget = length
            body = response.read()
            if time.monotonic() >= stream.deadline:
                raise TimeoutError
            # 旧版 Python 对超长整数没有默认限制。只解析可能落在安全范围内的整数。
            data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique,
                              parse_constant=_invalid_constant,
                              parse_int=lambda s: int(s) if len(s) <= 17 else None)
            if type(data) is not dict or type(data.get("健康")) is not dict:
                raise ValueError
            return quota_view.snapshot(data["健康"])


class LocalQuota:
    def __init__(self):
        self.next_read = 0
        self.snapshot = []
        self.offline = True
        self._reading = Lock()

    def _refresh(self):
        now = time.monotonic()
        if now < self.next_read:
            return
        try:
            fresh = _read()
        except Exception:
            fresh = []
        # 空结果不能覆盖旧快照或取消旧值标记。仅无快照时缩短重试间隔。
        self.offline = not fresh
        if fresh:
            self.snapshot = fresh
        self.next_read = now + (INTERVAL if self.snapshot else RETRY_INTERVAL)

    def __call__(self, root):
        # 用任务读取器实际绑定的根判断，非默认根连上次的快照也不能使用。
        if root != Path.home() / "AgentWork":
            return []
        # 已有读取时直接返回旧值，不并发连接或等待。
        if not self._reading.acquire(blocking=False):
            return quota_view.rows(self.snapshot, offline=True)
        try:
            self._refresh()
            return quota_view.rows(self.snapshot, offline=self.offline)
        finally:
            self._reading.release()


def main(argv=None):
    return preview.main(argv, quota=LocalQuota(), default_port=8791)


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main())
