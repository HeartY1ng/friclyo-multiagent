#!/usr/bin/env python3
"""本机、只读、单进程前台预览。只提供同级页面和按编号选择的任务快照。"""
import argparse
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import re
import signal
import socket
from socketserver import TCPServer
import sys
from urllib.parse import unquote

from candidate import disable_background, fixed_file
from state import State
from records import invalid_number, unique_object, valid_id

HOST = "127.0.0.1"
INDEX = Path(os.path.abspath(__file__)).with_name("index.html")
CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
       "connect-src 'self'; img-src data:; base-uri 'none'; frame-ancestors 'none'; "
       "form-action 'none'; object-src 'none'")
UNAVAILABLE = b'{"error":"unavailable"}'

HISTORY_FILE = "历史用量.json"
HISTORY_LIMIT = 16 * 1024
CODEX = ("codex", "codex_worker", "codex_index")
OTHER = ("opencode", "opencode_worker", "claude_code", "agy")
SUPPLEMENTS = ("agy_local", "hermes", "copilot", "api", "other", "codex_project")
HISTORY_SOURCES = frozenset(CODEX + OTHER + SUPPLEMENTS)
ROW_FIELDS = {"source", "total", "count", "missing", "duplicates", "start", "end"}


def history_json(data):
    # 拒绝重复键、非整数和超长数字，避免旧版 Python 先构造大整数。
    return json.loads(data.decode("utf-8"), object_pairs_hook=unique_object,
                      parse_int=lambda s: int(s) if len(s) <= 16 else invalid_number(s),
                      parse_float=invalid_number, parse_constant=invalid_number)


def _number(value):
    if type(value) is not int or not 0 <= value < 2**53:
        raise ValueError
    return value


def _day(value):
    if type(value) is not str or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError
    return date.fromisoformat(value)


def history_total(rows, stamp):
    """命令与预览共用同一白名单。无计量与有证据的零必须区分。"""
    if (type(stamp) is not str or not re.fullmatch(r"[0-9-]{10} [0-9]{2}:[0-9]{2}", stamp)
            or datetime.fromisoformat(stamp) > datetime.now()):
        raise ValueError
    day = _day(stamp[:10])
    if type(rows) is not list or not 1 <= len(rows) <= len(HISTORY_SOURCES):
        raise ValueError
    seen = set()
    totals = []
    for row in rows:
        if type(row) is not dict or row.keys() != ROW_FIELDS or any(type(k) is not str for k in row):
            raise ValueError
        name = row["source"]
        if type(name) is not str or name not in HISTORY_SOURCES or name in seen:
            raise ValueError
        seen.add(name)
        count = _number(row["count"])
        _number(row["missing"])
        _number(row["duplicates"])
        if count:
            totals.append(_number(row["total"]))
        elif row["total"] is not None:
            raise ValueError
        start, end = row["start"], row["end"]
        if type(start) is not str or type(end) is not str:
            raise ValueError
        if (start or end) and (not count or not _day(start) <= _day(end) <= day):
            raise ValueError
    # 旧补充要先人工归类，两种键即使有一行缺数也不能同时出现。
    if {"codex_project", "other"} <= seen:
        raise ValueError
    return _number(sum(totals)) if totals else None


def decode_history(raw):
    data = history_json(raw)
    if (type(data) is not dict or data.keys() != {"version", "asOf", "total", "sources"}
            or _number(data["version"]) != 1):
        raise ValueError
    total = history_total(data["sources"], data["asOf"])
    if data["total"] is not None:
        _number(data["total"])
    if total != data["total"]:
        raise ValueError
    return data


def _history(root):
    # 正式看板与独立预览共用同一校验，只读取任务实际绑定的默认根下的快照。
    if root != Path.home() / "AgentWork" or not root.is_absolute() or ".." in root.parts:
        return None
    return decode_history(fixed_file(root / "运行时" / HISTORY_FILE, HISTORY_LIMIT))


def _board_port(raw):
    if not re.fullmatch(r"[0-9]{1,5}", raw) or not 1 <= int(raw) <= 65535:
        raise argparse.ArgumentTypeError("看板端口无效")
    return int(raw)


def port_number(raw):
    if _board_port(raw) == 8789:
        raise argparse.ArgumentTypeError("预览端口无效或已保留")
    return int(raw)


def requested_id(target):
    if target == "/api/state":
        return ""
    match = re.fullmatch(r"/api/state\?id=((?:[A-Za-z0-9_-]|%[a-fA-F0-9]{2}){1,96})", target)
    if not match:
        raise ValueError("查询无效")
    value = unquote(match[1], encoding="ascii", errors="strict")
    if not valid_id(value):
        raise ValueError("编号无效")
    return value


def same_origin(headers, authority):
    if headers.defects or headers.get_all("Host") != [authority]:
        return False
    expected = "http://" + authority
    # 同源 GET 和地址栏直达可以没有 Origin。只要出现，就必须唯一且精确匹配。
    if headers.get_all("Origin", []) not in ([], [expected]):
        return False
    if headers.get_all("Sec-Fetch-Site", []) not in ([], ["same-origin"], ["none"]):
        return False
    refs = headers.get_all("Referer", [])
    if refs and (len(refs) != 1 or not refs[0].startswith(expected + "/")):
        return False
    if any(name in headers for name in ("Forwarded", "X-Forwarded-Host", "X-Forwarded-Proto",
                                        "Transfer-Encoding", "Expect", "Upgrade")):
        return False
    return headers.get_all("Content-Length", []) in ([], ["0"])


class PreviewHandler(BaseHTTPRequestHandler):
    timeout = 3
    protocol_version = "HTTP/1.0"

    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        # 同时覆盖标准库对畸形请求和未知方法的错误页，不反射请求、版本或路径。
        self.reply(405 if code == 501 else code, b'{"error":"rejected"}')

    def reply(self, code, data, mime="application/json"):
        self.close_connection = True
        self.send_response_only(code)
        self.send_header("Content-Type", mime + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("Content-Security-Policy", CSP)
        if code == 405:
            self.send_header("Allow", "GET")
        self.end_headers()
        if getattr(self, "command", None) != "HEAD":
            self.wfile.write(data)

    def do_GET(self):
        # BaseHTTPRequestHandler 会规范化开头的双斜线，仍须校对原始请求行。
        if (self.request_version not in ("HTTP/1.0", "HTTP/1.1")
                or self.requestline != "GET %s %s" % (self.path, self.request_version)
                or len(self.path) > 320):
            return self.send_error(400)
        if not same_origin(self.headers, self.server.authority):
            return self.send_error(403)
        if self.path in ("/", "/index.html"):
            try:
                data = fixed_file(INDEX, 16 * 1024 * 1024)
            except Exception:
                return self.reply(503, UNAVAILABLE)
            return self.reply(200, data, "text/html")
        if self.path.partition("?")[0] != "/api/state":
            return self.send_error(404)
        try:
            selected = requested_id(self.path)
        except ValueError:
            return self.send_error(400)
        try:
            data = json.dumps(self.server.state(selected), ensure_ascii=False,
                              allow_nan=False, separators=(",", ":")).encode("utf-8")
        except Exception:
            return self.reply(503, UNAVAILABLE)
        self.reply(200, data)


class PreviewServer(TCPServer):
    # 串行提供请求。TCPServer 不进行主机名反查，也没有后台线程。
    # 可在关闭后立即重启。禁止多个监听者共享同一端口。
    allow_reuse_address = os.name != "nt"
    allow_reuse_port = False
    check_port = staticmethod(port_number)

    def server_bind(self):
        # Windows 下 SO_REUSEADDR 可能让多个进程同时监听一个地址。
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, port, state):
        port = self.check_port(str(port))
        self.authority = "%s:%d" % (HOST, port)
        self.state = state
        super().__init__((HOST, port), PreviewHandler)

    def handle_error(self, request, client_address):
        # 客户端断开也不能打印请求上下文或本机路径。
        pass


def source(framework=None, *, quota=None):
    # 首次 API 请求创建数据读取器。失败直接 503，页面仍可独立说明未连接。
    reader = None

    def state(selected):
        nonlocal reader
        if reader is None:
            reader = State(framework)
        result = reader(selected)
        if quota is not None:
            # 额度是可选附加信息。读取失败时仍返回原任务快照。
            try:
                rows = quota(reader.records.root)
                if rows:
                    result["quota"] = rows
            except Exception:
                pass
        # 历史与额度独立，缺失、越界或校验失败均只省略本字段。
        try:
            history = _history(reader.records.root)
            if history is not None:
                result["history"] = history
        except Exception:
            pass
        return result

    return state


class BoardServer(PreviewServer):
    """aw board 的正式只读入口。独立预览继续避开 8789。"""
    check_port = staticmethod(_board_port)


def board_main(argv=None):
    # CLI 已载入项目配置模块。独立预览不会导入 CLI，也不会调用任何额度服务。
    from frclyo import config
    disable_background()
    parser = argparse.ArgumentParser(description="本机只读看板，按 Ctrl-C 退出", allow_abbrev=False)
    parser.add_argument("--port", type=_board_port)
    args = parser.parse_args(argv)
    try:
        config.root_dir()
        port = args.port if args.port is not None else config.load()["board_port"]
        with BoardServer(port, source()) as server:
            print("http://" + server.authority + "/  按 Ctrl-C 退出", flush=True)
            server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        return 0
    except (OSError, ValueError, argparse.ArgumentTypeError):
        print("看板未启动，请检查本机端口和配置", file=sys.stderr)
        return 1
    return 0


def main(argv=None, *, quota=None, default_port=8790):
    disable_background()
    parser = argparse.ArgumentParser(description="本机只读任务看板，按 Ctrl-C 退出", allow_abbrev=False)
    parser.add_argument("--framework", type=Path, default=INDEX.parents[2],
                        help="兼容旧调用，不读取该目录的代码或配置")
    parser.add_argument("--port", type=port_number, default=default_port)
    args = parser.parse_args(argv)
    try:
        with PreviewServer(args.port, source(args.framework, quota=quota)) as server:
            server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        return 0
    except OSError:
        print("本机预览端口不可用", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    sys.exit(main())
