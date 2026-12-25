"""可在 Windows 独立运行的看板和交接回归。只有合成文件、内存 HTTP，无宿主账号或联网。"""
import argparse
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "bin"), str(ROOT / "board/taskboard")]
try:
    import candidate
    import preview
    import records
    from frclyo import handoff
finally:
    del sys.path[:2]

TASK = "QA-20000101-01"
HIDDEN = "禁止展示的合成正文"


def request(path, reader, host="127.0.0.1:8789"):
    """走真实 HTTP 处理器和序列化逻辑，避免在开发机上抢占看板端口。"""
    data = ("GET " + path + " HTTP/1.1\r\nHost: " + host + "\r\n\r\n").encode("ascii")
    output = io.BytesIO()

    class Handler(preview.PreviewHandler):
        def setup(self):
            self.rfile, self.wfile = io.BytesIO(data), output

        def finish(self):
            pass

    Handler(None, ("127.0.0.1", 1), SimpleNamespace(authority="127.0.0.1:8789", state=reader))
    head, _, body = output.getvalue().partition(b"\r\n\r\n")
    return int(head.split()[1]), body


class PortableBoard(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "临时 数据"
        cfg = self.root / "配置/config.json"
        env = patch.dict(os.environ, FRCLYO_HOME=str(self.root), FRCLYO_CONFIG=str(cfg))
        env.start()
        self.addCleanup(env.stop)
        self.folder = self.root / "交付" / TASK / "r1"
        self.folder.mkdir(parents=True)
        event = dict(任务=TASK, 动作="开卡", 时间="2000-01-01T00:00:00Z", 来源="QA",
                     标题="核对结果", 项目="临时演示", 派活人="示例", 父任务="")
        self.write(self.root / "账本.jsonl", event)
        (self.root / ".账本.guard").touch()
        self.info = dict(工人="local", 模型="lab/qwen:4b", 档位="默认", 任务编号=TASK,
                         轮次编号="r1", 开始="2000-01-01T00:00:01Z", 进程号=0)
        self.reader = preview.source()

    def write(self, path, row):
        path.write_bytes((json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))

    def finish(self, **fields):
        self.write(self.folder / "运行信息.json", self.info)
        receipt = dict(self.info, 状态="执行完成", 退出码=0, 结束="2000-01-01T00:00:05Z",
                       用量=dict(input_tokens=18, output_tokens=4, total_tokens=22),
                       结果sha256="a" * 64, 摘要=HIDDEN)
        receipt.update(fields)
        self.write(self.folder / "回执.json", receipt)
        (self.folder / "结果.txt").write_text(HIDDEN, encoding="utf-8")

    def test_http_handoff_and_refresh(self):
        self.write(self.folder / "运行信息.json", self.info)
        self.assertEqual(self.reader("")["tasks"][0]["state"], "待核实")
        self.finish()
        status, body = request("/api/state?id=" + TASK, self.reader)
        self.assertEqual(status, 200)
        self.assertNotIn(HIDDEN.encode("utf-8"), body)
        result = json.loads(body)
        self.assertNotIn("quota", result)
        task = result["tasks"][0]
        self.assertEqual((task["state"], task["worker"], task["model"], task["effort"]),
                         ("待验收", "local", "lab/qwen:4b", "默认"))
        self.assertEqual(task["rounds"][0]["usage"]["total"], 22)
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(handoff.main([TASK, "--json"]), 0)
        self.assertNotIn(HIDDEN, output.getvalue())
        row = json.loads(output.getvalue())["tasks"][0]
        self.assertEqual((row["state"], row["machine"]), ("review", "执行完成"))
        self.assertIn("交付/" + TASK + "/r1/回执.json", row["evidence"])

    def test_receipt_disagreement_and_missing_usage(self):
        self.finish(用量=None)
        self.assertNotIn("usage", self.reader("")["tasks"][0]["rounds"][0])
        self.finish(轮次编号="r2", 模型=HIDDEN)
        task = self.reader("")["tasks"][0]
        self.assertEqual((task["state"], task["model"]), ("待核实", ""))
        self.assertNotIn("usage", task["rounds"][0])
        self.assertEqual(handoff.query(TASK)[0]["state"], "verify")

    def test_local_run_to_dashboard_and_handoff(self):
        """只模拟推理，真正执行任务卡读取、占轮、回执写入和交接。"""
        from frclyo import config, local
        card = self.root / "输入卡.txt"
        card.write_text(HIDDEN, encoding="utf-8")
        args = SimpleNamespace(task=TASK, round="r2", card=card, timeout=30)

        def answer(model, prompt, *, max_tokens):
            self.assertIn(HIDDEN, prompt)
            return dict(text=HIDDEN, usage=dict(input_tokens=12, output_tokens=1, total_tokens=13))

        with redirect_stdout(io.StringIO()), patch("socket.socket", side_effect=AssertionError):
            self.assertEqual(local.run(config.load(), args, SimpleNamespace(chat=answer), "lab:4b", 40), 0)
        status, body = request("/api/state?id=" + TASK, self.reader)
        self.assertEqual(status, 200)
        self.assertNotIn(HIDDEN.encode("utf-8"), body)
        task = json.loads(body)["tasks"][0]
        self.assertEqual((task["state"], task["model"]), ("待验收", "lab:4b"))
        self.assertEqual(task["rounds"][0]["usage"]["total"], 13)
        row = handoff.query(TASK)[0]
        self.assertEqual((row["state"], row["round"]), ("review", "r2"))

    def test_only_local_model_tags_and_consistent_totals(self):
        self.assertTrue(records.safe_model("qwen2.5-coder:7b-instruct-q4_K_M", "local"))
        self.assertFalse(records.safe_model("demo:7b", "codex"))
        for name in ("../x", "foo:/bar", "model:secret", "bad:sk-example", "foo:bar:42"):
            self.assertFalse(records.safe_model(name, "local"))
        usage = dict(input_tokens=8, output_tokens=2, total_tokens=15)
        self.assertIsNone(records.receipt_usage({}, {"用量": usage}, "local"))

    def test_server_scope_and_no_quota_probe(self):
        self.assertEqual(preview.BoardServer.check_port("8789"), 8789)
        with self.assertRaises(argparse.ArgumentTypeError):
            preview.port_number("8789")
        status, html = request("/", self.reader)
        self.assertEqual(status, 200)
        self.assertIn(b"/api/state", html)
        self.assertEqual(request("/api/state", self.reader, "example.invalid")[0], 403)
        self.assertEqual(request("/api/state?id=..", self.reader)[0], 400)
        self.assertEqual(request("/classic", self.reader)[0], 404)
        with patch.object(preview, "BoardServer") as server, redirect_stdout(io.StringIO()):
            self.assertEqual(preview.board_main([]), 0)
            self.assertEqual(server.call_args.args[0], 8789)
            self.assertEqual(preview.board_main(["--port", "8082"]), 0)
            self.assertEqual(server.call_args.args[0], 8082)

    def test_hardlink_and_double_segment_rejected(self):
        path = self.root / "账本.jsonl"
        os.link(path, self.root / "alias")
        self.assertEqual(request("/api/state", self.reader)[0], 503)
        with candidate.directory(self.root) as parent:
            with self.assertRaises(ValueError):
                candidate.file_key(parent, "../secret", 10)

    def test_same_length_replacement_invalidates_read_key(self):
        path = self.folder / "记录.json"
        path.write_bytes(b'[1]')
        stamp = path.stat().st_mtime_ns
        with candidate.directory(self.folder) as parent:
            key = candidate.file_key(parent, path.name, 10)
            self.assertEqual(candidate.read_fixed(parent, path.name, key, 10), b'[1]')
            replacement = self.folder / "replacement"
            replacement.write_bytes(b'[2]')
            os.utime(replacement, ns=(stamp, stamp))
            os.replace(replacement, path)
            with self.assertRaises(ValueError):
                candidate.read_fixed(parent, path.name, key, 10)
            current = candidate.file_key(parent, path.name, 10)
            self.assertEqual(candidate.read_fixed(parent, path.name, current, 10), b'[2]')

    def test_no_invasive_windows_pid_query(self):
        with patch.object(candidate, "os", SimpleNamespace(name="nt")):
            self.assertIsNone(candidate.proc_alive(123, TASK, "r1", "local"))
        if os.name == "nt":
            from frclyo import _windows_reader
            for item in ("con", "NUL.txt", "a:b", "bad.", "..", "sub\\child", "LPT1"):
                with self.assertRaises(ValueError):
                    _windows_reader.single_name(item)
            for item in (r"\\server\archive", r"\\?\C:\folder", r"C:\folder\..\other"):
                with self.assertRaises(ValueError):
                    _windows_reader.local_path(item)
        else:
            cmd = f"python3 -I -X utf8 -B {ROOT}/bin/aw local run {TASK} r1"
            self.assertTrue(candidate.logic.worker_matches(cmd, TASK, "r1", "local"))
            self.assertFalse(candidate.logic.worker_matches(cmd, TASK, "r2", "local"))
            self.assertIsNone(candidate.logic.worker_matches("echo " + cmd, TASK, "r1", "local"))


if __name__ == "__main__":
    unittest.main()
