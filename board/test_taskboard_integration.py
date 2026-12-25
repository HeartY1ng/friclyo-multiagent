"""两版入口共存回归。只替换传输和外部探针，真实解析请求、账本、回执与活动。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch


# 使用不同于默认值的端口和两个虚构项目，避免固定地址或样例列表碰巧匹配。
HERE = Path(__file__).resolve().parent
PORT = 18799
HOST = "127.0.0.1:%d" % PORT
API = "/api/taskboard/state"
A, B = "QA-20240101-01", "QA-20240101-02"
PRIVATE = "紫藤样本"
TITLE = "调整列表的列宽"


class MemorySocket:
    """仿照 test_board 的字节流，让标准库负责请求行、重复头和响应长度。"""

    def __init__(self, data):
        self.data = data
        self.output = bytearray()

    def settimeout(self, timeout):
        # 独立预览设置读取超时，内存流已有完整请求，无须调用系统套接字。
        pass

    def makefile(self, *args):
        return io.BytesIO(self.data)

    def sendall(self, data):
        self.output.extend(data)


class IsolatedHTTP(unittest.TestCase):
    def replace(self, change):
        # 导入失败也要撤销已生效的替换，避免影响同一进程中其余 discover 用例。
        value = change.start()
        self.addCleanup(change.stop)
        return value

    def setUp(self):
        # 只在入口临时目录中写夹具。给 Python 独立的环境视图，杜绝配置回退至宿主。
        temp = Path(os.environ["TMPDIR"]).resolve(strict=True)
        work = tempfile.TemporaryDirectory(prefix="board-http-", dir=temp)
        self.addCleanup(work.cleanup)
        self.root = Path(work.name) / "data"
        home = Path(work.name) / "home"
        home.mkdir()
        self.root.mkdir()
        cfg = self.root / "board.json"
        cfg.write_text(json.dumps({"board_port": PORT}), encoding="utf-8")
        self.replace(patch.object(os, "environ", {
            "TMPDIR": str(temp), "HOME": str(home), "FRCLYO_HOME": str(self.root),
            "FRCLYO_CONFIG": str(cfg), "BOARD_NO_BACKGROUND": "1", "BOARD_BALANCE": "0",
        }))
        self.replace(patch.object(sys, "path", sys.path[:]))
        self.replace(patch.dict(sys.modules))

        # 拦截外部动作，同时在清理时核对调用次数，防止处理器吞掉异常后假装成功。
        for target in ("socket.socket", "socket.getaddrinfo", "urllib.request.OpenerDirector.open",
                       "subprocess.Popen", "os.kill"):
            guard = self.replace(patch(target, side_effect=AssertionError("禁止外部调用 " + target)))
            self.addCleanup(guard.assert_not_called)

        # 两项都有真实执行记录，默认应选较新的乙。甲能显示标题，乙只能显示安全替代值。
        self.card(A, TITLE, "项目甲")
        self.card(B, "仅供内部使用" + PRIVATE, "项目乙")
        self.receipt(A, "r1", 1, "alpha-1")
        self.receipt(B, "r1", 2, "beta-2")
        self.server = SimpleNamespace(server_address=("127.0.0.1", PORT), authority=HOST)

    def card(self, task, title, project):
        # 采用真实追加格式，刷新时不清理服务缓存，也不直接构造页面状态。
        row = dict(动作="开卡", 任务=task, 时间="2024-01-01T00:00:00Z", 来源="QA",
                   父任务="", 标题=title, 项目=project, 派活人=PRIVATE)
        with (self.root / "账本.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps(row, ensure_ascii=False) + "\n")

    def receipt(self, task, rid, hour, model):
        # 不登记运行中进程。用日志中的虚构路径检验固定词汇摘要，并保留可读的旧文件。
        run = self.root / "交付" / task / rid
        run.mkdir(parents=True)
        prefix = "2024-01-01T%02d:" % hour
        row = dict(任务编号=task, 轮次编号=rid, 工人="codex", 模型=model, 思考档位="high",
                   状态="执行完成", 退出码=0, 开始=prefix + "00:00Z", 结束=prefix + "02:00Z")
        (run / "回执.json").write_text(json.dumps(row), encoding="utf-8")
        event = dict(type="item.completed", timestamp=prefix + "01:00Z",
                     item=dict(type="file_change", id="change", content=PRIVATE,
                               changes=[dict(kind="update", path=PRIVATE + ".py")]))
        (run / "events.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
        (run / "note.txt").write_text(task + "/" + rid, encoding="utf-8")

    def request(self, path, *, host=HOST, extra=(), method="GET"):
        # 每次独立连接，HTTPResponse 解析实际回包。请求头用序列表示，保留重复项。
        lines = [method + " " + path + " HTTP/1.1", "Host: " + host, *extra, "Connection: close", "", ""]
        sock = MemorySocket("\r\n".join(lines).encode("ascii"))
        self.handler(sock, ("127.0.0.1", 12345), self.server)
        with http.client.HTTPResponse(MemorySocket(bytes(sock.output)), method=method) as reply:
            reply.begin()
            return reply.status, reply.headers, reply.read()

    def get(self, path, mime, **options):
        # 先核对 HTTP 结果再解码，缺路由要报具体 URL 和状态码，不能被 JSON 异常掩盖。
        code, headers, body = self.request(path, **options)
        self.assertEqual(code, 200, "%s 返回 %d" % (path, code))
        self.assertEqual(headers.get_content_type(), mime)
        self.assertEqual(headers.get("Cache-Control"), "no-store")
        self.assertNotIn("Access-Control-Allow-Origin", headers)
        return headers, body


class BoardHTTP(IsolatedHTTP):
    def setUp(self):
        # 直接从相邻文件加载真实正式入口，不预先给它导入预览模块或补 taskboard 搜索路径。
        super().setUp()
        spec = importlib.util.spec_from_file_location("_http_board", HERE / "board.py")
        self.board = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = self.board
        spec.loader.exec_module(self.board)
        self.handler = self.board.Handler


class LegacyAPI(BoardHTTP):
    """旧接口独立运行，基线尚未提供新路由也必须可用。"""

    def test_state_task_and_file(self):
        # 只隔离旧接口的目录子进程和异步发布探针，保留真实汇总、详情与文件读取。
        self.replace(patch.object(self.board, "probe_deliver", return_value=None))
        self.replace(patch.object(self.board, "release_snapshot", return_value={"rows": [], "issue": ""}))
        state = json.loads(self.get("/api/state", "application/json")[1])
        self.assertTrue({"要你处理", "正在干活", "最近完成", "健康", "版本与派活"} <= state.keys())
        self.assertEqual({p["名字"] for p in state["项目列表"]}, {"项目甲", "项目乙"})
        detail = json.loads(self.get("/api/task?id=" + A, "application/json")[1])
        self.assertEqual((detail["任务"], detail["标题"], detail["当前轮次"]), (A, TITLE, "r1"))
        self.assertEqual(detail["轮次"][0]["回执"]["模型"], "alpha-1")
        path = "/api/file?id=" + A + "&round=r1&path=note.txt"
        self.assertEqual(json.loads(self.get(path, "application/json")[1]), {"内容": A + "/r1", "错误": None})

    def test_health_log_and_host(self):
        # 宿主仍能读原探针，只有同源页面报错会写入捕获的标准错误。
        self.assertEqual(self.get("/healthz", "text/plain")[1], b"ok")
        self.assertEqual(self.request("/healthz", host="localhost:%d" % PORT)[0], 200)
        self.assertEqual(self.request("/api/state", host="other.invalid")[0], 403)
        self.assertEqual(self.request("/api/state", method="POST")[0], 501)
        with redirect_stderr(io.StringIO()) as log:
            path = "/api/log?m=fixture"
            self.assertEqual(self.request(path, method="HEAD")[0], 501)
            self.assertEqual(self.request(path, extra=["Sec-Fetch-Site: cross-site"])[0], 403)
            self.assertEqual(log.getvalue(), "")
            self.assertEqual(self.request(path, extra=["Sec-Fetch-Site: same-origin"])[0], 204)
            self.assertIn("fixture", log.getvalue())


class StateContract:
    """同一组外部断言分别运行在独立预览和正式入口，不用一个接口的返回值伪造另一个。"""

    def check_chart(self, headers, body):
        # 比对两种页面的唯一 fetch 及常见外发入口，防止改动源模板后两边一起误过。
        policy = headers.get("Content-Security-Policy", "")
        self.assertIn("connect-src 'self'", [rule.strip() for rule in policy.split(";")])
        self.assertEqual(re.findall(rb"\bfetch\s*\(", body), [b"fetch("])
        self.assertEqual(re.findall(rb"/api/[a-zA-Z0-9_/]+", body), [self.api.encode()])
        self.assertIn(b"fetch('" + self.api.encode() + b"'", body)
        self.assertIn(b"method: 'GET', mode: 'same-origin'", body)
        self.assertIn(b"credentials: 'omit'", body)
        self.assertIn(b"redirect: 'error'", body)
        self.assertNotRegex(body, rb"XMLHttpRequest|WebSocket|sendBeacon|EventSource|\bsrc\s*=")

    def snapshot(self, task=""):
        # 先解码再查隐私标记，避免中文的 JSON 转义掩盖原文外泄。
        path = self.api + ("?id=" + task if task else "")
        data = json.loads(self.get(path, "application/json")[1])
        self.assertEqual(set(data), {"at", "tasks", "selected", "workers"})
        self.assertRegex(data["at"], r"^\d{4}-\d\d-\d\d \d\d:\d\d$")
        self.assertIs(type(data["workers"]), int)
        self.assertEqual(data["workers"], 0)
        self.assertNotIn(PRIVATE, str(data))
        self.assertNotIn(str(self.root), str(data))
        rows = {row["id"]: row for row in data["tasks"]}
        self.assertEqual(len(rows), len(data["tasks"]))
        self.assertEqual([key for key, row in rows.items() if row["loaded"]], [data["selected"]])
        return data["selected"], rows

    def test_default_and_selected_details(self):
        # 按默认、显式切换、再切回检查。未选中仍有轮次摘要，不能携带事件或正文。
        for requested, expected in (("", B), (A, A), (B, B)):
            selected, rows = self.snapshot(requested)
            self.assertEqual(selected, expected)
            self.assertEqual(set(rows), {A, B})
            self.assertEqual((rows[A]["title"], rows[A]["project"]), (TITLE, "项目甲"))
            self.assertEqual((rows[B]["title"], rows[B]["goal"]), ("项目乙 · " + B, ""))
            for key, model in ((A, "alpha-1"), (B, "beta-2")):
                task = rows[key]
                fields = ("id title project projectKind thread state owner goal next action updated "
                          "parent actionAt worker model effort modelNote rounds demo loaded")
                self.assertEqual(set(task), set(fields.split()))
                self.assertIs(task["loaded"], key == selected)
                self.assertIs(task["demo"], False)
                self.assertEqual((task["state"], task["model"]), ("待验收", model))
                self.assertEqual(len(task["rounds"]), 1)
                row = task["rounds"][0]
                self.assertEqual(set(row), set(("label time summary verdict events files rid roundKey "
                                               "worker model effort modelNote").split()))
                self.assertEqual((row["rid"], row["worker"], row["model"], row["effort"]),
                                 ("r1", "codex", model, "high"))
                if key == selected:
                    self.assertIn("上次活动 · 修改文件", " ".join(row["events"]))
                    self.assertEqual([item["name"] for item in row["files"]], ["回执与验收摘要"])
                    self.assertIn("实录用时 120 秒", row["files"][0]["body"])
                else:
                    self.assertEqual((row["events"], row["files"]), ([], []))

    def test_refresh_ledger_and_rounds(self):
        # 同一 Handler 上先预热，再分别增加一张卡和第二轮，防止只刷新列表或选中缓存。
        first = self.snapshot(A)[1]
        self.assertEqual([r["rid"] for r in first[A]["rounds"]], ["r1"])
        third = "QA-20240101-03"
        self.card(third, "核对时间线", "项目丙")
        added = self.snapshot(A)[1]
        self.assertEqual(set(added), {A, B, third})
        self.assertEqual((added[third]["title"], added[third]["rounds"]), ("核对时间线", []))
        # 同名回执被修订时，列表模型、轮次记录和摘要用时应在下次查询一起更新。
        receipt = self.root / "交付" / A / "r1" / "回执.json"
        data = json.loads(receipt.read_bytes())
        data.update(模型="alpha-updated", 结束="2024-01-01T01:03:00Z")
        receipt.write_text(json.dumps(data), encoding="utf-8")
        updated = self.snapshot(A)[1][A]
        self.assertEqual((updated["model"], updated["rounds"][0]["model"]), ("alpha-updated", "alpha-updated"))
        self.assertIn("实录用时 180 秒", updated["rounds"][0]["files"][0]["body"])
        self.receipt(A, "r2", 3, "gamma-3")
        selected, rows = self.snapshot(A)
        self.assertEqual((selected, rows[A]["model"]), (A, "gamma-3"))
        rounds = rows[A]["rounds"]
        self.assertEqual([(r["rid"], r["model"]) for r in rounds], [("r2", "gamma-3"), ("r1", "alpha-updated")])
        self.assertTrue(all(r["events"] and r["files"] for r in rounds))
        self.assertEqual(self.snapshot()[0], A)

    def test_same_origin(self):
        # 先验证合法同源 GET，再逐项改变来源，不能把全拒或 404 当作边界有效。
        origin = "Origin: http://" + HOST
        for path in ("/", "/index.html", self.api):
            with self.subTest(path=path):
                valid = [origin, "Referer: http://" + HOST + "/", "Sec-Fetch-Site: same-origin"]
                self.assertEqual(self.request(path, extra=valid)[0], 200)
                self.assertEqual(self.request(path, host="other.invalid")[0], 403)
                for fields in (["Host: " + HOST], [origin, origin], ["Origin: null"],
                               ["Origin: http://127.0.0.1:18800"], ["Referer: http://other.invalid/"],
                               ["Sec-Fetch-Site: cross-site"], ["Sec-Fetch-Site: same-site"],
                               ["X-Forwarded-Host: other.invalid"], ["Content-Length: 3"]):
                    code, headers, body = self.request(path, extra=fields)
                    self.assertIn(code, (400, 403), fields)
                    self.assertNotIn("Access-Control-Allow-Origin", headers)
                    self.assertNotIn(A.encode(), body)

    def test_read_only_get(self):
        # 对合法请求前后的整个虚构数据根作比较，拒绝多余参数与非 GET，监测新后台动作。
        def files():
            return {p.relative_to(self.root): p.read_bytes() if p.is_file() else None
                    for p in self.root.rglob("*")}

        before = files()
        guard = self.replace(patch("threading.Thread.start", side_effect=AssertionError("不应启动后台线程")))
        self.addCleanup(guard.assert_not_called)
        self.assertEqual(self.snapshot(A)[0], A)
        for query in ("?id=", "?id=" + A + "&id=" + B, "?project=x", "?id=%2F"):
            self.assertIn(self.request(self.api + query)[0], (400, 404), query)
        for method in ("HEAD", "POST", "PUT", "DELETE", "OPTIONS"):
            self.assertIn(self.request(self.api, method=method)[0], (405, 501), method)
        self.assertEqual(files(), before)


class StandalonePreview(StateContract, IsolatedHTTP):
    api = "/api/state"

    def setUp(self):
        # 仅此组使用独立预览的原入口，复用其真实 source，验证夹具与预览行为仍一致。
        super().setUp()
        sys.path.insert(0, str(HERE / "taskboard"))
        import preview
        self.handler = preview.PreviewHandler
        self.server.state = preview.source()

    def test_original_page(self):
        # 预览页面必须保留独立地址，避免直接改写磁盘模板造成两版同时切换。
        headers, html = self.get("/", "text/html")
        self.check_chart(headers, html)
        self.assertTrue(html == (HERE / "taskboard/index.html").read_bytes())
        self.assertNotIn(API.encode(), html)


class IntegratedBoard(StateContract, BoardHTTP):
    api = API

    def test_chart_pages(self):
        # 只允许正式输出中的单个 URL 改动，逐字节比对可同时覆盖原有图表和离线逻辑。
        source = HERE / "taskboard/index.html"
        original = source.read_bytes()
        self.assertEqual(original.count(b"/api/state"), 1)
        expected = original.replace(b"/api/state", API.encode())
        for path in ("/", "/index.html"):
            with self.subTest(path=path):
                headers, body = self.get(path, "text/html")
                self.assertTrue(body == expected, path + " 应只替换图表页的查询地址")
                self.check_chart(headers, body)
        self.assertTrue(source.read_bytes() == original, "正式访问不应改写预览文件")

    def test_classic_page(self):
        # 保留旧 test_http 的页面断言，再校验原模板和实际端口代换后的全部字节。
        expected = (HERE / "index.html").read_bytes().replace(b"__PORT__", str(PORT).encode())
        page = self.get("/classic", "text/html")[1]
        self.assertIn("工作看板", page.decode("utf-8"))
        self.assertTrue(page == expected, "/classic 应保留原页面")
        self.assertEqual(self.request("/classic", host="other.invalid")[0], 403)

        # 在同一服务实例交错查询，确保初始化图表后旧详情与健康探针仍保持原响应。
        self.assertEqual(self.snapshot(B)[0], B)
        self.replace(patch.object(self.board, "probe_deliver", return_value=None))
        detail = json.loads(self.get("/api/task?id=" + A, "application/json")[1])
        self.assertEqual((detail["任务"], detail["标题"]), (A, TITLE))
        self.assertEqual(self.get("/healthz", "text/plain")[1], b"ok")
        self.assertEqual(self.snapshot(A)[0], A)

    def test_concurrent_selection(self):
        # 两个读者共用一个入口，允许服务串行读取，只验证响应没有串用对方的详情。
        gate = threading.Barrier(2, timeout=10)

        def read(key):
            gate.wait()
            return self.snapshot(key)

        with ThreadPoolExecutor(max_workers=2) as pool:
            for key, (selected, rows) in zip((A, B), pool.map(read, (A, B))):
                self.assertEqual(selected, key)
                for task, row in rows.items():
                    detail = row["rounds"][0]
                    self.assertEqual(bool(detail["events"]), task == key)
                    self.assertEqual(bool(detail["files"]), task == key)


# 直接运行和 unittest discover 都执行全部回归，不在测试文件中识别版本或跳过失败。
if __name__ == "__main__":
    unittest.main()
