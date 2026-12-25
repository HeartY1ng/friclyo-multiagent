"""额度离线回归。网络、监听和进程均用替身，只在私有临时目录创建夹具。"""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from datetime import datetime
import io
import json
import os
from pathlib import Path
import runpy
import shutil
import signal
import socket
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import preview
import quota_preview
import quota_view
import records
from test_preview import in_memory

HERE = Path(__file__).resolve().parent
PRIVATE = "不可公开的响应内容"
FIELDS = set("provider group label kind remaining used limit unit asOf resetAt stale".split())


def view(**health):
    return quota_view.rows(quota_view.snapshot(health))


class Mapping(unittest.TestCase):
    def setUp(self):
        self.now = time.time()

    def test_windows_and_units(self):
        now = self.now
        rows = view(
            codex=dict(更新时间=now, 已用=90, 窗口=[
                dict(窗口分钟=300, 已用=20.5, 重置=now + 3600), dict(窗口分钟=10080, 已用=100)]),
            agy=dict(更新时间=now, 窗口=[
                dict(模型组="Gemini Models", 名字="Weekly Limit Remaining", 剩余=0),
                dict(模型组="Claude and GPT models", 名字="Five Hour Limit Remaining",
                     剩余=21, 本次未返回=True, 更新时间=now-120)]),
            余额=[dict(provider="deepseek", 名字=PRIVATE, 币种="USD", 余额=0, 更新时间=now),
                dict(provider="moonshotai-cn", 币种="CNY", 余额=1.25, 更新时间=now),
                dict(provider="zai-coding-plan", 更新时间=now, 额度=[
                    dict(名字="编程额度", 已用=7, 限额=100, 单位="%"),
                    dict(名字="MCP 月度", 已用=9, 限额=20, 单位="次")]),
                dict(provider="xiaomi", 说明=PRIVATE), dict(provider="zhipuai")])
        self.assertTrue(all(set(row) == FIELDS and type(row["stale"]) is bool for row in rows))
        self.assertEqual([row["remaining"] for row in rows], [79.5, 0, 0, 21, 0, 1.25, 93, 11, None, None])
        self.assertEqual([row["label"] for row in rows[:4]], ["5 小时", "本周", "本周", "5 小时"])
        self.assertEqual([row["group"] for row in rows[2:4]], ["Gemini Models", "Claude and GPT models"])
        self.assertEqual([row["unit"] for row in rows[4:8]], ["USD", "CNY", "%", "次"])
        self.assertEqual([rows[7][k] for k in ("kind", "used", "limit")], ["count", 9, 20])
        self.assertEqual(rows[0]["resetAt"], datetime.fromtimestamp(now+3600).strftime("%Y-%m-%d %H:%M"))
        self.assertEqual(rows[3]["asOf"], datetime.fromtimestamp(now-120).strftime("%Y-%m-%d %H:%M"))
        self.assertEqual([r["stale"] for r in rows[:8]], [False]*3 + [True] + [False]*4)
        self.assertNotIn(PRIVATE, str(rows))

    def test_unknown_names_and_malformed_containers(self):
        for value in (None, False, [], PRIVATE, {"余额": 1, "codex": [], "agy": [PRIVATE]}):
            self.assertEqual(quota_view.snapshot(value), [])
        bad = "https://invalid.example/" + PRIVATE
        health = dict(日审=bad, agy用量=bad, codex=dict(名字=bad, 套餐=bad, 已用=2, 更新时间=self.now),
                      agy=dict(窗口=[dict(模型组=bad, 名字="Weekly Limit Remaining", 剩余=1),
                                   dict(模型组="Gemini Models", 名字=bad, 剩余=1)]),
                      余额=[dict(provider=value, 名字="DeepSeek", 余额=3, 币种="USD")
                          for value in (bad, "Vendor", "DeepSeek", {}, None)] +
                         [dict(provider="deepseek", 币种=bad, 余额=1, 更新时间=self.now, 错误=bad)])
        safe = quota_view.snapshot(health)
        self.assertNotIn(PRIVATE, str(safe))
        rows = quota_view.rows(safe)
        self.assertEqual([r["provider"] for r in rows], ["Codex", "DeepSeek"])
        self.assertEqual(rows[1]["kind"], "unknown")

    def test_numeric_validation(self):
        for value in (True, False, "3", {}, [], None, float("inf"), float("nan"), 10**500):
            with self.subTest(value=value):
                rows = view(codex=dict(已用=value, 更新时间=self.now),
                            agy=dict(更新时间=self.now, 窗口=[dict(模型组="Gemini Models",
                                                            名字="Weekly Limit Remaining", 剩余=value)]),
                            余额=[dict(provider="deepseek", 币种="CNY", 余额=value, 更新时间=self.now),
                                dict(provider="zai-coding-plan", 更新时间=self.now, 额度=[
                                    dict(名字="MCP 月度", 已用=value, 限额=10, 单位="次")])])
                json.dumps(rows, allow_nan=False)
                self.assertEqual(len(rows), 4)
                for row in rows:
                    self.assertEqual(row["kind"], "unknown")
                    self.assertTrue(row["stale"])
                    self.assertEqual([row[k] for k in ("used", "limit", "remaining")], [None]*3)
        for value in (-1, 101):
            self.assertIsNone(view(codex=dict(已用=value, 更新时间=self.now))[0]["remaining"])
        for used, limit in [(2, 1), (0, 0), (0.5, 5), (True, 1), (0, 2**53), (0, False)]:
            row, = view(余额=[dict(provider="zai-coding-plan", 更新时间=self.now, 额度=[
                dict(名字="MCP 月度", 已用=used, 限额=limit, 单位="次")])])
            self.assertEqual(row["kind"], "unknown")

    def test_age_errors_and_legacy_summary(self):
        data = dict(已用=25, 窗口分钟=300, 更新时间=self.now)
        for stamp in (False, None, 0, "1", self.now+86400, self.now*1000):
            row, = view(codex=dict(data, 更新时间=stamp, 查询时间=self.now))
            self.assertEqual((row["asOf"], row["kind"], row["remaining"], row["stale"]), ("", "unknown", None, True))
        for change in (dict(错误=PRIVATE), dict(更新时间=self.now-181), dict(重置=self.now-1),
                       dict(重置=True), dict(查询时间=self.now+3600), dict(窗口分钟=False)):
            row, = view(codex=dict(data, **change))
            self.assertEqual((row["remaining"], row["stale"]), (75, True))
            self.assertNotIn(PRIVATE, str(row))
        row, = view(agy=dict(更新时间=self.now, 窗口=[dict(模型组="Gemini Models",
                       名字="Weekly Limit Remaining", 剩余=10, 本次未返回=True)]))
        self.assertEqual((row["asOf"], row["remaining"]), ("", None))


def reply(body, code=200, extra="", size=None):
    length = len(body) if size is None else size
    return ("HTTP/1.0 %d Response\r\nContent-Type: application/json\r\nContent-Length: %d\r\n%s\r\n"
            % (code, length, extra)).encode() + body


def packet(used=30):
    return reply(json.dumps({"健康": {"codex": dict(已用=used, 窗口分钟=300, 更新时间=time.time(), 名字=PRIVATE)},
                             "项目列表": [PRIVATE]}).encode())


def connection(data):
    stream = io.BytesIO(data)
    sock = Mock()
    sock.recv_into.side_effect = lambda target, size: stream.readinto(memoryview(target)[:min(size, 31)])
    return sock


class Entrances(unittest.TestCase):
    def replace(self, change):
        item = change.start()
        self.addCleanup(change.stop)
        return item

    def setUp(self):
        for name in ("socket.socket", "socket.getaddrinfo", "socket.gethostbyname",
                     "subprocess.Popen", "os.kill", "threading.Thread.start", "urllib.request.OpenerDirector.open"):
            guard = self.replace(patch(name, side_effect=AssertionError(name)))
            self.addCleanup(guard.assert_not_called)
        temp = tempfile.TemporaryDirectory(dir=Path(os.environ["TMPDIR"]).resolve())
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "AgentWork"
        self.root.mkdir()
        self.replace(patch.object(Path, "home", return_value=self.home))
        self.replace(patch.object(records, "local_root", return_value=self.root))

    def test_default_and_other_root_never_connect(self):
        for source in (preview.source(), preview.source(quota=Mock(side_effect=ValueError(PRIVATE)))):
            code, _, body = in_memory("/api/state", source)
            self.assertEqual((code, set(json.loads(body))), (200, {"at", "tasks", "selected", "workers"}))
        quota = quota_preview.LocalQuota()
        quota.snapshot = quota_view.snapshot(dict(codex=dict(已用=21, 更新时间=time.time())))
        with patch.object(records, "local_root", return_value=self.home):
            self.assertNotIn("quota", preview.source(quota=quota)(""))
        source = preview.source(quota=quota)
        self.assertEqual(in_memory("/api/state?id=bad", source)[0], 400)
        self.assertEqual(in_memory("/api/state", source, headers=["Host: other.invalid"])[0], 403)
        self.assertEqual(in_memory("/", source)[0], 200)

    def test_fixed_request_throttle_disconnect_and_recovery(self):
        clock = Mock(return_value=1)
        self.replace(patch.object(quota_preview, "time", SimpleNamespace(monotonic=clock)))
        first, last = connection(packet()), connection(packet(0))
        quota = quota_preview.LocalQuota()
        source = preview.source(quota=quota)
        with patch("socket.socket", side_effect=[nullcontext(first), OSError(PRIVATE), nullcontext(last)]) as dial:
            self.assertEqual(source("")["quota"][0]["remaining"], 70)
            dial.assert_called_once_with(socket.AF_INET, socket.SOCK_STREAM)
            first.connect.assert_called_once_with(("127.0.0.1", 8789))
            first.sendall.assert_called_once_with(b"GET /api/state HTTP/1.0\r\nHost: 127.0.0.1:8789\r\n"
                                                 b"Accept: application/json\r\nConnection: close\r\n\r\n")
            self.assertTrue(all(0 < c.args[0] <= 2.5 for c in first.settimeout.call_args_list))
            clock.return_value = 30
            old = source("")["quota"][0]
            self.assertFalse(old["stale"])
            self.assertEqual(dial.call_count, 1)
            clock.return_value = 31
            state = source("")
            self.assertEqual(state["quota"], [dict(old, stale=True)])
            self.assertNotIn(PRIVATE, str((vars(quota), state)))
            self.assertEqual(source("")["tasks"], [])
            self.assertEqual(dial.call_count, 2)
            clock.return_value = 61
            new = source("")["quota"][0]
            self.assertEqual((new["remaining"], new["stale"]), (100, False))
            self.assertEqual(dial.call_count, 3)

    def test_invalid_response_and_deadline(self):
        body = packet().split(b"\r\n\r\n")[1]
        for data in (reply(body, 302, "Location: https://invalid.example/\r\n"),
                     reply(body, 401), reply(body, size=quota_preview.MAX_BODY+1),
                     reply(body, extra="Transfer-Encoding: chunked\r\n"), reply(body, size=len(body)+1),
                     reply(body, extra="X-Large: " + "x"*16384 + "\r\n"),
                     reply(body, extra="Content-Length: %d\r\n" % len(body)),
                     reply(body[:-1] + b',"a":1,"a":2}'), reply(body[:-1] + b',"a":NaN}'),
                     reply(b'[]'), reply(b'bad'), b''):
            with patch("socket.socket", return_value=nullcontext(connection(data))) as dial:
                quota = quota_preview.LocalQuota()
                self.assertEqual(quota(self.root), [])
                self.assertTrue(quota.offline)
                self.assertEqual(dial.call_count, 1)
        clock = Mock(side_effect=[0, 0, 0.1, 0.2, 0.3, 2.6])
        with patch.object(quota_preview, "time", SimpleNamespace(monotonic=clock)), \
                patch("socket.socket", return_value=nullcontext(connection(packet()))):
            with self.assertRaises(TimeoutError):
                quota_preview._read()

    def test_slow_first_read_and_late_last_chunk(self):
        clock = Mock(return_value=0)
        self.replace(patch.object(quota_preview, "time", SimpleNamespace(monotonic=clock)))
        head, body = packet().split(b"\r\n\r\n")
        for finish in (2.25, 2.51):
            clock.return_value = 0
            sock = Mock()
            sock.connect.side_effect = lambda _: setattr(clock, "return_value", 0.25)
            sock.sendall.side_effect = lambda _: setattr(clock, "return_value", 0.5)
            chunks = iter([(1.5, head + b"\r\n\r\n"), (finish, body)])

            def receive(target, size):
                clock.return_value, chunk = next(chunks)
                target[:len(chunk)] = chunk
                return len(chunk)

            sock.recv_into.side_effect = receive
            with self.subTest(finish=finish), patch("socket.socket", return_value=nullcontext(sock)):
                source = preview.source(quota=quota_preview.LocalQuota())
                code, _, data = in_memory("/api/state", source)
                state = json.loads(data)
                self.assertEqual((code, state["tasks"]), (200, []))
                self.assertEqual([c.args[0] for c in sock.settimeout.call_args_list], [2.5, 2.25, 2, 1])
                if finish == 2.25:
                    self.assertEqual(state["quota"][0]["remaining"], 70)
                    self.assertFalse(state["quota"][0]["stale"])
                else:
                    self.assertNotIn("quota", state)

    def test_retry_only_on_demand_without_snapshot(self):
        clock = Mock(return_value=0)
        self.replace(patch.object(quota_preview, "time", SimpleNamespace(monotonic=clock)))
        source = preview.source(quota=quota_preview.LocalQuota())
        empty = reply(json.dumps({"健康": {}}).encode())
        with patch("socket.socket", side_effect=[TimeoutError(PRIVATE), nullcontext(connection(empty)),
                                                 nullcontext(connection(packet()))]) as dial:
            for second in (0, 1, 2, 4.99, 5, 6, 9.99):
                clock.return_value = second
                state = source("")
                self.assertEqual(state["tasks"], [])
                self.assertNotIn("quota", state)
                self.assertNotIn(PRIVATE, str(state))
                self.assertEqual(dial.call_count, 1 if second < 5 else 2)
            clock.return_value = 10
            self.assertEqual(dial.call_count, 2)
            self.assertFalse(source("")["quota"][0]["stale"])
            clock.return_value = 39.99
            self.assertEqual(source("")["quota"][0]["remaining"], 70)
            self.assertEqual(dial.call_count, 3)

    def test_empty_refresh_keeps_snapshot_stale_for_full_interval(self):
        clock = Mock(return_value=0)
        self.replace(patch.object(quota_preview, "time", SimpleNamespace(monotonic=clock)))
        empty = reply(json.dumps({"健康": {"未知": PRIVATE}}).encode())
        quota = quota_preview.LocalQuota()
        with patch("socket.socket", side_effect=[nullcontext(connection(data)) for data in
                                                 (packet(), empty, reply(b""), packet(0))]) as dial:
            old, = quota(self.root)
            for second in (30, 35, 59.99, 60, 65, 89.99):
                clock.return_value = second
                self.assertEqual(quota(self.root), [dict(old, stale=True)])
                self.assertEqual(dial.call_count, 2 if second < 60 else 3)
                self.assertNotIn(PRIVATE, str(vars(quota)))
            clock.return_value = 90
            new, = quota(self.root)
            self.assertEqual((new["remaining"], new["stale"], dial.call_count), (100, False, 4))

    def test_overlapping_request_does_not_dial_again(self):
        quota = quota_preview.LocalQuota()
        quota.snapshot = quota_view.snapshot(dict(codex=dict(已用=30, 窗口分钟=300, 更新时间=time.time())))
        nested = []

        def read():
            nested.extend(quota(self.root))
            return quota_view.snapshot(dict(codex=dict(已用=10, 窗口分钟=300, 更新时间=time.time())))

        with patch.object(quota_preview, "_read", side_effect=read) as fetch:
            new, = quota(self.root)
            fetch.assert_called_once_with()
            self.assertEqual([(r["remaining"], r["stale"]) for r in nested], [(70, True)])
            self.assertEqual((new["remaining"], new["stale"]), (90, False))

    def test_elapsed_age_and_reset_while_cached(self):
        now = time.time()
        data = dict(codex=dict(更新时间=now-170, 窗口分钟=300, 已用=0),
                    agy=dict(更新时间=now, 窗口=[dict(模型组="Gemini Models", 重置=now+10,
                                                   名字="Weekly Limit Remaining", 剩余=90)]))
        snapshot = quota_view.snapshot(data)
        data["codex"]["已用"] = 99
        data["agy"]["窗口"][0].clear()
        with patch.object(quota_view.time, "time", return_value=now):
            self.assertFalse(any(r["stale"] for r in quota_view.rows(snapshot)))
        with patch.object(quota_view.time, "time", return_value=now+11):
            rows = quota_view.rows(snapshot)
            self.assertEqual([r["remaining"] for r in rows], [100, 90])
            self.assertTrue(all(r["stale"] for r in rows))

    def test_only_siblings_and_stop(self):
        # 单独复制运行文件，执行真实入口。替换服务器的监听和事件循环。
        folder = self.home / "only"
        folder.mkdir()
        for path in HERE.iterdir():
            if path.suffix in (".py", ".html") and not path.name.startswith("test"):
                shutil.copyfile(path, folder / path.name)
        search = [str(folder)] + [p for p in sys.path if p and Path(p) != HERE]
        with patch.dict(sys.modules), patch.object(sys, "path", search), \
                patch.object(sys, "argv", ["quota_preview.py", "--port", "8791"]), \
                patch.object(signal, "signal") as stop:
            for path in folder.glob("*.py"):
                sys.modules.pop(path.stem, None)
            import preview as standalone
            self.assertEqual(Path(standalone.__file__).parent, folder)
            with patch.object(standalone, "disable_background"), patch.object(standalone, "PreviewServer") as server:
                server.return_value.__enter__.return_value.serve_forever.side_effect = KeyboardInterrupt
                with self.assertRaises(SystemExit) as exit_code:
                    runpy.run_path(str(folder / "quota_preview.py"), run_name="__main__")
                self.assertEqual(exit_code.exception.code, 0)
                self.assertEqual(server.call_args.args[0], 8791)
                server.return_value.__exit__.assert_called_once()
                stop.assert_called_with(signal.SIGTERM, signal.default_int_handler)
                with patch.object(sys.modules["records"], "local_root", return_value=self.root), \
                        patch("socket.socket", return_value=nullcontext(connection(packet()))):
                    state = server.call_args.args[1]("")
                    self.assertEqual(state["quota"][0]["remaining"], 70)

    def test_busy_port_stops_without_retry(self):
        log = io.StringIO()
        with patch.object(preview, "disable_background"), redirect_stderr(log), redirect_stdout(log), \
                patch.object(preview, "PreviewServer", side_effect=OSError(PRIVATE)) as server:
            self.assertEqual(quota_preview.main([]), 1)
            self.assertEqual(server.call_count, 1)
            self.assertEqual(server.call_args.args[0], 8791)
            self.assertNotIn(PRIVATE, log.getvalue())
            with self.assertRaises(SystemExit):
                quota_preview.main(["--port", "8789"])
            self.assertEqual(server.call_count, 1)

    def test_formal_state_versions_and_classic(self):
        self.replace(patch.object(sys, "path", [str(HERE.parent)] + sys.path))
        self.replace(patch.dict(sys.modules))
        import regression_support
        from regression_support import board_fixture, http
        other = self.home / "other"
        shutil.copytree(HERE.parent, other / "board", ignore=shutil.ignore_patterns("test*", "__pycache__"))
        with board_fixture() as (a, _), patch.object(regression_support, "ROOT", other), board_fixture() as (b, _):
            self.assertEqual(Path(b._quota_view.__file__).parent, other / "board/taskboard")
            self.assertIsNot(a._quota_view, b._quota_view)
            self.assertIsNot(a._quota_view, quota_view)
            self.assertEqual(set(a._taskboard_state("")), {"at", "selected", "tasks", "workers"})
            a.HEALTH = dict(codex=dict(更新时间=time.time(), 窗口分钟=300, 已用=25, 错误=PRIVATE))
            b.HEALTH = dict(codex=dict(更新时间=time.time(), 窗口分钟=300, 已用=80))
            locks = []
            take, rows = a._quota_view.snapshot, a._quota_view.rows
            def observe(func):
                def measured(value):
                    locks.append(a._health_lock.locked())
                    return func(value)
                return measured

            with patch.object(a._quota_view, "snapshot", observe(take)), \
                    patch.object(a._quota_view, "rows", observe(rows)):
                status, body = http(a, "/api/taskboard/state")
            self.assertEqual((status, locks), (200, [True, False]))
            self.assertNotIn(PRIVATE, body)
            self.assertEqual(json.loads(body)["quota"][0]["remaining"], 75)
            self.assertEqual(b._taskboard_state("")["quota"][0]["remaining"], 20)
            with patch.object(a, "cached_state", return_value={"健康": {"codex": None}}):
                self.assertEqual(json.loads(http(a, "/api/state")[1]), {"健康": {"codex": None}})


if __name__ == "__main__":
    unittest.main()
